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
import re
import shlex
import sys
from pathlib import Path

from wisen.replay.sandbox import control_dir, helper_prefix

CAP = 60
ALLOWED = ("Bash", "Read", "Edit", "Write", "Glob", "Grep")
PATH_KEYS = ("file_path", "path", "notebook_path", "pattern")
WRITES = ("Write", "Edit")
SEARCHES = ("Grep", "Glob")   # they read a whole tree: a folder above a denied one would show it
# Files a harness reloads while it runs: a write here would run code outside the seal.
HARNESS_FILES = re.compile(r"/\.claude/settings[^/]*$|/\.mcp\.json$|/\.git/hooks/")
GLOB_CHARS = re.compile(r"[*?\[{]")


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
        args["command"] = f"{helper_prefix(python)} wisen.replay.exec {shlex.quote(str(case))} {shlex.quote(str(run))} {b64}"
    run_real, login = os.path.realpath(run), os.path.realpath(run / "config")
    for key in PATH_KEYS:
        value = args.get(key)
        if not isinstance(value, str) or (key == "pattern" and not value.startswith("/")):
            continue
        if _under(value, orig):
            value = world + value[len(orig):]
            args[key] = value
        # A glob is checked at the folder where its first wildcard begins: `/a/b/c*/d` is a search from `/a/b/`.
        literal = value
        if key == "pattern" and GLOB_CHARS.search(value):
            before = GLOB_CHARS.split(value, 1)[0]
            literal = before[:before.rfind("/") + 1] or "/"
        resolved = os.path.realpath(os.path.expanduser(literal))
        denied = [os.path.realpath(d) for d in info.get("deny_read", [])]
        if tool in WRITES and (not _under(resolved, run_real) or HARNESS_FILES.search(resolved)):
            return deny("a replay may write only inside its run folder, and not the harness's own files")
        if _under(resolved, login):
            return deny("not available in replay")
        if tool in SEARCHES and any(_under(d, resolved) for d in denied):
            return deny("not available in replay")
        if not _under(resolved, run_real) and any(_under(resolved, d) for d in denied):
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
