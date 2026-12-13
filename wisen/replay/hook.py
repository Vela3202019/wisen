"""
The Claude Code side of the seal: a PreToolUse hook (`python3 -m wisen.replay.hook <case dir> <run dir>`, the
hook event on stdin). It runs in every tool call of the agent under test (the kitchen kit's `replay-guard.ts`
for Claude Code):

  Bash                   rewritten to run through wisen/replay/sandbox.py (no network, writes only to the run folder)
  Write, Edit            allowed only inside the run folder; the project's real path maps to the run's copy
  Read, Glob, Grep       the project's real path maps to the run's copy; the places that hold the owner's later
                         sessions are refused
  any other tool         refused: "not available in replay"
  after CAP calls        refused, so a runaway loop ends
"""
import base64
import json
import os
import sys
from pathlib import Path

CAP = 60
ALLOWED = ("Bash", "Read", "Edit", "Write", "Glob", "Grep")
PATH_KEYS = ("file_path", "path", "notebook_path")
WRITES = ("Write", "Edit")


def deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def decide(event: dict, case: Path, run: Path, python: str = sys.executable) -> dict:
    info = json.loads((run / "run.json").read_text())
    tool, args = event.get("tool_name", ""), dict(event.get("tool_input") or {})
    count_file = run / "tool_calls"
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
    for key in PATH_KEYS:
        if isinstance(args.get(key), str):
            args[key] = args[key].replace(orig, world, 1) if args[key].startswith(orig) else args[key]
            resolved = os.path.realpath(args[key])
            if tool in WRITES and not resolved.startswith(os.path.realpath(run) + os.sep):
                return deny("a replay may write only inside its run folder")
            if any(resolved == d or resolved.startswith(d + os.sep) for d in map(os.path.realpath, info.get("deny_read", []))):
                return deny("not available in replay")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                   "updatedInput": args}}


def main(argv: list[str]) -> int:
    print(json.dumps(decide(json.load(sys.stdin), Path(argv[0]), Path(argv[1]))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
