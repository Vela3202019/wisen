"""
Day facts: what code can count about a day, so the Observer does not have to.

One `DayFacts` per day, deterministic, no model. It is built from the
normalized sessions (and, for config files, the local git history of the repo
each one sits in). It holds counts, turn ids and tool names, never session text,
so it is saved whole in the `facts` column of the `observations` table.

The detectors are the ones in `wisen/evals/miner.py` (`normalized_predictions`);
nothing here counts a rejection, an interruption, a correction word or a fast
follow-up a second way.

How the Observer gets them:
  search mode  `list_sessions` columns (`session_line`), and the `stats` and
               `config_diff` kinds of `read_context` (`format_stats`, `format_config_diff`)
  full mode    the same session lines, as one block (`session_block`)

Models come from each agent's own files (`Turn.model`, `Turn.effort`); an agent
that does not write one has none here, and nothing is guessed.

Left out, because no source is reliable:
  config file history   outside a git repo (`~/.claude/CLAUDE.md` and the like)
                        nothing records an edit, and wisen's home repo only holds
                        the Gardener's own changes; `configs_without_history`
                        counts those files so the Observer knows it cannot tell
"""
import re
from collections import Counter
from datetime import date as Date
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from wisen.connectors.agent_configs import AgentConfig
from wisen.connectors.project import repo_name
from wisen.evals.miner import normalized_predictions
from wisen.gardener.git import Repo
from wisen.ingestion.normalizer import NormalizedSession, Turn
from wisen.ingestion.pipeline import IngestResult
from wisen.redact import redact
from wisen.synthesis import agent as full_agent

FIRST_MESSAGE_CHARS = 300
DIFF_CHARS = 1200
TOP_TOOLS = 6
# Agent replies that hedge. A plain phrase count: it says how often the agent
# hedged, not whether it should have.
HEDGE_RE = re.compile(
    r"\b(i think|it depends|you might want to|i'?m not sure|i am not sure|i believe|perhaps|probably)\b",
    re.IGNORECASE)
_FILES_RE = re.compile(r"^Changed (\d+) file\(s\)")
_DETECTOR_FIELDS = {"tool-rejection": "rejections", "interruption": "interruptions",
                    "explicit-correction": "corrections", "rephrase-storm": "fast_followups"}


class ModelUse(BaseModel):
    model: str
    effort: str | None = None    # the agent's effort or reasoning setting, where its file writes one
    agent_turns: int


class SessionFacts(BaseModel):
    id: str                      # s1, s2, ... in start order: the id `list_sessions` shows
    source: str
    project: str
    started: str                 # HH:MM
    ended: str
    minutes: float
    typed_turns: int             # turns where the user typed (a rejection or interruption counts)
    agent_turns: int
    tool_calls: int
    rejections: list[str] = []   # turn ids
    interruptions: list[str] = []
    corrections: list[str] = []
    fast_followups: list[str] = []
    prompt_chars_first_third: int | None = None   # mean typed-prompt length; None under 3 typed prompts
    prompt_chars_last_third: int | None = None
    hedges: int
    tools: dict[str, int] = {}
    skills: dict[str, int] = {}
    models: list[ModelUse] = []  # agent turns per model and effort, in first-use order; empty if the agent names none


class RepoFacts(BaseModel):
    repo: str
    sessions: int
    commits: int
    files_changed: int           # summed per commit: a file in two commits counts twice


class ConfigChange(BaseModel):
    file: str
    repo: str
    change: Literal["added", "modified"]
    commits: int
    diff: str                    # first to last commit of the day, redacted and cut; empty if added


class DayFacts(BaseModel):
    date: str
    sessions: list[SessionFacts]
    repos: list[RepoFacts]
    tools: dict[str, int]
    skills: dict[str, int]
    models_by_agent: dict[str, list[str]]   # per agent (source): the models its sessions used that day
    config_changes: list[ConfigChange]
    configs_without_history: int


# ── Sessions ──

def hhmm(ts) -> str:
    return ts.strftime("%H:%M")


