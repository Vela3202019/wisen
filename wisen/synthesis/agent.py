"""
Two-stage synthesis pipeline:
  Stage 1 — Observer: reads raw sessions + configs + yesterday's Reflection → DayObservation
  Stage 2 — Synthesizer: reads DayObservation + DayFacts, past Reflections and the instruction files
            through tools → Reflection and file edits (the Reflection is saved to the local store, the
            edits become proposals: wisen/synthesis/harness.py)
"""
import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_ai import Agent

from wisen import config
from wisen.connectors.agent_configs import AgentConfig
from wisen.ingestion.normalizer import (
    HARNESS_RE,
    INTERRUPTION_MARKER,
    NormalizedSession,
    Turn,
)
from wisen.ingestion.pipeline import IngestResult
from wisen.jobs import PermanentFailure
from wisen.llm import get_model, is_subscription, subscription_refused
from wisen.store import get_store
from wisen.synthesis.claude_cli import is_cli_model, run_structured, synth_model
from wisen.synthesis.prompt import MERGE_PROMPT, OBSERVER_PROMPT, SYNTHESIZER_PROMPT
from wisen.synthesis.schema import (
    DayObservation,
    MergedText,
    Reflection,
    ReflectionDraft,
    YesterdayChange,
    label_for_score,
)

if TYPE_CHECKING:
    from wisen.synthesis import facts
    from wisen.synthesis.harness import Synthesis

load_dotenv()


# ── Formatters ────────────────────────────────────────────────────────────────

def turn_id(session: NormalizedSession, index: int) -> str:
    """The id of turn `index` of `session.turns`. A session cut to one day counts from where the cut starts, so a turn keeps its id."""
    return sha256(f"{session.source}:{session.session_id}:{session.turn_offset + index}".encode()).hexdigest()[:16]


TYPED_CAP = 4000
AGENT_CAP = 1000
TOOL_CAP = 200
_TOOL_PREFIX = "[tool_result]"


def _head_tail(text: str, cap: int) -> str:
    """Keep the start and the end of a long text, with a marker in the middle."""
    if len(text) <= cap:
        return text
    head = cap // 2
    tail = cap - head
    return f"{text[:head]}…[cut {len(text) - cap:,} chars]…{text[-tail:]}"


def _tool_view(text: str) -> str:
    if len(text) <= TOOL_CAP:
        return text
    return f"{text[:TOOL_CAP]}… [cut {len(text) - TOOL_CAP:,} chars]"


def _turn_parts(t: Turn) -> list[tuple[str, str]]:
    """What the Observer sees of one turn, as (kind, text) pieces. Kinds: typed,
    agent, tool, kept (always in full). No pieces means the turn is dropped."""
    if t.role == "assistant":
        return [("agent", _head_tail(t.content, AGENT_CAP))]
    typed = t.user_text if t.user_text is not None else t.content
    if typed.lstrip().startswith(_TOOL_PREFIX):  # Pi: the whole turn is tool output
        typed = ""
    tool = t.content.replace(typed, "", 1).strip() if typed else t.content
    if t.tool_rejected or t.content.startswith("[permission-mode]") or \
            typed.lstrip().startswith(INTERRUPTION_MARKER):
        return [("kept", t.content)]
    parts = []
    if typed.strip() and not HARNESS_RE.match(typed):
        parts.append(("typed", _head_tail(typed, TYPED_CAP)))
    if tool:
        parts.append(("tool", _tool_view(tool)))
    return parts


def _turn_lines(s: NormalizedSession, i: int) -> list[str]:
    t = s.turns[i]
    prefix = "You" if t.role == "user" else "Agent"
    if s.source == "git":  # commit messages: left as they were
        return [f"{prefix}: {t.content[:400]}"]
    parts = _turn_parts(t)
    lines = []
    if any(kind in ("typed", "kept") for kind, _ in parts):  # tool output alone gets no tag
        lines.append(f"[user-turn-id {turn_id(s, i)}]")
    lines.extend(f"{prefix}: {text}" for _, text in parts)
    return lines


