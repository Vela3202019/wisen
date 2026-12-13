"""
The Claude Code side of the seal: a PreToolUse hook (`python3 -m wisen.replay.hook <case dir> <run dir>`, the
hook event on stdin). It runs in every tool call of the agent under test (the kitchen kit's `replay-guard.ts`
for Claude Code):

  Bash                   rewritten to run through wisen/replay/sandbox.py (no network, writes only to the run folder)
  Write, Edit            allowed only inside the run folder; the project's real path maps to the run's copy
  Read, Glob, Grep       the project's real path maps to the run's copy; the places that hold the owner's later
                         sessions, the real project and the run's login are refused
  any other tool         refused: "not available in replay"
  after CAP calls        refused, so a runaway loop ends

Claude Code runs a tool when its hook fails (any exit but 2), so this hook fails closed: whatever goes wrong
here prints a refusal and exits 2.
"""
import base64
import json
import os
import sys
from pathlib import Path

from wisen.replay.sandbox import control_dir

CAP = 60
ALLOWED = ("Bash", "Read", "Edit", "Write", "Glob", "Grep")
PATH_KEYS = ("file_path", "path", "notebook_path", "pattern")
WRITES = ("Write", "Edit")


def deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + os.sep)


def decide(event: dict, case: Path, run: Path, python: str = sys.executable) -> dict:
    ctl = control_dir(run)
    info = json.loads((ctl / "run.json").read_text())
    tool, args = event.get("tool_name", ""), dict(event.get("tool_input") or {})
    count_file = ctl / "tool_calls"
    count = (int(count_file.read_text()) if count_file.exists() else 0) + 1
    count_file.write_text(str(count))
    if count > info.get("cap", CAP):
        return deny("replay tool-call cap reached")
    if tool not in ALLOWED:
        return deny(f"{tool}: not available in replay")
    orig, world = info["orig"], info["world"]
    if tool == "Bash":
        command = args.get("command", "")
        b64 = base64.b64encode(command.encode()).decode()
        args["command"] = f"{python} -m wisen.replay.exec {case} {run} {b64}"
    run_real, login = os.path.realpath(run), os.path.realpath(run / "config")
    for key in PATH_KEYS:
        value = args.get(key)
        if not isinstance(value, str) or (key == "pattern" and not value.startswith("/")):
            continue
        if _under(value, orig):
            value = world + value[len(orig):]
            args[key] = value
        resolved = os.path.realpath(os.path.expanduser(value))
        if tool in WRITES and not _under(resolved, run_real):
            return deny("a replay may write only inside its run folder")
        if _under(resolved, login):
            return deny("not available in replay")
        if not _under(resolved, run_real) and any(_under(resolved, d) for d in map(os.path.realpath, info.get("deny_read", []))):
            return deny("not available in replay")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                   "updatedInput": args}}


def main(argv: list[str]) -> int:
    try:
        print(json.dumps(decide(json.load(sys.stdin), Path(argv[0]), Path(argv[1]))))
        return 0
    except Exception as e:  # noqa: BLE001  a hook that cannot decide must refuse, not fall open
        print(json.dumps(deny(f"the replay guard failed: {type(e).__name__}")))
        sys.stderr.write(f"replay guard failed: {type(e).__name__}: {e}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
