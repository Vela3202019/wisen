"""
Observer, search mode (`--observer-mode search`, WISEN_OBSERVER_MODE=search).

Full mode puts the day's sessions in the context window. Here they stay in
memory, and the agent explores them through four tools, then returns the same
DayObservation. It starts with the Observer instructions, the date and the
number of sessions the day has. Nothing else.

The four tools do four different jobs (no two overlap):
  list_sessions   one index line per session, filtered by metadata only
  search          keyword or regex over turn text
  read_turns      turns by position
  read_context    configs, yesterday's reflection, the day's commits

They read the turns already in memory; no file is read again. wisen sets no
token or tool-call budget. On the subscription the loop runs in the Claude
Agent SDK, so Claude Code's own harness runs it and compacts its context; the
one stop of ours is the harness `max_turns` safety limit, so a nightly job can
never loop forever. With an API model (`WISEN_SYNTH_MODEL=api`) a pydantic-ai
agent has the same four tools and no compaction.

The tool layer records which turn ids it returned. After the run, a
turn_correction naming any other id is dropped: the model can lose ids when its
context is compacted, and the record must not hold an id it never saw.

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
from wisen.evals.miner import normalized_predictions
from wisen.ingestion.normalizer import NormalizedSession, Turn
from wisen.ingestion.pipeline import IngestResult
from wisen.jobs import PermanentFailure
from wisen.llm import is_subscription, subscription_refused
from wisen.synthesis import agent as full_agent
from wisen.synthesis.claude_cli import is_cli_model, synth_model
from wisen.synthesis.prompt import OBSERVER_PROMPT
from wisen.synthesis.schema import DayObservation

TRACE_DIR = Path("~/.wisen/observer-traces").expanduser()
MAX_TURNS = 300          # the harness safety stop, not a budget
HIT_CAP = 20
SNIPPET_CHARS = 300
FIRST_MESSAGE_CHARS = 300
SERVER = "wisen_observer"
_TOOL_PREFIX = f"mcp__{SERVER}__"
_SCOPES = ("typed", "agent", "tool", "all")
DEFAULT_SCOPE = "typed+agent"
_CONTEXT_KINDS = ("configs", "yesterday", "commits")
_DETECTOR_COLUMNS = {"tool-rejection": "rej", "interruption": "int",
                     "explicit-correction": "corr", "rephrase-storm": "fast"}

TOOLS_PROMPT = """
---

## Your tools

The day's sessions are not in this conversation. Four tools read them. Each does one job.

- list_sessions(agent?, project?, start?, end?): one index line per session: id, agent, project,
  start–end time, typed turns, tool calls, and counts of rejections (rej), interruptions (int),
  correction words (corr) and fast follow-ups (fast), then the first typed message. It filters
  by metadata only and never searches text. `start` and `end` are HH:MM.
- search(query, scope?, session?): keyword or regex match over turn text. `scope` is typed,
  agent, tool or all (default typed+agent). Returns up to 20 hits in time order, each with
  the turn id, session, position, time, speaker and the text around the match. It never reads
  by position.
- read_turns(session, from, to, full?): the turns of one session by position, both ends
  included, from = to for one turn. Positions start at 0. The default view cuts long turns
  as the notes below say; full=true gives the whole text. It never searches.