def day_sessions(result: IngestResult, date: str) -> dict[str, NormalizedSession]:
    """The day's agent sessions by id (s1, s2, ...), in start order. Git commits are not sessions."""
    found = sorted((s for s in result.sessions if s.source != "git" and s.date == date),
                   key=lambda s: s.started_at.timestamp())
    return {f"s{n}": s for n, s in enumerate(found, 1)}


def full_parts(t: Turn) -> list[tuple[str, str]]:
    """`_turn_parts` without the caps: the whole text, as (kind, text) pieces.
    `kept` (a rejection, an interruption, a mode change) counts as typed."""
    if t.role == "assistant":
        return [("agent", t.content)] + ([("tool", "[tool calls] " + ", ".join(t.tool_names))] if t.tool_names else [])
    parts = []
    for kind, _ in full_agent._turn_parts(t):
        if kind == "kept":
            parts.append(("typed", t.content))
        elif kind == "typed":
            parts.append(("typed", t.user_text if t.user_text is not None else t.content))
        else:
            typed = t.user_text if t.user_text is not None else t.content
            parts.append(("tool", t.content.replace(typed, "", 1).strip() if typed else t.content))
    return parts


def _typed_prompt(t: Turn) -> str | None:
    """What the user wrote in a turn: not a rejection, an interruption or tool output."""
    if t.role != "user":
        return None
    if any(kind == "typed" for kind, _ in full_agent._turn_parts(t)):
        return t.user_text if t.user_text is not None else t.content
    return None


def first_message(s: NormalizedSession) -> str:
    for t in s.turns:
        if t.role == "user":
            for kind, text in full_parts(t):
                if kind == "typed":
                    return text
    return ""


def _is_skill(name: str) -> bool:
    return name == "Skill" or name.startswith("Skill:")


def _mean(values: list[int]) -> int:
    return round(sum(values) / len(values))


def _model_uses(s: NormalizedSession) -> list[ModelUse]:
    counts = Counter((t.model, t.effort) for t in s.turns if t.role == "assistant" and t.model)
    return [ModelUse(model=m, effort=e, agent_turns=n) for (m, e), n in counts.items()]


def session_facts(key: str, s: NormalizedSession) -> SessionFacts:
    typed_turns = sum(any(kind == "typed" for kind, _ in full_parts(t)) for t in s.turns if t.role == "user")
    found: dict[str, list[str]] = {f: [] for f in _DETECTOR_FIELDS.values()}
    for i, detector in normalized_predictions(s):
        if detector:
            found[_DETECTOR_FIELDS[detector]].append(full_agent.turn_id(s, i))
    prompts = [len(p) for t in s.turns if (p := _typed_prompt(t)) is not None]
    third = len(prompts) // 3
    names = Counter(n for t in s.turns for n in t.tool_names)
    skills = Counter(n.removeprefix("Skill:") for n in names.elements() if _is_skill(n))
    return SessionFacts(
        id=key, source=s.source, project=s.project_name,
        started=hhmm(s.started_at), ended=hhmm(s.ended_at), minutes=s.metadata.session_length_minutes,
        typed_turns=typed_turns,
        agent_turns=sum(1 for t in s.turns if t.role == "assistant" and t.content),
        tool_calls=sum(max(len(t.tool_names), int(t.has_tool_call)) for t in s.turns),
        **found,
        prompt_chars_first_third=_mean(prompts[:third]) if third else None,
        prompt_chars_last_third=_mean(prompts[-third:]) if third else None,
        hedges=sum(len(HEDGE_RE.findall(t.content)) for t in s.turns if t.role == "assistant"),
        tools={n: c for n, c in names.most_common() if not _is_skill(n)},
        skills=dict(skills.most_common()),
        models=_model_uses(s),
    )


def _top(counts: dict[str, int], n: int = TOP_TOOLS) -> str:
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return ",".join(f"{name}:{c}" for name, c in items[:n]) + (f",+{len(items) - n}" if len(items) > n else "")


