"""
Structured-output LLM call routed through the Claude Code CLI (`claude -p`).

Lets synthesis run on a Claude subscription model with no ANTHROPIC_API_KEY and no
per-token API billing — subscription auth only works inside the CLI, not through
pydantic-ai (see llm.py). This is the default (WISEN_SYNTH_MODEL=claude-cli:sonnet;
requires the `claude` CLI installed and logged in); WISEN_SYNTH_MODEL=api runs
synthesis on [model].model instead. Only synthesis reads this var; chat and the
Gardener use tools, which `claude -p` does not serve: they reach the subscription
through the Claude Agent SDK instead (wisen/claude_sdk.py).

`claude -p` is an agent, not a single-shot structured-output API: run inside the project
it loads MCP servers/skills/tools and wanders instead of answering. So we run it in a
neutral cwd of wisen's own (`config.cli_cwd()`, which the Claude Code connector skips, so
a run never shows up as a session to reflect on) with MCP and agentic tools disabled,
embed the JSON Schema in the prompt, ask for a bare JSON object, and validate the text
result into the pydantic model ourselves.
"""
import json
import os
import re
import subprocess
import time
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from wisen import config
from wisen.jobs import PermanentFailure

T = TypeVar("T", bound=BaseModel)

CLI_PREFIX = "claude-cli:"
# Default: synthesis runs on the Claude subscription. `sonnet` is the CLI's alias
# for its latest Sonnet. WISEN_SYNTH_MODEL=api runs it on [model].model instead.
DEFAULT_SYNTH_MODEL = "claude-cli:sonnet"
_TIMEOUT_S = 300
_ERROR_CHARS = 500
# Disable agentic tools so the model answers directly instead of exploring.
_DISALLOWED = (
    "Bash,Read,Write,Edit,Glob,Grep,Task,WebFetch,WebSearch,Skill,ToolSearch,"
    "TodoWrite,ReadMcpResourceTool,ListMcpResourcesTool,NotebookEdit,AskUserQuestion"
)


_NOT_INSTALLED = (
    "synthesis runs on your Claude subscription through the `claude` CLI, which is not installed: "
    "install Claude Code and run `claude auth login`, or set synth_model = \"api\" to use [model].model"
)
_NOT_LOGGED_IN = (
    "synthesis runs on your Claude subscription through the `claude` CLI, which is not logged in: "
    "run `claude auth login`, or set synth_model = \"api\" to use [model].model"
)
_COULD_NOT_CHECK = (
    "could not check the `claude` CLI (`claude auth status --json` gave no login state): "
    "synthesis needs it installed and logged in, or set synth_model = \"api\" to use [model].model"
)
# Misconfigurations: every run fails the same way, so they are not retried.
_PERMANENT = (_NOT_INSTALLED, _NOT_LOGGED_IN)
_PROBLEM_TTL_S = 60.0
_problem_cache: tuple[float, str | None] | None = None


def synth_model() -> str:
    return config.get("model", "synth_model", "WISEN_SYNTH_MODEL", DEFAULT_SYNTH_MODEL)


def is_cli_model() -> bool:
    return synth_model().startswith(CLI_PREFIX)


def _model_name() -> str:
    return synth_model().split(CLI_PREFIX, 1)[-1].strip()


def _cli_env() -> dict[str, str]:
    """The environment for `claude`, without ANTHROPIC_API_KEY: with it set the CLI
    bills the API, so wisen always leaves it out and the subscription login is used."""
    return {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}


def _probe_cli() -> str | None:
    """Why the `claude` CLI cannot run synthesis, as one line; None when it is
    installed and logged in."""
    try:
        proc = subprocess.run(
            ["claude", "auth", "status", "--json"], capture_output=True, text=True,
            env=_cli_env(), timeout=30, check=False,
        )
    except FileNotFoundError:
        return _NOT_INSTALLED
    except (OSError, subprocess.TimeoutExpired):
        return _COULD_NOT_CHECK
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return _COULD_NOT_CHECK
    if isinstance(payload, dict):
        if payload.get("loggedIn") is True:
            return None
        if payload.get("loggedIn") is False:
            return _NOT_LOGGED_IN
    return _COULD_NOT_CHECK