- read_context(kind): `configs` (agent config files), `yesterday` (yesterday's Reflection)
  or `commits` (the day's git commits). It never returns session data.

A turn id appears as `[user-turn-id …]` in read_turns and as `id …` in search hits. In
turn_corrections, use only ids you saw in a tool reply. In read_turns, a typed turn is
cut to its first and last 2,000 characters, an agent turn to 1,000 and tool output to
200, and the cut is marked.

When you have read what you need, reply with the DayObservation as one JSON object.
"""


class ToolError(Exception):
    """A bad tool call, answered to the model as text so it can fix the call."""


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _hhmm(ts: datetime) -> str:
    return ts.strftime("%H:%M")


def full_parts(t: Turn) -> list[tuple[str, str]]:
    """`_turn_parts` without the caps: the whole text, as (kind, text) pieces.
    `kept` (a rejection, an interruption, a mode change) counts as typed."""
    if t.role == "assistant":
        return [("agent", t.content)]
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


@dataclass
class Trace:
    calls: list[dict] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)


class SearchTools:
    """The four tools over one day, plus what they returned."""

    def __init__(self, result: IngestResult, date: str, yesterday_doc: dict | None):
        self.date = date
        self.configs = result.configs
        self.yesterday_doc = yesterday_doc
        self.sessions = [s for s in result.sessions if s.source != "git" and s.date == date]
        self.sessions.sort(key=lambda s: s.started_at.timestamp())
        self.commits = [s for s in result.sessions if s.source == "git" and s.date == date]
        self.ids = {f"s{n}": s for n, s in enumerate(self.sessions, 1)}
        self.seen: set[str] = set()       # turn ids returned by search or read_turns
        self.opened: set[str] = set()     # sessions read with read_turns
        self.hit_sessions: set[str] = set()
        self.trace = Trace()
        self._counts: dict[str, dict[str, int]] = {}

    # ── helpers ──

    def _session(self, handle) -> tuple[str, NormalizedSession]:
        key = str(handle).strip()
        if key not in self.ids:
            raise ToolError(f"unknown session {key!r}; ids are s1 to s{len(self.ids)} (list_sessions shows them)")
        return key, self.ids[key]

    def _detections(self, key: str) -> dict[str, int]:
        if key not in self._counts:
            counts = dict.fromkeys(_DETECTOR_COLUMNS.values(), 0)
            for _, detector in normalized_predictions(self.ids[key]):
                if detector:
                    counts[_DETECTOR_COLUMNS[detector]] += 1
            self._counts[key] = counts
        return self._counts[key]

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
            typed = [full_parts(t) for t in s.turns if t.role == "user"]
            typed_turns = sum(any(kind == "typed" for kind, _ in parts) for parts in typed)
            tool_calls = sum(max(len(t.tool_names), int(t.has_tool_call)) for t in s.turns)
            first = next((text for parts in typed for kind, text in parts if kind == "typed"), "")
            counts = self._detections(key)
            lines.append(
                f"{key} {s.source} {s.project_name} {_hhmm(s.started_at)}–{_hhmm(s.ended_at)} "
                f"typed={typed_turns} tools={tool_calls} "
                + " ".join(f"{name}={counts[name]}" for name in _DETECTOR_COLUMNS.values())
                + f' | "{_flat(first)[:FIRST_MESSAGE_CHARS]}"')
        return "\n".join(lines) or "no session matches"

    # ── search ──

    def search(self, query: str, scope: str = DEFAULT_SCOPE, session: str | None = None) -> str:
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

    # ── read_turns ──

    def read_turns(self, session: str, from_: int, to: int, full: bool = False) -> str:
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

    # ── read_context ──

    def read_context(self, kind: str) -> str:
        if kind == "configs":
            text = "\n\n".join(full_agent._format_config(c) for c in self.configs[:20])
            return text or "no agent config files found"
        if kind == "yesterday":
            return full_agent._format_yesterday(self.yesterday_doc)
        if kind == "commits":
            return "\n\n".join(full_agent._format_session(s) for s in self.commits) or "no commits that day"
        raise ToolError(f"kind must be one of {', '.join(_CONTEXT_KINDS)}, not {kind!r}")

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
        if name == "search":
            return self.search(a.get("query", ""), a.get("scope") or DEFAULT_SCOPE, a.get("session"))
        if name == "read_turns":
            return self.read_turns(a.get("session"), a.get("from"), a.get("to"), bool(a.get("full", False)))
        if name == "read_context":
            return self.read_context(a.get("kind"))
        raise ToolError(f"unknown tool {name}")

    def keep_seen(self, observation: DayObservation) -> int:
        """Drop the turn_corrections whose id no tool returned; how many dropped."""
        kept = [c for c in observation.turn_corrections if c.turn_id in self.seen]
        dropped = len(observation.turn_corrections) - len(kept)
        observation.turn_corrections = kept
        return dropped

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


# ── The four tools' schemas, shared by both runners ──

TOOL_SPECS = {
    "list_sessions": ("Index lines for the day's sessions, filtered by metadata only. Never searches text.", {
        "type": "object", "properties": {
            "agent": {"type": "string", "description": "claude-code, codex, cursor, ..."},
            "project": {"type": "string", "description": "part of the project name"},
            "start": {"type": "string", "description": "HH:MM: sessions that end at or after it"},
            "end": {"type": "string", "description": "HH:MM: sessions that start at or before it"}}}),
    "search": ("Keyword or regex match over turn text. Up to 20 hits in time order. Never reads by position.", {
        "type": "object", "properties": {
            "query": {"type": "string"},
            "scope": {"type": "string", "enum": [*_SCOPES, DEFAULT_SCOPE], "description": f"default {DEFAULT_SCOPE}"},
            "session": {"type": "string", "description": "limit to one session id, e.g. s3"}},
        "required": ["query"]}),
    "read_turns": ("Turns of one session by position, both ends included (from = to is one turn). Never searches.", {
        "type": "object", "properties": {
            "session": {"type": "string"},
            "from": {"type": "integer", "description": "first position, from 0"},
            "to": {"type": "integer", "description": "last position"},
            "full": {"type": "boolean", "description": "uncut text; default false"}},
        "required": ["session", "from", "to"]}),
    "read_context": ("Agent configs, yesterday's Reflection or the day's git commits. Never session data.", {
        "type": "object", "properties": {"kind": {"type": "string", "enum": list(_CONTEXT_KINDS)}},
        "required": ["kind"]}),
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
        tools=[],                        # no built-in tools: only the four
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

def _save_trace(date: str, record: dict) -> Path:
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    path = TRACE_DIR / f"{date}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(record, indent=2, default=str))
    return path


def latest_trace(date: str) -> dict | None:
    """The newest saved trace of `date`'s search run, or None."""
    files = sorted(TRACE_DIR.glob(f"{date}-*.json")) if TRACE_DIR.is_dir() else []
    return json.loads(files[-1].read_text()) if files else None


async def observe(result: IngestResult, date: str, yesterday_doc: dict | None, model: str) -> DayObservation:
    """Stage 1 in search mode: same inputs and output as `agent.observe`."""
    tools = SearchTools(result, date, yesterday_doc)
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
    summary = tools.summary()
    path = _save_trace(date, {"date": date, "observer_mode": "search", **run, **summary,
                              "turn_corrections_dropped": dropped,
                              "turn_corrections_kept": len(observation.turn_corrections)})
    print(f"  [Stage 1] Done. Topics: {observation.topics_raw}")
    print(f"  [Stage 1] {summary['tool_calls']} tool calls, opened {len(summary['sessions_opened'])} of "
          f"{summary['sessions_in_day']} sessions, dropped {dropped} turn_corrections with unseen ids; "
          f"trace {path}")
    return observation
