"""
The Synthesizer's history tools. The Synthesizer's context holds only today's
job (the DayObservation and the DayFacts); past days are read through three
tools over the `reflections` table of the local store.

What each tool returns, and where it comes from. Every value was written by the
Synthesizer on a past night and saved by `agent.save_reflection`; the tools only
read and format it, no model is involved:

  list_past_reflections(before_date, limit)
      one line per past day, newest first: date, alignment score and label,
      tldr bullets, topics (the `topic` of each mind_map_node)
  search_past_reflections(text)
      one line per field that contains `text`, newest first, up to HIT_CAP:
      date, field path, a snippet around the match
  read_past_reflection(date, fields)
      the named fields of one day's Reflection, as JSON

Only days before the day being reflected on are readable, so re-running an old
day never shows it its own future. An old day that lacks a field (`tldr`, for
one) returns the field's default, which is empty.

The runner is the search Observer's (wisen/synthesis/search_observer.py): the
Claude Agent SDK loop on the subscription, a pydantic-ai agent on an API model,
and one safety stop of ours, `max_turns`. Each run saves a trace (every tool
call, the days read, tokens, wall time) under ~/.wisen/synthesizer-traces/. It
holds no Reflection text.
"""
import json
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from datetime import date as Date
from pathlib import Path

from pydantic import ValidationError

from wisen import config
from wisen.synthesis.claude_cli import synth_model
from wisen.synthesis.schema import Reflection, ReflectionDraft

TRACE_DIR = Path("~/.wisen/synthesizer-traces").expanduser()
MAX_TURNS = 60           # the harness safety stop, not a budget
HIT_CAP = 20
LIST_CAP = 60
SNIPPET_CHARS = 200
SERVER = "wisen_synthesizer"
_TOOL_PREFIX = f"mcp__{SERVER}__"
# Every Reflection field but the date, which is the key. Fields an old document
# still holds but the model dropped are not in it, so they cannot be read.
READABLE_FIELDS = [name for name in Reflection.model_fields if name != "date"]