def cli_problem() -> str | None:
    """`_probe_cli()`, cached for a minute: `GET /health` asks on every request
    and each probe spawns the CLI."""
    global _problem_cache
    if _problem_cache is None or time.monotonic() - _problem_cache[0] >= _PROBLEM_TTL_S:
        _problem_cache = (time.monotonic(), _probe_cli())
    return _problem_cache[1]


def _extract_json_object(text: str) -> str:
    """Return the outermost {...} JSON object from a model text response."""
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError("no JSON object in claude -p result")
    return m.group(0)


def _result_event(stdout: str) -> dict | None:
    """The `type: "result"` event of a `claude -p --output-format json` payload (a JSON
    array of events, sometimes one object); None when stdout has none."""
    data = json.loads(stdout)
    events = data if isinstance(data, list) else [data]
    return next((e for e in events if isinstance(e, dict) and e.get("type") == "result"), None)


def _failure_reason(proc) -> str:
    """Why a non-zero `claude -p` run failed. The CLI writes its error to stdout, in the
    result event (`is_error: true`); fall back to stderr, then to the end of stdout."""
    try:
        event = _result_event(proc.stdout)
    except ValueError:
        event = None
    if event and event.get("is_error") and event.get("result"):
        return str(event["result"])[:_ERROR_CHARS]
    if proc.stderr.strip():
        return proc.stderr.strip()[:_ERROR_CHARS]
    return proc.stdout.strip()[-_ERROR_CHARS:]


def _parse_result(stdout: str, output_type: type[T]) -> T:
    """Extract the model's text result from a `claude -p --output-format json` payload
    and validate its JSON body into output_type. Raises on missing/invalid output."""
    event = _result_event(stdout)
    if event and event.get("is_error"):
        raise ValueError(f"claude -p reported an error: {str(event.get('result'))[:_ERROR_CHARS]}")
    result_text = event.get("result") if event else None
    if not result_text:
        raise ValueError("no result text in claude -p response")
    return output_type.model_validate_json(_extract_json_object(result_text))


def run_structured(system_prompt: str, user_prompt: str, output_type: type[T]) -> T:
    """Run one schema-constrained generation via `claude -p` on the subscription."""
    schema = json.dumps(output_type.model_json_schema())
    sys_prompt = (
        f"{system_prompt}\n\n"
        "Return ONLY a single JSON object that validates against this JSON Schema. "
        "No markdown fences, no commentary — just the raw JSON object.\n\n"
        f"JSON Schema:\n{schema}"
    )
    cmd = [
        "claude", "-p",
        "--model", _model_name(),
        "--append-system-prompt", sys_prompt,
        "--disallowedTools", _DISALLOWED,
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--output-format", "json",
    ]
    env = _cli_env()
    cwd = config.cli_cwd()
    cwd.mkdir(parents=True, exist_ok=True)

    last_err: Exception | None = None
    for _ in range(2):
        try:
            proc = subprocess.run(
                cmd, input=user_prompt, capture_output=True, text=True,
                env=env, timeout=_TIMEOUT_S, cwd=cwd,
                check=False,
            )
        except FileNotFoundError:
            raise PermanentFailure(_NOT_INSTALLED) from None
        except subprocess.TimeoutExpired as e:
            last_err = e
            continue
        if proc.returncode != 0:
            # A missing or logged-out CLI fails every retry the same way: say so
            # in one line, and fail the job instead of retrying it.
            if (problem := _probe_cli()) in _PERMANENT:
                raise PermanentFailure(problem)
            last_err = RuntimeError(f"claude -p exited {proc.returncode}: {_failure_reason(proc)}")
            continue
        try:
            return _parse_result(proc.stdout, output_type)
        except (ValueError, ValidationError, json.JSONDecodeError) as e:
            last_err = e
    raise RuntimeError(f"claude -p structured call failed: {last_err}")
