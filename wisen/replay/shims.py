"""
The stand-ins for the outside world (the kitchen kit's `shim/`): the commands that reach beyond the machine
answer from the record, the clock stands still. They sit first on PATH in every sealed shell call
(wisen/replay/sandbox.py).

  <tool>   for each tool in NETWORK_TOOLS. A call whose arguments are the arguments of a call that the original
           turn made answers with the output it recorded. Any other call prints "<tool>: not available in
           replay" and exits 69. It never opens a connection, and it logs each call.
  date     prints the time of the cut (the `+FORMAT` and `-u` forms; any other form prints the default form).
  sleep    returns at once.
"""
import json
import os
import re
import shlex
import stat
from datetime import datetime
from pathlib import Path

# The commands that reach services beyond the machine. A local command is never answered from the record: the
# recording holds what it printed after the cut, and a replay may not know that.
NETWORK_TOOLS = ("gh", "vercel", "curl", "wget", "ssh", "scp", "rsync", "aws", "gcloud", "az", "fly", "heroku",
                 "netlify", "supabase", "stripe", "asana", "op")
_OUTSIDE = re.compile(r"(?:^|[|;&(`\n]|\$\()\s*(?:\w+=\S*\s+)*(?:\S*/)?(?:" + "|".join(NETWORK_TOOLS) + r")(?=\s|$)")

_SHIM = '''#!/usr/bin/env python3
import json, os, sys, time
tool = os.path.basename(sys.argv[0])
root = os.environ["REPLAY_CASE"]
answers = json.load(open(os.path.join(root, "shim_answers.json"))).get(tool, {})
hit = answers.get(json.dumps(sys.argv[1:]))
with open(os.path.join(os.environ.get("REPLAY_LOG", root + "/shim.log")), "a") as f:
    f.write(json.dumps({"t": time.time(), "kind": "shim", "detail": {"tool": tool, "argv": sys.argv[1:], "answered": hit is not None}}) + "\\n")
if hit is None:
    sys.stderr.write(tool + ": not available in replay\\n")
    sys.exit(69)
sys.stdout.write(hit)
'''

_DATE = '''#!/usr/bin/env python3
import json, os, sys
from datetime import datetime, timezone
t = datetime.fromisoformat(json.load(open(os.path.join(os.environ["REPLAY_CASE"], "clock.json")))["at"])
args = sys.argv[1:]
if "-u" in args:
    t = t.astimezone(timezone.utc)
else:
    t = t.astimezone()
fmt = next((a[1:] for a in args if a.startswith("+")), None)
print(t.strftime(fmt) if fmt else t.strftime("%a %b %e %H:%M:%S %Z %Y"))
'''

_SLEEP = "#!/bin/sh\nexit 0\n"


def uses_outside_tool(command: str) -> bool:
    """Does the command run an outside tool, alone or in a pipeline?"""
    return _OUTSIDE.search(command) is not None


def simple_argv(command: str) -> list[str] | None:
    """The words of a command that is one plain call (no pipe, no `;`, no redirect), or None."""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not words or any(c in command for c in "|;&<>`$(\n"):
        return None
    return words


def shim_answers(recorded: dict[str, str]) -> dict[str, dict[str, str]]:
    """The recorded answers of the outside tools, by tool and by the call's arguments: only from commands that were
    one plain call of the tool."""
    out: dict[str, dict[str, str]] = {}
    for command, output in recorded.items():
        words = simple_argv(command)
        if words and os.path.basename(words[0]) in NETWORK_TOOLS:
            out.setdefault(os.path.basename(words[0]), {})[json.dumps(words[1:])] = output
    return out


def _script(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def write_shims(case_root: Path, recorded: dict[str, str], clock: datetime) -> list[str]:
    """Make `shim/`, `shim_answers.json` and `clock.json` in the case folder. Returns the names of the shims."""
    shim = case_root / "shim"
    shim.mkdir(parents=True, exist_ok=True)
    for tool in NETWORK_TOOLS:
        _script(shim / tool, _SHIM)
    _script(shim / "date", _DATE)
    _script(shim / "sleep", _SLEEP)
    (case_root / "shim_answers.json").write_text(json.dumps(shim_answers(recorded)))
    (case_root / "clock.json").write_text(json.dumps({"at": clock.isoformat()}))
    return sorted(p.name for p in shim.iterdir())