def _is_cut_point(s: NormalizedSession, i: int) -> bool:
    """A typed user turn: the only place a session may be cut, so a user turn
    never ends up apart from the agent's reply to it."""
    t = s.turns[i]
    return s.source != "git" and t.role == "user" and any(k == "typed" for k, _ in _turn_parts(t))


def _format_session(
    s: NormalizedSession, lo: int = 0, hi: int | None = None, overlap_from: int | None = None
) -> str:
    """The session as the Observer sees it. With `lo`/`hi` only turns lo..hi-1
    (a piece of a split session); `overlap_from` adds the turns from there up
    to `lo`, marked as context already observed. Turn ids are those of the
    full session."""
    n = len(s.turns)
    hi = n if hi is None else hi
    lines = [
        f"[{s.source}] {s.project_name} — {s.date}",
        (f"Duration: {s.metadata.session_length_minutes:.0f}min  "
         f"Turns: {s.metadata.total_turns}"),
    ]
    if (lo, hi) != (0, n):
        lines.append(f"(This session is split across parts. This part shows turns {lo + 1}-{hi} of {n}.)")
    if overlap_from is not None and overlap_from < lo:
        lines.append(f"(Turns {overlap_from + 1}-{lo} below repeat the end of the previous part: "
                     "context already observed. Do not report on them again.)")
        for i in range(overlap_from, lo):
            lines.extend(_turn_lines(s, i))
        lines.append(f"(New turns start here: {lo + 1}-{hi}.)")
    for i in range(lo, hi):
        lines.extend(_turn_lines(s, i))
    return "\n".join(lines)


def _format_config(c: AgentConfig) -> str:
    return f"[{c.source}] {c.path}\n{c.content[:1000]}"


def _format_yesterday(doc: dict | None) -> str:
    if not doc:
        return "## Yesterday's Reflection\n\nNo baseline — this is Day 1."
    lines = [
        f"## Yesterday's Reflection ({doc.get('date', 'unknown')})",
        f"Alignment: {doc.get('alignment_score', '?')} ({doc.get('alignment_label', '?')})",
        f"Your mood: {(doc.get('user_mood') or {}).get('label', '?')}",
        f"Agent mood: {(doc.get('agent_mood') or {}).get('label', '?')}",
    ]
    frictions = doc.get("frictions", [])
    if frictions:
        lines.append("Frictions:")
        for f in frictions:
            lines.append(f"  [{f.get('kind')}, {f.get('status')}] {f.get('title')}")
    asked = [h for h in doc.get("harness_proposals", []) if h.get("needs_change") and h.get("target") != "file"]
    if asked:
        lines.append("Changes proposed to the user:")
        for h in asked:
            lines.append(f"  → [{h.get('target')}] {h.get('change')}")
    changes = doc.get("yesterday_changes", [])
    if changes:
        lines.append("Changes from the day before:")
        for c in changes:
            lines.append(f"  {'✓' if c.get('happened') else '✗'} {c.get('change')}")
    return "\n".join(lines)


# ── Context builders ──────────────────────────────────────────────────────────

def _build_observer_context(
    result: IngestResult,
    date: str,
    yesterday_doc: dict | None,
    watched: list,
    chat_texts: list[str] | None = None,
    part_header: str | None = None,
) -> str:
    """The Observer's input. `watched` is the list of merged rules to watch (wisen/gardener/after_merge.py).
    `chat_texts` replaces the day's formatted chat sessions (one chunk of them); `part_header` says which part
    of the day it is."""
    from wisen.gardener import after_merge
    from wisen.synthesis import facts  # facts imports this module

    sections = [part_header] if part_header else []

    if chat_texts is None:
        chat_texts = [_format_session(s) for s in result.day_sessions(date)]
    if chat_texts:
        sections.append("## Chat Sessions\n\n" + "\n\n---\n\n".join(chat_texts))

    if block := facts.session_block(result, date):
        sections.append(block)

    git_sessions = result.day_commits(date)
    if git_sessions:
        text = "\n\n".join(_format_session(s) for s in git_sessions)
        sections.append(f"## Git Commits\n\n{text}")

    configs_text = "\n\n".join(_format_config(c) for c in result.configs[:20])
    if configs_text:
        sections.append(f"## Agent Configs\n\n{configs_text}")

    sections.append(_format_yesterday(yesterday_doc))

    if watched:
        sections.append("## Merged rules to watch\n\n" + after_merge.format_watched(watched))

    return "\n\n".join(sections)


