"""
Headless runs of the agent under test, in the harness of the original session with its recorded model
(a Pi session runs in Pi, a Claude Code session runs in Claude Code). One run starts from the case's cut and
stops where the agent's turn ends: the next point where the original session had a real user message. wisen
never writes a user reply.

`prepare_run` makes a run's folder: a fresh copy of the case's world, the arm's files over it, the arm's cut
session. Each runner builds its command, runs it with the seal on (wisen/replay/hook.py or guard.ts, so every
shell call goes through wisen/replay/sandbox.py), and reads the harness's event stream into a `RunTrace`.

The runs use the owner's subscription: the Claude CLI's login, or Pi's OAuth login. `subscription_problem`
refuses anything else, and the environment of a run never holds an API key.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from wisen.evals.replay import stage_config
from wisen.replay import enabled, raw
from wisen.replay.sandbox import (
    BILLING_PREFIXES,
    billing_problem,
    control_dir,
    helper_prefix,
)

RUN_TIMEOUT_S = 900
TOOL_CAP = 60
PI_AUTH = Path.home() / ".pi" / "agent" / "auth.json"
GUARD = Path(__file__).with_name("guard.ts")
# Where the owner's later sessions and wisen's own data live: a run reads none of them.
HISTORY_DIRS = (".claude/projects", ".claude/history.jsonl", ".claude/file-history", ".claude/todos",
                ".pi/agent/sessions", ".wisen", ".codex", ".gemini", ".cursor", ".local/share/opencode")


@dataclass
class RunTrace:
    status: str                    # finished | error | timeout
    tool_calls: list[raw.ToolCall] = field(default_factory=list)
    reply: str = ""
    reasoning: list[str] = field(default_factory=list)   # thinking and text the agent wrote before its last action
    error: str | None = None
    tokens: int = 0


def subscription_problem(source: str, model: raw.RecordedModel) -> str | None:
    """Why this run would not be on the owner's subscription, or None. Code checks it completely: the key is in
    the environment or it is not; the Pi provider's login is OAuth or it is not."""
    if name := billing_problem():
        return f"{name} is set; a replay never runs on an API key or a cloud account"
    if source == "pi":
        try:
            entry = json.loads(PI_AUTH.read_text()).get(model.provider or "")
        except (OSError, json.JSONDecodeError):
            entry = None
        if not isinstance(entry, dict) or entry.get("type") != "oauth":
            return f"Pi has no OAuth login for {model.provider}; a replay never runs on an API key"
    return None


# Files of the world that configure hooks, permissions or servers. A hook would run outside the seal, so a run's
# world has none; both arms lose them alike.
UNSEALED_CONFIG = (".claude/settings.json", ".claude/settings.local.json", ".mcp.json")


def prepare_run(case_root: Path, arm: str, run_dir: Path, cap: int = TOOL_CAP, stage=stage_config) -> dict:
    """The run folder of one run: `world` (a copy of the case's world, the arm's files over it), `config`
    (Claude Code's config dir: the login and the arm's home files), `run.json`. Returns run.json. `stage` puts
    the login in the config dir."""
    case = json.loads((case_root / "case.json").read_text())
    arm_dir = case_root / "arms" / arm
    run_dir.mkdir(parents=True)
    ctl = control_dir(run_dir)
    ctl.mkdir()
    world = run_dir / "world"
    shutil.copytree(case_root / "world", world, symlinks=True)
    overlay = arm_dir / "overlay" / "world"
    for f in overlay.rglob("*") if overlay.is_dir() else []:
        if f.is_file() and (dest := world / f.relative_to(overlay)).is_symlink():
            dest.unlink()    # a file of the arm is never written through a link of the clone
    if overlay.is_dir():
        shutil.copytree(overlay, world, symlinks=True, dirs_exist_ok=True)
    for rel in UNSEALED_CONFIG:
        (world / rel).unlink(missing_ok=True)
    config = run_dir / "config"
    if case["source"] == "claude-code":
        stage(None, config)       # the login is only for the harness process, and only Claude Code needs it
    else:
        config.mkdir()
    if (arm_dir / "overlay" / "config").is_dir():
        shutil.copytree(arm_dir / "overlay" / "config", config, dirs_exist_ok=True)
    home = Path.home()
    info = {"orig": case["project_path"], "world": str(world.resolve()), "cwd": str(world.resolve()),
            "cap": cap, "arm": arm,
            "deny_read": [case["project_path"], *(str((home / d).resolve()) for d in HISTORY_DIRS)]}
    (ctl / "run.json").write_text(json.dumps(info))
    return info


def _env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "SSH_AUTH_SOCK" and not k.startswith(BILLING_PREFIXES)}
    env.update(extra)
    return env


def _blocks(content) -> list[dict]:
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