def _models_column(f: SessionFacts) -> str:
    return ",".join(f"{u.model}{'/' + u.effort if u.effort else ''}:{u.agent_turns}" for u in f.models) or "-"


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def session_line(f: SessionFacts, s: NormalizedSession) -> str:
    """One session as `list_sessions` shows it, and as the full-mode block shows it."""
    trend = ("-" if f.prompt_chars_first_third is None
             else f"{f.prompt_chars_first_third}→{f.prompt_chars_last_third}")
    return (f"{f.id} {f.source} {f.project} {f.started}–{f.ended} typed={f.typed_turns} tools={f.tool_calls} "
            f"rej={len(f.rejections)} int={len(f.interruptions)} corr={len(f.corrections)} "
            f"fast={len(f.fast_followups)} agent={f.agent_turns} len={trend} hedge={f.hedges} "
            f"model={_models_column(f)} used={_top({**f.tools, **{'Skill:' + k: v for k, v in f.skills.items()}}) or '-'}"
            f' | "{_flat(first_message(s))[:FIRST_MESSAGE_CHARS]}"')


def session_block(result: IngestResult, date: str) -> str:
    """The full-mode Observer's view of the same facts: `list_sessions` without the tool."""
    lines = [session_line(session_facts(k, s), s) for k, s in day_sessions(result, date).items()]
    if not lines:
        return ""
    return ("## Session Facts\n\n"
            "Counted by code from the transcripts, so exact. Columns: typed turns, tool calls, "
            "rejections (rej), interruptions (int), correction words (corr), fast follow-ups (fast), "
            "agent turns, mean typed-prompt length in characters from the first third of the session "
            "to the last (len), agent hedges (hedge), models the agent named, as model/effort:agent turns (model; - if the agent writes none), "
            "tools and skills used with counts (used).\n\n"
            + "\n".join(lines))


# ── Commits against sessions, per repo ──

def repo_facts(result: IngestResult, date: str) -> list[RepoFacts]:
    """Per repo: its commits and the files they changed (from the git connector's own
    "Changed N file(s)" line), and how many sessions ran in it that day."""
    commits: Counter[str] = Counter()
    files: Counter[str] = Counter()
    for s in result.sessions:
        if s.source == "git" and s.date == date:
            repo = s.project_name.removesuffix(" (git)")
            for t in s.turns:
                if t.role == "user":
                    commits[repo] += 1
                elif m := _FILES_RE.match(t.content):
                    files[repo] += int(m.group(1))
    sessions = Counter(s.project_name for s in day_sessions(result, date).values())
    return [RepoFacts(repo=r, sessions=sessions[r], commits=commits[r], files_changed=files[r])
            for r in sorted({*commits, *sessions})]


# ── Config files changed on the day ──

def _config_change(c: AgentConfig, date: str) -> ConfigChange | None | Literal["no-history"]:
    path = Path(c.path)
    if not path.parent.is_dir():
        return "no-history"
    repo = Repo(work_tree=path.parent)
    if not repo.ok("rev-parse", "--is-inside-work-tree"):
        return "no-history"
    day = Date.fromisoformat(date)
    lo = datetime.combine(day, time.min).astimezone().timestamp()
    hi = datetime.combine(day + timedelta(days=1), time.min).astimezone().timestamp()
    name = path.name
    # Not `git log --since`: it stops walking at the first older commit, and rebased history is not in date order.
    log = repo.out("log", "--format=%H %ct", "--", name, check=False).splitlines()
    shas = [sha for sha, ct in (line.split() for line in log) if lo <= int(ct) < hi]
    if not shas:
        return None
    first, last = shas[-1], shas[0]
    before = repo.resolve(f"{first}^")
    existed = before is not None and repo.ok("cat-file", "-e", f"{before}:./{name}")
    change = "modified" if existed else "added"   # a deleted file is not a config file any more
    diff = ""
    if existed:
        raw = repo.out("diff", "--no-color", "--unified=1", before, last, "--", name, check=False)
        body = "\n".join(line for line in raw.splitlines()
                         if not line.startswith(("diff --git", "index ", "--- ", "+++ ")))
        body = redact(body)
        diff = body if len(body) <= DIFF_CHARS else f"{body[:DIFF_CHARS]}… [cut {len(body) - DIFF_CHARS:,} chars]"
    return ConfigChange(file=c.path, repo=repo_name(str(path.parent)), change=change, commits=len(shas), diff=diff)


