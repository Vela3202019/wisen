"""
Observer, search mode (`--observer-mode search`, WISEN_OBSERVER_MODE=search).

Full mode puts the day's sessions in the context window. Here they stay in
memory, and the agent explores them through five tools, then returns the same
DayObservation. It starts with the Observer instructions, the date and the
number of sessions the day has. Nothing else.

The five tools do five different jobs (no two overlap), and each name says what
it returns:
  list_sessions       one index line per session, filtered by metadata only
  search_turns        keyword or regex over turn text
  read_session_turns  the turns of one session by position
  read_day_context    configs, yesterday's reflection, the day's commits,
                      day stats, config diffs
  list_merged_rules_to_watch
                      the merged rules on the watch list, each with its yes or
                      no behavior check (wisen/gardener/after_merge.py). Code
                      reads them from the store before the run, as it reads the
                      sessions; the tool only formats them

They read the turns already in memory; no file is read again. wisen sets no
token or tool-call budget. On the subscription the loop runs in the Claude
Agent SDK, so Claude Code's own harness runs it and compacts its context; the
one stop of ours is the harness `max_turns` safety limit, so a nightly job can
never loop forever. With an API model (`WISEN_SYNTH_MODEL=api`) a pydantic-ai
agent has the same five tools and no compaction.

The tool layer records which turn ids it returned. After the run, a
turn_correction naming any other id is dropped: the model can lose ids when its
context is compacted, and the record must not hold an id it never saw. A key
moment is dropped for the same reason, and when its quote is not in its turn
(wisen/synthesis/evidence.py). A watched situation is dropped when its watch_id
is not on the list, or its turn was not returned, or its quote is not in the turn.

Each run saves a trace (every tool call, turns read, sessions opened, coverage,
tokens, wall time) under ~/.wisen/observer-traces/. It holds no session text.
"""
import json
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from wisen import config
from wisen.ingestion.normalizer import NormalizedSession
from wisen.ingestion.pipeline import IngestResult
from wisen.jobs import PermanentFailure
from wisen.llm import is_subscription, subscription_refused
from wisen.synthesis import agent as full_agent
from wisen.synthesis import evidence, facts
from wisen.synthesis.claude_cli import is_cli_model, synth_model
from wisen.synthesis.prompt import OBSERVER_PROMPT
from wisen.synthesis.schema import DayObservation

TRACE_DIR = Path("~/.wisen/observer-traces").expanduser()
MAX_TURNS = 300          # the harness safety stop, not a budget
HIT_CAP = 20
SNIPPET_CHARS = 300
SERVER = "wisen_observer"
_TOOL_PREFIX = f"mcp__{SERVER}__"
_SCOPES = ("typed", "agent", "tool", "all")
DEFAULT_SCOPE = "typed+agent"
_CONTEXT_KINDS = ("configs", "yesterday", "commits", "stats", "config_diff")

TOOLS_PROMPT = """
---

## Your tools

The sessions of the day are not in this conversation. Four tools read them.
A fifth tool, list_merged_rules_to_watch, lists the merged rules to watch. Call it once, at the start.

When you have read what you need, reply with the DayObservation as one JSON object.
"""


class ToolError(Exception):
    """A bad tool call, answered to the model as text so it can fix the call."""


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


_hhmm = facts.hhmm
full_parts = facts.full_parts


@dataclass
class Trace:
    calls: list[dict] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)