# ── Chunking a day too big for one Observer call ─────────────────────────────

OBSERVER_BUDGET_TOKENS = 150_000
CHARS_PER_TOKEN = 3.5
OBSERVER_BUDGET_CHARS = int(OBSERVER_BUDGET_TOKENS * CHARS_PER_TOKEN)
OVERLAP_TURNS = 10
_SEPARATOR = "\n\n---\n\n"
_PART_HEADER_ALLOWANCE = 400


@dataclass
class _Unit:
    """Whole session, or one piece of an oversize session, for packing."""
    text: str
    start: datetime
    end: datetime


@dataclass
class ObserverPlan:
    prompts: list[str]   # one Observer prompt per call
    split: int           # sessions that were too big for a call and cut by turns
    chars: int           # size of the one prompt holding the whole day, system prompt and schema included


def _observer_prompt(date: str, context: str) -> str:
    return f"Observe and analyze {date}.\n\n{context}"


def _split_session(s: NormalizedSession, room: int) -> list[_Unit]:
    """Cut one oversize session into pieces of at most `room` chars (plus the
    overlap), only right before a typed user turn. Each piece after the first
    starts with the last OVERLAP_TURNS turns of the piece before it."""
    n = len(s.turns)
    sizes = [sum(len(line) + 1 for line in _turn_lines(s, i)) for i in range(n)]
    cuts = [i for i in range(n) if _is_cut_point(s, i)]
    units: list[_Unit] = []
    lo = prev_lo = 0
    while lo < n:
        overlap_from = max(prev_lo, lo - OVERLAP_TURNS) if units else lo
        used = sum(sizes[overlap_from:lo])
        end = lo
        while end < n and (end == lo or used + sizes[end] <= room):
            used += sizes[end]
            end += 1
        if end == n:
            hi = n
        else:
            inside = [c for c in cuts if lo < c <= end]
            after = [c for c in cuts if c > end]
            # No cut inside the room: run over it to the next cut rather than split an exchange.
            hi = inside[-1] if inside else (after[0] if after else n)
        units.append(_Unit(
            _format_session(s, lo, hi, overlap_from if units else None),
            s.turns[lo].timestamp.astimezone(UTC), s.turns[hi - 1].timestamp.astimezone(UTC),
        ))
        prev_lo, lo = lo, hi
    return units


def _part_header(i: int, n: int, units: list[_Unit]) -> str:
    start = min(u.start for u in units).astimezone().strftime("%H:%M")
    end = max(u.end for u in units).astimezone().strftime("%H:%M")
    return (f"## Part {i} of {n}\n\nSessions from {start} to {end}. "
            "Other parts of the day are observed separately.")


def plan_observer(result: IngestResult, date: str, yesterday_doc: dict | None, watched: list) -> ObserverPlan:
    """The Observer prompts for the day. A day that fits the budget gets one,
    the same as always. A bigger one is packed in time order, whole sessions
    per chunk; the shared context (configs, yesterday, git commits) is in every chunk."""
    fixed = (len(OBSERVER_PROMPT) + len(json.dumps(DayObservation.model_json_schema()))
             + len(_observer_prompt(date, _build_observer_context(result, date, yesterday_doc, watched, chat_texts=[]))))
    sessions = sorted(result.day_sessions(date), key=lambda s: s.started_at.astimezone(UTC))
    whole = [_format_session(s) for s in result.day_sessions(date)]
    total = fixed + sum(len(t) for t in whole) + len(_SEPARATOR) * len(whole)
    if total <= OBSERVER_BUDGET_CHARS:
        return ObserverPlan([_observer_prompt(date, _build_observer_context(result, date, yesterday_doc, watched))],
                            0, total)

    room = OBSERVER_BUDGET_CHARS - fixed - _PART_HEADER_ALLOWANCE
    units: list[_Unit] = []
    split = 0
    for s in sessions:
        text = _format_session(s)
        if len(text) <= room:
            units.append(_Unit(text, s.started_at.astimezone(UTC), s.ended_at.astimezone(UTC)))
        else:
            split += 1
            units.extend(_split_session(s, room))
    chunks: list[list[_Unit]] = []
    used = 0
    for u in units:
        size = len(u.text) + len(_SEPARATOR)
        if chunks and used + size <= room:
            chunks[-1].append(u)
            used += size
        else:
            chunks.append([u])
            used = size
    prompts = [
        _observer_prompt(date, _build_observer_context(
            result, date, yesterday_doc, watched, [u.text for u in chunk], _part_header(i, len(chunks), chunk)))
        for i, chunk in enumerate(chunks, 1)
    ]
    return ObserverPlan(prompts, split, total)


