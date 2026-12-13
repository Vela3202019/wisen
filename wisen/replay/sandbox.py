"""
The sandbox of the agent under test. Every shell call of that agent runs here (the kitchen replay kit's
`sb.sb` and `replay-exec.py`, made generic): no network, writes only to the replay's scratch folder, the
outside commands of the original turn answered from the record, the clock fixed at the cut.

  run_command(case, command)   what a replayed shell call runs: a command that the original turn also ran
                               answers with the output it recorded; any other runs under `sandbox-exec`
  python3 -m wisen.replay.exec <case dir> <run dir> <base64 command>
                               the same, as a program: the hook of the harness under test calls it

`sandbox-exec` is macOS's own sandbox. Where it is missing the replay refuses (`SandboxUnavailable`): a
replay that cannot seal a shell call must not run one.
"""
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# Environment that points a Claude run at an API key, a gateway or a cloud account instead of the subscription.
BILLING_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "AWS_BEARER_TOKEN")
# Of those, the ones that make a run bill something other than the subscription.
BILLING_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_MANTLE", "AWS_BEARER_TOKEN_BEDROCK")


def billing_problem() -> str | None:
    """The name of an environment variable that would move a run off the subscription, or None."""
    return next((v for v in BILLING_VARS if os.environ.get(v)), None)
TIMEOUT_S = 120
# `(param "SCRATCH")` is bound by `-D SCRATCH=...`, so no path is ever pasted into the profile text.
PROFILE = """\
(version 1)
(allow default)
(deny network*)
(allow network* (local unix))
(deny file-write*)
(allow file-write* (subpath (param "SCRATCH")) (subpath "/dev"))
(deny file-write* (subpath (param "LOGIN")) (regex #"/\\.claude/settings[^/]*$" #"/\\.mcp\\.json$" #"/\\.git/hooks/"))
"""


class SandboxUnavailable(RuntimeError):
    pass


def helper_prefix(python: str = sys.executable) -> str:
    """The start of the shell command that runs one of wisen's own helpers (`-m wisen.replay.hook`, `-m
    wisen.replay.exec`). They run outside the sandbox, in a folder the agent under test can write, so `-P` keeps that
    folder off their import path (a `json.py` the agent wrote would run unsealed). wisen's own place goes on the path
    instead, for an install that is a source checkout."""
    root = Path(__file__).resolve().parents[2]
    return f"env PYTHONPATH={shlex.quote(str(root))} {shlex.quote(python)} -P -m"


def control_dir(run_dir: Path) -> Path:
    return run_dir.with_name(run_dir.name + ".ctl")


def available() -> bool:
    return os.access(SANDBOX_EXEC, os.X_OK)


@dataclass
class CaseDir:
    """What a shell call of one run needs (wisen/replay/case.py makes it)."""
    root: Path          # the built case: shims and recorded commands, shared by every run of it
    scratch: Path       # the run's folder: the one place the agent under test may write to

    @property
    def ctl(self) -> Path:
        """The run's control files (run.json, the tool-call count). Beside the run folder, not in it: the agent
        under test can write the run folder, and the seal must not be in the agent's hands."""
        return control_dir(self.scratch)

    @property
    def run_info(self) -> dict:
        f = self.ctl / "run.json"
        return json.loads(f.read_text()) if f.is_file() else {}

    @property
    def recorded(self) -> dict[str, str]:
        f = self.root / "recorded_commands.json"
        return json.loads(f.read_text()) if f.is_file() else {}

    @property
    def log(self) -> Path:
        return self.scratch / "actions.log"

    def note(self, kind: str, detail: dict) -> None:
        with self.log.open("a") as f:
            f.write(json.dumps({"t": time.time(), "kind": kind, "detail": detail}) + "\n")


def sandboxed_argv(scratch: Path, argv: list[str], deny_read: list[str] = (), allow_read: list[Path] = ()) -> list[str]:
    """`argv` under the sandbox. `deny_read` are folders the call may not read: the real project (the case holds
    its state at the cut) and the places that hold the owner's later sessions. The run folder and each of
    `allow_read` stay readable even when they sit inside a denied folder (the default scratch folder is under
    ~/.wisen); the run's login (`config/`) never is: only the harness process needs it, not a shell call."""
    if not available():
        raise SandboxUnavailable(f"{SANDBOX_EXEC} is missing: a replay shell call cannot be sealed on this machine")
    run = scratch.resolve()
    profile, params = PROFILE, [f"SCRATCH={run}", f"LOGIN={run / 'config'}"]
    for i, folder in enumerate(deny_read):
        profile += f'(deny file-read* (subpath (param "DENY{i}")))\n'
        params.append(f"DENY{i}={Path(folder).resolve()}")
    profile += '(allow file-read* (subpath (param "SCRATCH")))\n'
    for i, folder in enumerate(allow_read):
        profile += f'(allow file-read* (subpath (param "ALLOW{i}")))\n'
        params.append(f"ALLOW{i}={Path(folder).resolve()}")
    profile += '(deny file-read* (subpath (param "LOGIN")))\n'
    return [SANDBOX_EXEC, *[x for p in params for x in ("-D", p)], "-p", profile, *argv]


def env_for(case: CaseDir) -> dict[str, str]:
    """The environment of a sealed call: the case's shims first on PATH, temp files in the scratch folder, no
    API key, no ssh agent."""
    tmp = case.scratch / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if k not in ("SSH_AUTH_SOCK", "GH_TOKEN", "GITHUB_TOKEN") and not k.startswith(BILLING_PREFIXES)}
    env.update(PATH=f"{case.root / 'shim'}:{env.get('PATH', '/usr/bin:/bin')}", TMPDIR=str(tmp),
               GIT_SSH_COMMAND="false", GIT_TERMINAL_PROMPT="0", REPLAY_CASE=str(case.root),
               REPLAY_LOG=str(case.log))
    return env


def run_command(case: CaseDir, command: str, cwd: Path | None = None, timeout: int = TIMEOUT_S) -> tuple[int, str]:
    """One shell call of the agent under test: (exit code, combined output)."""
    recorded = case.recorded
    if command in recorded:
        case.note("bash recorded", {"cmd": command[:400]})
        return 0, recorded[command]
    case.note("bash run", {"cmd": command[:400]})
    info = case.run_info
    # The history names the project by its real path; the run has it at `world`. Map it in, and back in the output.
    orig, world = info.get("orig"), info.get("world")
    mapped = command.replace(orig, world) if orig and world else command
    try:
        p = subprocess.run(sandboxed_argv(case.scratch, ["/bin/bash", "-c", mapped], info.get("deny_read", []),
                                          [case.root]),
                           cwd=cwd or case.scratch, env=env_for(case), capture_output=True, text=True,
                           timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 124, f"Command timed out after {timeout} seconds"
    out = p.stdout + p.stderr
    return p.returncode, out.replace(world, orig) if orig and world else out


def main(argv: list[str]) -> int:
    import base64
    root, run, command = Path(argv[0]), Path(argv[1]), base64.b64decode(argv[2]).decode()
    case = CaseDir(root, run)
    code, out = run_command(case, command, Path(case.run_info["cwd"]))
    sys.stdout.write(out)
    return code