class SearchTools:
    """The five tools over one day, plus what they returned. `watched` is the list of merged rules to watch."""

    def __init__(self, result: IngestResult, date: str, yesterday_doc: dict | None, watched: list):
        self.date = date
        self.watched = watched
        self.configs = result.configs
        self.yesterday_doc = yesterday_doc
        self.result = result
        self.ids = facts.day_sessions(result, date)
        self.sessions = list(self.ids.values())
        self.commits = result.day_commits(date)
        self.seen: set[str] = set()       # turn ids returned by search_turns or read_session_turns
        self.opened: set[str] = set()     # sessions read with read_session_turns
        self.hit_sessions: set[str] = set()
        self.trace = Trace()
        self._facts: dict[str, facts.SessionFacts] = {}
        self._day_facts: facts.DayFacts | None = None

    # ── helpers ──

    def _session(self, handle) -> tuple[str, NormalizedSession]:
        key = str(handle).strip()
        if key not in self.ids:
            raise ToolError(f"unknown session {key!r}; ids are s1 to s{len(self.ids)} (list_sessions shows them)")
        return key, self.ids[key]

    def _session_facts(self, key: str) -> facts.SessionFacts:
        if key not in self._facts:
            self._facts[key] = facts.session_facts(key, self.ids[key])
        return self._facts[key]

    def _day(self) -> facts.DayFacts:
        """The whole day's facts: the git history behind them is asked once, on first use."""
        if self._day_facts is None:
            self._day_facts = facts.day_facts(self.result, self.date)
        return self._day_facts

    # ── list_sessions ──

    def list_sessions(self, agent: str | None = None, project: str | None = None,
                      start: str | None = None, end: str | None = None) -> str:
        lines = []
        for key, s in self.ids.items():
            if agent and s.source.lower() != agent.lower():
                continue
            if project and project.lower() not in s.project_name.lower():
                continue
            if start and _hhmm(s.ended_at) < start:       # ended before the window
                continue
            if end and _hhmm(s.started_at) > end:         # started after the window
                continue
            lines.append(facts.session_line(self._session_facts(key), s))
        return "\n".join(lines) or "no session matches"

    # ── search_turns ──

    def search_turns(self, query: str, scope: str = DEFAULT_SCOPE, session: str | None = None) -> str:
        if scope not in (*_SCOPES, DEFAULT_SCOPE):
            raise ToolError(f"scope must be one of typed, agent, tool, all (default {DEFAULT_SCOPE}), not {scope!r}")
        kinds = {"typed", "agent", "tool"} if scope == "all" else set(scope.split("+"))
        if not query:
            raise ToolError("query is empty")
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
        pool = [self._session(session)] if session else list(self.ids.items())
        hits = []
        for key, s in pool:
            for i, t in enumerate(s.turns):
                for kind, text in full_parts(t):
                    if kind in kinds and (m := pattern.search(text)):
                        hits.append((t.timestamp.timestamp(), key, i, t, m, text))
                        break
        hits.sort(key=lambda h: (h[0], h[1], h[2]))
        lines = []
        for _, key, i, t, m, text in hits[:HIT_CAP]:
            tid = full_agent.turn_id(self.ids[key], i)
            self.seen.add(tid)
            self.hit_sessions.add(key)
            lines.append(f"id {tid} {key} #{i} {_hhmm(t.timestamp)} {'You' if t.role == 'user' else 'Agent'}: "
                         f"{self._around(text, m)}")
        if len(hits) > HIT_CAP:
            lines.append(f"{len(hits) - HIT_CAP} more, narrow the query")
        return "\n".join(lines) or "no match"

    @staticmethod
    def _around(text: str, m: re.Match) -> str:
        pad = max(0, (SNIPPET_CHARS - len(m.group(0))) // 2)
        lo, hi = max(0, m.start() - pad), min(len(text), m.end() + pad)
        return ("…" if lo else "") + _flat(text[lo:hi]) + ("…" if hi < len(text) else "")

    # ── read_session_turns ──

    def read_session_turns(self, session: str, from_: int, to: int, full: bool = False) -> str:
        key, s = self._session(session)
        try:
            lo, hi = int(from_), int(to)
        except (TypeError, ValueError):
            raise ToolError("from and to must be whole turn positions") from None
        if lo > hi:
            raise ToolError(f"from ({lo}) is after to ({hi})")
        if lo < 0 or hi >= len(s.turns):
            raise ToolError(f"session {key} has {len(s.turns)} turns, positions 0 to {len(s.turns) - 1}")
        self.opened.add(key)
        lines = []
        for i in range(lo, hi + 1):
            t = s.turns[i]
            parts = full_parts(t) if full else full_agent._turn_parts(t)
            if not parts:
                continue
            tid = full_agent.turn_id(s, i)
            self.seen.add(tid)
            prefix = "You" if t.role == "user" else "Agent"
            lines.append(f"#{i} {_hhmm(t.timestamp)}"
                         + (f" [user-turn-id {tid}]" if any(k in ("typed", "kept") for k, _ in parts) else ""))
            lines.extend(f"{prefix}: {text}" for _, text in parts)
        return "\n".join(lines) or "no text in these turns"

    # ── read_day_context ──

    def read_day_context(self, kind: str) -> str:
        if kind == "configs":
            text = "\n\n".join(full_agent._format_config(c) for c in self.configs[:20])
            return text or "no agent config files found"
        if kind == "yesterday":
            return full_agent._format_yesterday(self.yesterday_doc)
        if kind == "commits":
            return "\n\n".join(full_agent._format_session(s) for s in self.commits) or "no commits that day"
        if kind == "stats":
            return facts.format_stats(self._day())
        if kind == "config_diff":
            return facts.format_config_diff(self._day())
        raise ToolError(f"kind must be one of {', '.join(_CONTEXT_KINDS)}, not {kind!r}")

    # ── list_merged_rules_to_watch ──

    def list_merged_rules_to_watch(self) -> str:
        from wisen.gardener import after_merge

        return after_merge.format_watched(self.watched)

    # ── dispatch, trace ──

    def call(self, name: str, args: dict) -> str:
        began = time.monotonic()
        try:
            text = self._dispatch(name, args)
        except ToolError as e:
            text = f"error: {e}"
        self.trace.calls.append({"tool": name, "args": args, "reply_chars": len(text),
                                 "at_s": round(began - self.trace.started, 1)})
        return text

    def _dispatch(self, name: str, a: dict) -> str:
        if name == "list_sessions":
            return self.list_sessions(a.get("agent"), a.get("project"), a.get("start"), a.get("end"))
        if name == "search_turns":
            return self.search_turns(a.get("query", ""), a.get("scope") or DEFAULT_SCOPE, a.get("session"))
        if name == "read_session_turns":
            return self.read_session_turns(a.get("session"), a.get("from"), a.get("to"), bool(a.get("full", False)))
        if name == "read_day_context":
            return self.read_day_context(a.get("kind"))
        if name == "list_merged_rules_to_watch":
            return self.list_merged_rules_to_watch()
        raise ToolError(f"unknown tool {name}")

    def keep_seen(self, observation: DayObservation) -> int:
        """Drop the turn_corrections whose id no tool returned; how many dropped."""
        kept = [c for c in observation.turn_corrections if c.turn_id in self.seen]
        dropped = len(observation.turn_corrections) - len(kept)
        observation.turn_corrections = kept
        return dropped

    def keep_verified(self, observation: DayObservation) -> int:
        """Drop the key moments whose turn no tool returned or whose quote is not in it; how many dropped."""
        return evidence.keep_verified(observation, evidence.turn_texts(self.result, self.date), self.seen)

    def keep_verified_watched(self, observation: DayObservation) -> int:
        """Drop the watched situations that fail the check (wisen/synthesis/evidence.py); how many dropped."""
        return evidence.keep_verified_watched(
            observation, evidence.turn_texts(self.result, self.date), self.seen, {w.watch_id for w in self.watched})

    def summary(self) -> dict:
        return {
            "calls": self.trace.calls,
            "tool_calls": len(self.trace.calls),
            "turns_read": len(self.seen),
            "sessions_in_day": len(self.sessions),
            "sessions_opened": sorted(self.opened, key=lambda k: int(k[1:])),
            "sessions_with_search_hits": sorted(self.hit_sessions, key=lambda k: int(k[1:])),
            "coverage": round(len(self.opened) / len(self.sessions), 3) if self.sessions else None,
            "wall_s": round(time.monotonic() - self.trace.started, 1),
        }


# ── The five tools' schemas, shared by both runners ──

TOOL_SPECS = {
    "list_sessions": (
        ("Returns one index line for each session of the day. A line has the id, the agent, the project, "
        "the start and end time, and the first typed message. A line also has these counts: typed "
        "turns, tool calls, rejections (rej), interruptions (int), correction words (corr), and fast "
        "follow-ups (fast). It also has the agent turns (agent), the agent hedges (hedge), and the "
        "tools and skills used, with counts (used). "
        "The models the agent named for the session go in model, as model/effort:agent turns. "
        "The model column is \"-\" when the agent writes no model. "
        "The mean length of the typed prompts, in characters, goes from the first third of the session "
        "to the last third (len). Code makes the counts, and they are exact. The tool filters by "
        "metadata only. It never searches text."), {
        "type": "object", "properties": {
            "agent": {"type": "string", "description": "claude-code, codex, cursor, ..."},
            "project": {"type": "string", "description": "part of the project name"},
            "start": {"type": "string", "description": "HH:MM: sessions that end at or after it"},
            "end": {"type": "string", "description": "HH:MM: sessions that start at or before it"}}}),
    "search_turns": (
        ("Matches a keyword or a regex against the text of the turns of the day. Returns up to 20 hits "
        "in time order. A hit is `id <turn id> <session> #<position> <time> <speaker>: <text around the "
        "match>`. The scope `tool` covers tool calls (`[tool calls] Bash, Skill:name`) and tool output. "
        "The tool never reads by position."), {
        "type": "object", "properties": {
            "query": {"type": "string"},
            "scope": {"type": "string", "enum": [*_SCOPES, DEFAULT_SCOPE], "description": f"default {DEFAULT_SCOPE}"},
            "session": {"type": "string", "description": "limit to one session id, e.g. s3"}},
        "required": ["query"]}),
    "read_session_turns": (
        ("Returns the turns of one session by position. Both ends are included, and from = to is one "
        "turn. Each turn has its time. A typed turn also has `[user-turn-id <id>]`. Positions start at 0. "
        "The tool cuts long turns and marks each cut. It keeps the first and last 2,000 characters of a "
        "typed turn, 1,000 characters of an agent turn, and 200 characters of tool output. With "
        "full=true, the tool returns the whole text. It never searches."), {
        "type": "object", "properties": {
            "session": {"type": "string"},
            "from": {"type": "integer", "description": "first position, from 0"},
            "to": {"type": "integer", "description": "last position"},
            "full": {"type": "boolean", "description": "uncut text; default false"}},
        "required": ["session", "from", "to"]}),
    "read_day_context": (
        ("Returns one kind of day context. `configs`: the agent config files. `yesterday`: yesterday's "
        "Reflection. `commits`: the git commits of the day. `stats`: the totals of the day, the tools "
        "and skills, and commits against sessions for each repo. `config_diff`: the config files that "
        "git committed that day, with their diffs. It never returns session data."), {
        "type": "object", "properties": {"kind": {"type": "string", "enum": list(_CONTEXT_KINDS)}},
        "required": ["kind"]}),
    "list_merged_rules_to_watch": (
        ("Returns the merged rules on the watch list. Each item has a watch_id, the rule and the file that has it, "
         "why the rule was made, and one yes or no check. Use the watch_id in watched_situations. "
         "The tool never returns session data and never says which answer is right."),
        {"type": "object", "properties": {}}),
}


SYSTEM_PROMPT = OBSERVER_PROMPT + TOOLS_PROMPT


def _prompts(tools: SearchTools) -> tuple[str, str]:
    n = len(tools.sessions)
    return (SYSTEM_PROMPT,
            f"Observe and analyze {tools.date}.\n\nThe day has {n} session{'' if n == 1 else 's'}.")


# ── Runner 1: the Claude Agent SDK on the subscription (the harness runs and compacts the loop) ──

def _mcp_server(tools: SearchTools):
    from claude_agent_sdk import create_sdk_mcp_server, tool
    from mcp.types import ToolAnnotations

    def make(name: str, description: str, schema: dict):
        @tool(name, description, schema,
              annotations=ToolAnnotations(readOnlyHint=True, maxResultSizeChars=500_000))
        async def handler(args):
            text = tools.call(name, args)
            return {"content": [{"type": "text", "text": text}], "is_error": text.startswith("error: ")}
        return handler

    return create_sdk_mcp_server(SERVER, tools=[make(n, d, s) for n, (d, s) in TOOL_SPECS.items()])


async def _run_sdk(tools: SearchTools) -> tuple[DayObservation, dict]:
    from claude_agent_sdk import (
        ClaudeAgentOptions,
        ClaudeSDKError,
        ResultMessage,
        query,
    )

    system, prompt = _prompts(tools)
    cwd = config.cli_cwd()
    cwd.mkdir(parents=True, exist_ok=True)
    options = ClaudeAgentOptions(
        model=synth_model().split(":", 1)[-1].strip(),
        system_prompt=system,
        tools=[],                        # no built-in tools: only ours
        mcp_servers={SERVER: _mcp_server(tools)},
        strict_mcp_config=True,          # none of the developer's MCP servers
        allowed_tools=[_TOOL_PREFIX + n for n in TOOL_SPECS],
        setting_sources=[],              # none of their settings, hooks or CLAUDE.md
        max_turns=MAX_TURNS,
        cwd=cwd,                         # the Claude Code connector skips it
        cli_path=shutil.which("claude"),
        env={"ANTHROPIC_API_KEY": ""},   # the SDK merges env over os.environ: this blanks the shell's key
        output_format={"type": "json_schema", "schema": DayObservation.model_json_schema()},
    )
    final = None
    try:
        async for m in query(prompt=prompt, options=options):
            if isinstance(m, ResultMessage):
                final = m
    except ClaudeSDKError as e:
        raise RuntimeError(f"observer search: {e}") from e
    if final is None:
        raise RuntimeError("observer search: the SDK returned no result")
    run = {"runner": "claude-sdk", "usage": final.usage, "num_turns": final.num_turns,
           "sdk_duration_ms": final.duration_ms, "max_turns_hit": final.subtype == "error_max_turns"}
    if run["max_turns_hit"]:
        print(f"  [Stage 1] search Observer hit the safety stop of {MAX_TURNS} turns")
        raise RuntimeError(f"observer search stopped at the {MAX_TURNS}-turn safety limit")
    if final.is_error:
        raise RuntimeError(f"observer search: {final.result or final.subtype}")
    try:
        if final.structured_output is not None:
            return DayObservation.model_validate(final.structured_output), run
        return DayObservation.model_validate_json(_json_object(final.result or "")), run
    except (ValidationError, ValueError) as e:
        raise RuntimeError(f"observer search: the final reply is not a DayObservation: {e}") from e


def _json_object(text: str) -> str:
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError("no JSON object in the final reply")
    return m.group(0)


# ── Runner 2: a pydantic-ai agent on an API model (same tools, no compaction) ──

async def _run_api(tools: SearchTools, model: str) -> tuple[DayObservation, dict]:
    from pydantic_ai import Agent, Tool
    from pydantic_ai.usage import UsageLimits

    def make(name: str, description: str, schema: dict) -> Tool:
        def run(**args) -> str:
            return tools.call(name, args)
        return Tool.from_schema(run, name=name, description=description, json_schema=schema)

    system, prompt = _prompts(tools)
    agent = Agent(model=model, output_type=DayObservation, system_prompt=system, retries=2,
                  tools=[make(n, d, s) for n, (d, s) in TOOL_SPECS.items()])
    result = await agent.run(prompt, usage_limits=UsageLimits(request_limit=MAX_TURNS))
    usage = result.usage
    return result.output, {"runner": "pydantic-ai", "model": model, "max_turns_hit": False,
                           "usage": {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                                     "requests": usage.requests}}


# ── Entry ──

def save_trace(date: str, record: dict) -> Path:
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    part = f"-p{record['part']}" if "part" in record else ""   # one file per chunk of a big day
    path = TRACE_DIR / f"{date}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}{part}.json"
    path.write_text(json.dumps(record, indent=2, default=str))
    return path


def latest_trace(date: str) -> dict | None:
    """The newest saved trace of `date`'s search run, or None."""
    files = sorted(TRACE_DIR.glob(f"{date}-*.json")) if TRACE_DIR.is_dir() else []
    return json.loads(files[-1].read_text()) if files else None


async def observe(result: IngestResult, date: str, yesterday_doc: dict | None, model: str,
                  watched: list) -> DayObservation:
    """Stage 1 in search mode: same inputs and output as `agent.observe`."""
    tools = SearchTools(result, date, yesterday_doc, watched)
    print(f"  [Stage 1] Observer (search mode) exploring {len(tools.sessions)} sessions through tools "
          "(usually several minutes)...")
    if is_cli_model():
        if problem := subscription_refused([synth_model()]):
            raise PermanentFailure(problem)
        observation, run = await _run_sdk(tools)
    elif is_subscription(model):
        raise PermanentFailure(
            f'synth_model = "api" needs an API model, but WISEN_MODEL is {model}; '
            'set an API model or drop synth_model = "api" to use the subscription')
    else:
        observation, run = await _run_api(tools, model)
    dropped = tools.keep_seen(observation)
    moments_dropped = tools.keep_verified(observation)
    situations_dropped = tools.keep_verified_watched(observation)
    summary = tools.summary()
    path = save_trace(date, {"date": date, "observer_mode": "search", **run, **summary,
                              "turn_corrections_dropped": dropped,
                              "turn_corrections_kept": len(observation.turn_corrections),
                              "key_moments_dropped": moments_dropped,
                              "key_moments_kept": len(observation.key_moments),
                              "watched_situations_dropped": situations_dropped,
                              "watched_situations_kept": len(observation.watched_situations)})
    print(f"  [Stage 1] Done. Topics: {observation.topics_raw}")
    print(f"  [Stage 1] {summary['tool_calls']} tool calls, opened {len(summary['sessions_opened'])} of "
          f"{summary['sessions_in_day']} sessions, dropped {dropped} turn_corrections with unseen ids and "
          f"{moments_dropped} key moments without a verified quote, {situations_dropped} watched situations that failed the "
          f"check; trace {path}")
    return observation