def _build_synthesizer_context(observation: DayObservation, day_facts: "facts.DayFacts | None") -> str:
    """Today's job and nothing else: the day's observation and facts. Past days
    are read through the history tools (wisen/synthesis/history_tools.py)."""
    from wisen.synthesis import facts  # facts imports this module

    obs_json = observation.model_dump_json(indent=2, exclude={"turn_corrections", "watched_situations"})
    parts = [f"## DayObservation (from Observer agent)\n\n```json\n{obs_json}\n```"]
    if day_facts is not None:
        parts.append("## DayFacts\n\nCounted by code from the transcripts and git, so exact.\n\n"
                     + facts.format_stats(day_facts) + "\n\n" + facts.format_config_diff(day_facts))
    return "\n\n".join(parts)


# ── Generation ────────────────────────────────────────────────────────────────

async def _generate(
    system_prompt: str, user_prompt: str, output_type: type[BaseModel], model: str
) -> BaseModel:
    """One structured generation — via `claude -p` on the subscription when
    WISEN_SYNTH_MODEL=claude-cli:*, otherwise via pydantic-ai, which needs an
    API model."""
    if is_cli_model():
        if problem := subscription_refused([synth_model()]):
            raise PermanentFailure(problem)
        return await asyncio.to_thread(run_structured, system_prompt, user_prompt, output_type)
    if is_subscription(model):
        raise PermanentFailure(
            f'synth_model = "api" needs an API model, but WISEN_MODEL is {model}; '
            'set an API model or drop synth_model = "api" to use the subscription')
    agent = Agent(model=model, output_type=output_type, system_prompt=system_prompt, retries=2)
    return (await agent.run(user_prompt)).output


# ── Stages (each one checkpointed separately by the synthesis job) ────────────

async def observe(result: IngestResult, date: str, yesterday_doc: dict | None, model: str,
                  watched: list) -> DayObservation:
    """Stage 1: Observer. `watched` is the list of merged rules to watch (wisen/gardener/after_merge.py): the
    full-mode prompt holds it, and the search tool `list_merged_rules_to_watch` returns it."""
    if config.observer_mode() == "search":
        from wisen.synthesis import search_observer
        return await search_observer.observe(result, date, yesterday_doc, model, watched)
    counts = result.summary()["by_source"]
    found = ", ".join(f"{n} {source}" for source, n in sorted(counts.items())) or "no sessions"
    print(f"  [Stage 1] Observer reading {found}, {len(result.configs)} config files "
          "(usually a minute or two)...")
    observer_context = _build_observer_context(result, date, yesterday_doc, watched)
    observation = await _generate(
        OBSERVER_PROMPT,
        _observer_prompt(date, observer_context),
        DayObservation,
        model,
    )
    _check_evidence(observation, observer_context, result, date, watched)
    print(f"  [Stage 1] Done. Topics: {observation.topics_raw}")
    return observation


def _check_evidence(observation: DayObservation, shown_text: str, result: IngestResult, date: str,
                    watched: list, part: int | None = None) -> None:
    """Drop the key moments and the watched situations the full-mode Observer cannot back
    (wisen/synthesis/evidence.py) and save the counts in a trace, which holds no session text."""
    from wisen.synthesis import evidence, search_observer

    texts, shown = evidence.turn_texts(result, date), evidence.shown_ids(shown_text)
    dropped = evidence.keep_verified(observation, texts, shown)
    situations_dropped = evidence.keep_verified_watched(observation, texts, shown, {w.watch_id for w in watched})
    record = {"date": date, "observer_mode": "full", "key_moments_dropped": dropped,
              "key_moments_kept": len(observation.key_moments),
              "watched_situations_dropped": situations_dropped,
              "watched_situations_kept": len(observation.watched_situations)}
    path = search_observer.save_trace(date, record if part is None else {**record, "part": part})
    print(f"  [Stage 1] dropped {dropped} key moments without a verified quote and {situations_dropped} "
          f"watched situations that failed the check; trace {path}")