class ToolError(Exception):
    """A bad tool call, answered to the model as text so it can fix the call."""


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _leaves(value, path: str):
    """(path, text) of every string inside a field value."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _leaves(v, f"{path}[{i}]")


@dataclass
class Trace:
    calls: list[dict] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)


class HistoryTools:
    """The three tools over one store, for the Reflection of `date`."""

    def __init__(self, store, date: str):
        self.store = store
        self.date = date
        self.days_read: set[str] = set()   # days opened with read_past_reflection
        self.trace = Trace()

    def _day(self, value, name: str) -> str:
        try:
            return Date.fromisoformat(str(value)).isoformat()
        except ValueError:
            raise ToolError(f"{name} must be a date as YYYY-MM-DD, not {value!r}") from None

    # ── list_past_reflections ──

    async def list_past_reflections(self, before_date: str, limit: int) -> str:
        before = min(self._day(before_date, "before_date"), self.date)
        if not isinstance(limit, int) or not 1 <= limit <= LIST_CAP:
            raise ToolError(f"limit must be a whole number from 1 to {LIST_CAP}")
        docs = await self.store.list_reflections(limit=limit, before=before)
        lines = [
            f"{d['date']} {d.get('alignment_score')} {d.get('alignment_label')} | "
            f"tldr: {' / '.join(d.get('tldr') or [])} | "
            f"topics: {', '.join(n['topic'] for n in d.get('mind_map_nodes') or [])}"
            for d in docs
        ]
        return "\n".join(lines) or f"no reflection before {before}"

    # ── search_past_reflections ──

    async def search_past_reflections(self, text: str) -> str:
        if not text or not text.strip():
            raise ToolError("text is empty")
        needle = text.strip().lower()
        hits = []
        for d in await self.store.list_reflections(before=self.date):
            for name in READABLE_FIELDS:
                for path, value in _leaves(d.get(name), name):
                    if (at := value.lower().find(needle)) >= 0:
                        hits.append((d["date"], path, value, at))
                        break                      # one hit per field
        lines = []
        for day, path, value, at in hits[:HIT_CAP]:
            pad = max(0, (SNIPPET_CHARS - len(needle)) // 2)
            lo, hi = max(0, at - pad), min(len(value), at + len(needle) + pad)
            lines.append(f"{day} {path}: " + ("…" if lo else "") + _flat(value[lo:hi]) + ("…" if hi < len(value) else ""))
        if len(hits) > HIT_CAP:
            lines.append(f"{len(hits) - HIT_CAP} more, narrow the text")
        return "\n".join(lines) or "no match"

    # ── read_past_reflection ──

    async def read_past_reflection(self, date: str, fields: list[str]) -> str:
        day = self._day(date, "date")
        if day >= self.date:
            raise ToolError(f"date must be before {self.date}")
        if not isinstance(fields, list) or not fields:
            raise ToolError("fields must be a list of field names")
        if bad := [f for f in fields if f not in READABLE_FIELDS]:
            raise ToolError(f"unknown fields {bad}; fields are {', '.join(READABLE_FIELDS)}")
        doc = await self.store.get_reflection(day)
        if doc is None:
            raise ToolError(f"no reflection for {day}; list_past_reflections shows the days that have one")
        self.days_read.add(day)
        out = {"date": day}
        for name in fields:
            if name in doc:
                out[name] = doc[name]
            else:                                   # an old day: the field's default (empty), as a stored doc loads
                info = Reflection.model_fields[name]
                out[name] = None if info.is_required() else info.get_default(call_default_factory=True)
        return json.dumps(out, ensure_ascii=False, indent=1)

    # ── dispatch, trace ──

    async def call(self, name: str, args: dict) -> str:
        began = time.monotonic()
        try:
            text = await self._dispatch(name, args)
        except ToolError as e:
            text = f"error: {e}"
        self.trace.calls.append({"tool": name, "args": args, "reply_chars": len(text),
                                 "at_s": round(began - self.trace.started, 1)})
        return text

    async def _dispatch(self, name: str, a: dict) -> str:
        if name == "list_past_reflections":
            return await self.list_past_reflections(a.get("before_date"), a.get("limit"))
        if name == "search_past_reflections":
            return await self.search_past_reflections(a.get("text", ""))
        if name == "read_past_reflection":
            return await self.read_past_reflection(a.get("date"), a.get("fields"))
        raise ToolError(f"unknown tool {name}")

    def summary(self) -> dict:
        return {
            "calls": self.trace.calls,
            "tool_calls": len(self.trace.calls),
            "days_read": sorted(self.days_read),
            "wall_s": round(time.monotonic() - self.trace.started, 1),
        }


# ── The three tools' schemas, shared by both runners ──

TOOL_SPECS = {
    "list_past_reflections": (
        ("One line per past day, newest first: date, alignment score and label, tldr bullets, topics. "
         "Only days before the day you reflect on."), {
            "type": "object", "properties": {
                "before_date": {"type": "string", "description": "YYYY-MM-DD: only days strictly earlier"},
                "limit": {"type": "integer", "description": f"how many days, 1 to {LIST_CAP}"}},
            "required": ["before_date", "limit"]}),
    "search_past_reflections": (
        ("The past days whose Reflection text contains the text (case-insensitive, not a regex). One line per "
         f"matching field, newest first, up to {HIT_CAP}: date, field, a snippet. Only days before the day you "
         "reflect on."), {
            "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}),
    "read_past_reflection": (
        ("The named fields of one past day's Reflection, as JSON. An old day can lack a field: it comes back "
         "empty."), {
            "type": "object", "properties": {
                "date": {"type": "string", "description": "YYYY-MM-DD, before the day you reflect on"},
                "fields": {"type": "array", "items": {"type": "string", "enum": READABLE_FIELDS}}},
            "required": ["date", "fields"]}),
}


def _prompt(date: str, context: str) -> str:
    return f"Synthesize the Reflection for {date}.\n\n{context}"


# ── Runner 1: the Claude Agent SDK on the subscription ──

def _mcp_server(tools: HistoryTools):
    from claude_agent_sdk import create_sdk_mcp_server, tool
    from mcp.types import ToolAnnotations

    def make(name: str, description: str, schema: dict):
        @tool(name, description, schema, annotations=ToolAnnotations(readOnlyHint=True))
        async def handler(args):
            text = await tools.call(name, args)
            return {"content": [{"type": "text", "text": text}], "is_error": text.startswith("error: ")}
        return handler

    return create_sdk_mcp_server(SERVER, tools=[make(n, d, s) for n, (d, s) in TOOL_SPECS.items()])


async def run_sdk(tools: HistoryTools, system: str, context: str) -> tuple[ReflectionDraft, dict]:
    from claude_agent_sdk import (
        ClaudeAgentOptions,
        ClaudeSDKError,
        ResultMessage,
        query,
    )

    cwd = config.cli_cwd()
    cwd.mkdir(parents=True, exist_ok=True)
    options = ClaudeAgentOptions(
        model=synth_model().split(":", 1)[-1].strip(),
        system_prompt=system,
        tools=[],                        # no built-in tools: only the three
        mcp_servers={SERVER: _mcp_server(tools)},
        strict_mcp_config=True,          # none of the developer's MCP servers
        allowed_tools=[_TOOL_PREFIX + n for n in TOOL_SPECS],
        setting_sources=[],              # none of their settings, hooks or CLAUDE.md
        max_turns=MAX_TURNS,
        cwd=cwd,                         # the Claude Code connector skips it
        cli_path=shutil.which("claude"),
        env={"ANTHROPIC_API_KEY": ""},   # blanks the shell's key so the subscription is used
        output_format={"type": "json_schema", "schema": ReflectionDraft.model_json_schema()},
    )
    final = None
    try:
        async for m in query(prompt=_prompt(tools.date, context), options=options):
            if isinstance(m, ResultMessage):
                final = m
    except ClaudeSDKError as e:
        raise RuntimeError(f"synthesizer: {e}") from e
    if final is None:
        raise RuntimeError("synthesizer: the SDK returned no result")
    run = {"runner": "claude-sdk", "usage": final.usage, "num_turns": final.num_turns,
           "sdk_duration_ms": final.duration_ms, "max_turns_hit": final.subtype == "error_max_turns"}
    if run["max_turns_hit"]:
        print(f"  [Stage 2] Synthesizer hit the safety stop of {MAX_TURNS} turns")
        raise RuntimeError(f"synthesizer stopped at the {MAX_TURNS}-turn safety limit")
    if final.is_error:
        raise RuntimeError(f"synthesizer: {final.result or final.subtype}")
    try:
        if final.structured_output is not None:
            return ReflectionDraft.model_validate(final.structured_output), run
        m = re.search(r"\{.*\}", final.result or "", re.DOTALL)
        if not m:
            raise ValueError("no JSON object in the final reply")
        return ReflectionDraft.model_validate_json(m.group(0)), run
    except (ValidationError, ValueError) as e:
        raise RuntimeError(f"synthesizer: the final reply is not a Reflection: {e}") from e


# ── Runner 2: a pydantic-ai agent on an API model ──

async def run_api(tools: HistoryTools, system: str, context: str, model) -> tuple[ReflectionDraft, dict]:
    from pydantic_ai import Agent, Tool
    from pydantic_ai.usage import UsageLimits

    def make(name: str, description: str, schema: dict) -> Tool:
        async def run(**args) -> str:
            return await tools.call(name, args)
        return Tool.from_schema(run, name=name, description=description, json_schema=schema)

    agent = Agent(model=model, output_type=ReflectionDraft, system_prompt=system, retries=2,
                  tools=[make(n, d, s) for n, (d, s) in TOOL_SPECS.items()])
    result = await agent.run(_prompt(tools.date, context), usage_limits=UsageLimits(request_limit=MAX_TURNS))
    usage = result.usage
    return result.output, {"runner": "pydantic-ai", "model": str(model), "max_turns_hit": False,
                           "usage": {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                                     "requests": usage.requests}}


def save_trace(date: str, record: dict) -> Path:
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    path = TRACE_DIR / f"{date}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(record, indent=2, default=str))
    return path