def config_changes(configs: list[AgentConfig], date: str) -> tuple[list[ConfigChange], int]:
    """The config files with a commit on `date`, and how many files have no git history to ask.
    Edits not yet committed are not seen."""
    changes, without = [], 0
    for c in configs:
        found = _config_change(c, date)
        if found == "no-history":
            without += 1
        elif found is not None:
            changes.append(found)
    return changes, without


# ── The day ──

def day_facts(result: IngestResult, date: str) -> DayFacts:
    sessions = [session_facts(k, s) for k, s in day_sessions(result, date).items()]
    tools: Counter[str] = Counter()
    skills: Counter[str] = Counter()
    for f in sessions:
        tools.update(f.tools)
        skills.update(f.skills)
    models_by_agent: dict[str, list[str]] = {}
    for f in sessions:
        seen = models_by_agent.setdefault(f.source, [])
        seen += [u.model for u in f.models if u.model not in seen]
    changes, without = config_changes(result.configs, date)
    return DayFacts(date=date, sessions=sessions, repos=repo_facts(result, date),
                    tools=dict(tools.most_common()), skills=dict(skills.most_common()),
                    models_by_agent={a: m for a, m in models_by_agent.items() if m},
                    config_changes=changes, configs_without_history=without)


def format_stats(f: DayFacts) -> str:
    """`read_context("stats")`: the day's totals, tools and skills, commits against sessions per repo."""
    if not f.sessions and not f.repos:
        return "no sessions or commits that day"
    by_source = Counter(s.source for s in f.sessions)
    agents = ", ".join(f"{n} {k}" for k, n in sorted(by_source.items()))
    total = {
        "typed turns": sum(s.typed_turns for s in f.sessions),
        "tool calls": sum(s.tool_calls for s in f.sessions),
        "rej": sum(len(s.rejections) for s in f.sessions),
        "int": sum(len(s.interruptions) for s in f.sessions),
        "corr": sum(len(s.corrections) for s in f.sessions),
        "fast": sum(len(s.fast_followups) for s in f.sessions),
        "hedge": sum(s.hedges for s in f.sessions),
    }
    lines = [
        f"{len(f.sessions)} sessions ({agents}): " + ", ".join(f"{k} {v}" for k, v in total.items()),
        "tools: " + (", ".join(f"{k} {v}" for k, v in f.tools.items()) or "none"),
        "skills: " + (", ".join(f"{k} {v}" for k, v in f.skills.items()) or "none"),
        "models per agent: " + ("; ".join(f"{a} {', '.join(m)}" for a, m in sorted(f.models_by_agent.items()))
                                or "none named by any agent"),
        "commits against sessions, per repo:",
    ]
    lines += [f"  {r.repo}: {r.commits} commits, {r.files_changed} files changed, {r.sessions} sessions"
              for r in f.repos] or ["  none"]
    return "\n".join(lines)


def format_config_diff(f: DayFacts) -> str:
    """`read_context("config_diff")`: config files committed to git that day, each with its diff."""
    blocks = []
    for c in f.config_changes:
        head = f"[{c.repo}] {c.file}: {c.change} ({c.commits} commit{'' if c.commits == 1 else 's'})"
        blocks.append(f"{head}\n{c.diff}" if c.diff else head)
    foot = (f"{f.configs_without_history} config files are not in a git repo, so their changes are not known "
            "(edits not yet committed are not seen either).")
    return "\n\n".join(blocks + [foot]) if blocks else f"no config file was committed that day. {foot}"