def observer_identity(mode: str, model: str) -> tuple[str, str]:
    """(model name, prompt hash) of the Observer that `mode` runs: what a saved
    observation must match to stand in for a fresh run."""
    if mode == "search":
        from wisen.synthesis.search_observer import SYSTEM_PROMPT as prompt
    else:
        prompt = OBSERVER_PROMPT
    return (synth_model() if is_cli_model() else model), sha256(prompt.encode()).hexdigest()[:24]


async def observe_part(prompt: str, model: str, result: IngestResult, date: str, part: int,
                       watched: list) -> DayObservation:
    """Stage 1 on one chunk of a big day."""
    observation = await _generate(OBSERVER_PROMPT, prompt, DayObservation, model)
    _check_evidence(observation, prompt, result, date, watched, part)
    return observation


def _unique(items: list) -> list:
    seen, out = set(), []
    for x in items:
        key = x.model_dump_json() if isinstance(x, BaseModel) else x
        if key not in seen:
            seen.add(key)
            out.append(x)
    return out


def merge_lists(parts: list[DayObservation], texts: MergedText) -> DayObservation:
    """One DayObservation from the chunks' observations. Lists are merged by
    rule; the four free-text fields come from `texts`."""
    followed = _unique([r for p in parts for r in p.yesterday_recs_followed])
    ignored_everywhere = [r for r in parts[0].yesterday_recs_ignored
                          if all(r in p.yesterday_recs_ignored for p in parts[1:])]
    corrections = {}
    for p in parts:
        for c in p.turn_corrections:
            corrections.setdefault(c.turn_id, c)
    return DayObservation(
        **texts.model_dump(),
        topics_raw=_unique([x for p in parts for x in p.topics_raw]),
        key_moments=_unique([x for p in parts for x in p.key_moments]),
        friction_observed=_unique([x for p in parts for x in p.friction_observed]),
        yesterday_recs_followed=followed,
        yesterday_recs_ignored=[r for r in ignored_everywhere if r not in followed],
        turn_corrections=list(corrections.values()),
        watched_situations=_unique([x for p in parts for x in p.watched_situations]),
    )


async def merge_observations(parts: list[DayObservation], date: str, model: str) -> DayObservation:
    """Merge the chunks' observations into the day's one DayObservation."""
    shown = [
        f"## Part {i} of {len(parts)}\n\n" + p.model_dump_json(
            indent=2, include={"mood_signals_user", "mood_signals_agent", "commit_drift", "day_summary"})
        for i, p in enumerate(parts, 1)
    ]
    texts = await _generate(
        MERGE_PROMPT, f"Merge the observations of {date}.\n\n" + "\n\n".join(shown), MergedText, model)
    return merge_lists(parts, texts)


async def _run_synthesizer(tools, context: str, model: str) -> tuple[ReflectionDraft, dict]:
    """The Synthesizer loop with its history tools: the Claude Agent SDK on the
    subscription, a pydantic-ai agent on an API model."""
    from wisen.synthesis import history_tools

    if is_cli_model():
        if problem := subscription_refused([synth_model()]):
            raise PermanentFailure(problem)
        return await history_tools.run_sdk(tools, SYNTHESIZER_PROMPT, context)
    if is_subscription(model):
        raise PermanentFailure(
            f'synth_model = "api" needs an API model, but WISEN_MODEL is {model}; '
            'set an API model or drop synth_model = "api" to use the subscription')
    return await history_tools.run_api(tools, SYNTHESIZER_PROMPT, context, model)


