"""
The Synthesizer's tools. The Synthesizer's context holds only today's job (the
DayObservation and the DayFacts). It reads the rest through six tools:

  three over past Reflections   list_past_reflections, search_past_reflections,
                                read_past_reflection (the `reflections` table of
                                the store; wisen/reflection_tools.py, shared with
                                the chat agent)
  three over the harness        list_instruction_files_loaded, read_instruction_file,
                                list_past_file_proposals (wisen/synthesis/harness_tools.py)

What each tool returns and where it comes from is documented in those two files.
This file is what only the Synthesizer has: the date limit (only days before the
day being reflected on), the trace, and the two runners.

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
from pathlib import Path

from pydantic import ValidationError

from wisen import config
from wisen.reflection_tools import ReflectionTools, ToolError, tool_specs
from wisen.synthesis import harness_tools
from wisen.synthesis.claude_cli import synth_model
from wisen.synthesis.schema import ReflectionDraft

TRACE_DIR = Path("~/.wisen/synthesizer-traces").expanduser()
MAX_TURNS = 60           # the harness safety stop, not a budget
SERVER = "wisen_synthesizer"
_TOOL_PREFIX = f"mcp__{SERVER}__"
TOOL_SPECS = {**tool_specs(limited=True), **harness_tools.tool_specs()}


@dataclass
class Trace:
    calls: list[dict] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)


class HistoryTools(ReflectionTools):
    """The six tools over one store, for the Reflection of `date`: only days
    before it are readable. `files` is the view of the instruction files, `loads`
    the (harness, project) pairs of the day's sessions, `skills_used` the skills
    the day used. Adds the trace."""

    def __init__(self, store, date: str, files, loads: list[tuple[str, str]] | None, skills_used: set[str]):
        super().__init__(store, before=date)
        self.date = date
        self.harness = harness_tools.HarnessTools(files, store, loads, skills_used)
        self.trace = Trace()

    async def dispatch(self, name: str, a: dict) -> str:
        if name not in harness_tools.TOOL_NAMES:
            return await super().dispatch(name, a)
        try:
            return await self.harness.dispatch(name, a)
        except ToolError as e:
            return f"error: {e}"

    async def call(self, name: str, args: dict) -> str:
        began = time.monotonic()
        text = await self.dispatch(name, args)
        self.trace.calls.append({"tool": name, "args": args, "reply_chars": len(text),
                                 "at_s": round(began - self.trace.started, 1)})
        return text

    def summary(self) -> dict:
        return {
            "calls": self.trace.calls,
            "tool_calls": len(self.trace.calls),
            "days_read": sorted(self.days_read),
            "files_read": sorted(self.harness.files_read),
            "wall_s": round(time.monotonic() - self.trace.started, 1),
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
        tools=[],                        # no built-in tools: only ours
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