class ClaudeCodeRunner:
    """Claude Code, headless: `claude -p` resumes the arm's cut session in the run's world."""

    def command(self, case_root: Path, run_dir: Path, arm: str, python: str = sys.executable) -> tuple[list[str], dict]:
        case = json.loads((case_root / "case.json").read_text())
        info = json.loads((control_dir(run_dir) / "run.json").read_text())
        hook = f"{helper_prefix(python)} wisen.replay.hook {shlex.quote(str(case_root))} {shlex.quote(str(run_dir))}"
        settings = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": hook}]}]}}
        # The arm's cut session goes where Claude Code looks for the session of this working folder.
        cwd = os.path.realpath(info["cwd"])
        folder = run_dir / "config" / "projects" / raw.project_dir_name(cwd)
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy(case_root / "arms" / arm / "session.jsonl", folder / f"{case['session_id']}.jsonl")
        argv = ["claude", "-p", (case_root / "input.txt").read_text(),
                "--resume", case["session_id"], "--fork-session",
                "--output-format", "stream-json", "--verbose",
                "--model", case["model"]["id"],
                "--system-prompt", (case_root / "arms" / arm / "system.txt").read_text(),
                "--tools", "Bash,Read,Edit,Write,Glob,Grep",
                "--setting-sources", "user,project",
                "--settings", json.dumps(settings),
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--max-turns", str(info["cap"])]
        return argv, _env({"CLAUDE_CONFIG_DIR": str(run_dir / "config")})

    def parse(self, stdout: str) -> RunTrace:
        trace, pending = RunTrace("error", error="claude -p returned no result"), {}
        for line in stdout.splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("type") == "assistant":
                for c in _blocks((d.get("message") or {}).get("content")):
                    if c.get("type") == "tool_use":
                        call = raw.ToolCall(c.get("name", ""), c.get("input") or {})
                        trace.tool_calls.append(call)
                        pending[c.get("id")] = call
                    elif c.get("type") in ("text", "thinking"):
                        trace.reasoning.append(c.get("text") or c.get("thinking") or "")
            elif d.get("type") == "user":
                for c in _blocks((d.get("message") or {}).get("content")):
                    if c.get("type") == "tool_result" and c.get("tool_use_id") in pending:
                        pending[c["tool_use_id"]].result = raw._result_text(c.get("content"))
            elif d.get("type") == "result":
                usage = d.get("usage") or {}
                trace.tokens = sum(usage.get(k) or 0 for k in (
                    "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
                if d.get("is_error"):
                    trace.status, trace.error = "error", str(d.get("result"))[:500]
                else:
                    trace.status, trace.error, trace.reply = "finished", None, str(d.get("result") or "")
        return trace

    def run(self, case_root: Path, run_dir: Path, arm: str) -> RunTrace:
        argv, env = self.command(case_root, run_dir, arm)
        try:
            return _spawn(argv, env, Path(json.loads((control_dir(run_dir) / "run.json").read_text())["cwd"]), self.parse)
        finally:
            (run_dir / "config" / ".credentials.json").unlink(missing_ok=True)   # the login does not stay on disk


class PiRunner:
    """Pi, headless: `pi -p` on the arm's cut session, with the guard extension."""

    def command(self, case_root: Path, run_dir: Path, arm: str, python: str = sys.executable) -> tuple[list[str], dict]:
        case = json.loads((case_root / "case.json").read_text())
        info = json.loads((control_dir(run_dir) / "run.json").read_text())
        m = case["model"]
        session = run_dir / "session.jsonl"
        shutil.copy(case_root / "arms" / arm / "session.jsonl", session)
        argv = ["pi", "-p", "--offline", "--session", str(session), "--no-context-files", "--no-skills", "--no-mcp",
                "--no-prompt-templates", "--no-extensions", "-e", str(GUARD),
                "--model", f"{m['provider']}/{m['id']}", *(["--thinking", m["effort"]] if m["effort"] else []),
                "--mode", "json", (case_root / "input.txt").read_text()]
        env = _env({"REPLAY_CASE": str(case_root), "REPLAY_RUN": str(run_dir), "REPLAY_ORIG": info["orig"],
                    "REPLAY_WORLD": info["world"], "REPLAY_PYPREFIX": helper_prefix(python), "REPLAY_CAP": str(info["cap"]),
                    "REPLAY_SYSTEM": str(case_root / "arms" / arm / "system.txt"),
                    "REPLAY_DENY": ":".join(info["deny_read"])})
        return argv, env

    def parse(self, stdout: str) -> RunTrace:
        trace, pending, ended = RunTrace("error", error="pi returned no message"), {}, False
        for line in stdout.splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict) or d.get("type") != "message_end":
                continue
            m = d.get("message") or {}
            if m.get("role") == "assistant":
                text = ""
                for c in _blocks(m.get("content")):
                    if c.get("type") == "toolCall":
                        call = raw.ToolCall(c.get("name", ""), c.get("arguments") or {})
                        trace.tool_calls.append(call)
                        pending[c.get("id")] = call
                    elif c.get("type") == "thinking":
                        trace.reasoning.append(c.get("thinking", ""))
                    elif c.get("type") == "text":
                        text += c.get("text", "")
                        trace.reasoning.append(c.get("text", ""))
                trace.reply = text
                ended = True
                if m.get("stopReason") == "error":
                    trace.status, trace.error = "error", str(m.get("errorMessage") or "the model call failed")[:500]
                else:
                    trace.status, trace.error = "finished", None
                trace.tokens += (m.get("usage") or {}).get("totalTokens") or 0
            elif m.get("role") == "toolResult" and m.get("toolCallId") in pending:
                pending[m["toolCallId"]].result = raw._result_text(m.get("content"))
        if not ended:
            trace.status = "error"
        return trace

    def run(self, case_root: Path, run_dir: Path, arm: str) -> RunTrace:
        argv, env = self.command(case_root, run_dir, arm)
        return _spawn(argv, env, Path(json.loads((control_dir(run_dir) / "run.json").read_text())["cwd"]), self.parse)


def _spawn(argv: list[str], env: dict, cwd: Path, parse) -> RunTrace:
    if not enabled():
        return RunTrace("error", error="replay is switched off ([replay].enabled)")
    try:
        r = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return RunTrace("timeout", error=f"the run took longer than {RUN_TIMEOUT_S}s")
    except OSError as e:
        return RunTrace("error", error=f"could not start {argv[0]}: {e}")
    trace = parse(r.stdout)
    if trace.status == "error" and trace.error and r.stderr:
        trace.error += f" ({r.stderr.strip()[-300:]})"
    return trace


RUNNERS = {"claude-code": ClaudeCodeRunner, "pi": PiRunner}