async def reflect(
    observation: DayObservation, day_facts: "facts.DayFacts | None", date: str, model: str, store=None, files=None
) -> "Synthesis":
    """Stage 2: Synthesizer. It reads past Reflections and the instruction files through tools: past
    Reflections in `store` (the local store unless given one), files in `files` (this machine's, unless
    given a view, such as the server's uploaded snapshots). Code checks the evidence of the draft
    against the key moments, checks the harness proposals (wisen/synthesis/harness.py), measures its
    text (the trace holds both), sets the label from the score and copies yesterday_changes from the
    observation. The Reflection comes back with the file edits that passed, which become proposals."""
    from wisen.gardener.targets import LocalFiles
    from wisen.synthesis import evidence, harness, history_tools, text_shape
    from wisen.synthesis.harness import Synthesis

    print("  [Stage 2] Synthesizer producing Reflection...")
    store = store or get_store()
    files = files if files is not None else LocalFiles()
    loads = [(s.source, s.project) for s in day_facts.sessions] if day_facts else None
    tools = history_tools.HistoryTools(store, date, files, loads, set(day_facts.skills) if day_facts else set())
    draft, run = await _run_synthesizer(tools, _build_synthesizer_context(observation, day_facts), model)
    evidence_counts = evidence.keep_verified_reflection(draft, observation.key_moments)
    frictions, chain_counts = await evidence.chain_frictions(draft.frictions, store, date)
    chains = {f.title: f.chain_id for f in frictions}
    checked = await harness.check(draft, observation.key_moments, store, files, date, chains)
    draft.harness_proposals = checked.kept
    summary = tools.summary()
    path = history_tools.save_trace(date, {"date": date, **run, **summary, "evidence": evidence_counts,
                                           "harness_proposals": checked.counts,
                                           "friction_chains": chain_counts,
                                           "text_shape": text_shape.measure(draft)})
    reflection = Reflection(
        **{**draft.model_dump(exclude={"frictions"}), "frictions": [f.model_dump() for f in frictions],
           "date": date},
        alignment_label=label_for_score(draft.alignment_score),
        yesterday_changes=(
            [YesterdayChange(change=c, happened=True) for c in observation.yesterday_recs_followed]
            + [YesterdayChange(change=c, happened=False) for c in observation.yesterday_recs_ignored]),
    )
    h = checked.counts
    print(f"  [Stage 2] Done. Alignment: {reflection.alignment_score:.2f} ({reflection.alignment_label}); "
          f"{summary['tool_calls']} tool calls, read {len(summary['days_read'])} days; "
          f"evidence: dropped {evidence_counts['frictions_dropped']} frictions and "
          f"{evidence_counts['core_questions_dropped']} core questions, removed the evidence of "
          f"{len(evidence_counts['evidence_removed'])} fields; harness proposals: {h['considered']} considered, "
          f"{h['no_change']} no change, kept {h['kept']}, dropped {h['dropped']}, "
          f"{h['frictions_without_item']} frictions and {h['core_questions_without_item']} core questions with no item; "
          f"friction links kept {chain_counts['links_kept']}, removed {chain_counts['links_removed']}; trace {path}")
    return Synthesis(reflection=reflection, drafts=checked.drafts)


async def save_reflection(reflection: Reflection) -> None:
    """Upsert by date, so saving the same day twice leaves one reflection."""
    doc = reflection.model_dump()
    doc["synthesized_at"] = datetime.now(UTC)
    await get_store().upsert_reflection(doc)


async def load_yesterday(date: str) -> dict | None:
    """The newest Reflection before `date`, for the Observer's delta against it."""
    past = await get_store().list_reflections(limit=1, before=date)
    return past[0] if past else None


# ── Main entry point ──────────────────────────────────────────────────────────

async def synthesize(result: IngestResult, date: str | None = None) -> Reflection:
    from wisen.synthesis import facts  # facts imports this module

    target_date = date or datetime.now(UTC).date().isoformat()
    yesterday_doc = await load_yesterday(target_date)
    model = get_model()
    observation = await observe(result, target_date, yesterday_doc, model, [])
    # The file edits of the harness proposals become proposals in the synthesis job, not here.
    reflection = (await reflect(observation, facts.day_facts(result, target_date), target_date, model)).reflection
    await save_reflection(reflection)
    return reflection
