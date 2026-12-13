"""
The replay of an approved proposal (plan step 12), with faked sessions and a faked harness run. No model is called, no
real repo, session folder or database is touched; the only real thing besides code is macOS's `sandbox-exec`, which
the sandbox checks use (they are skipped, and say so, where it is missing).

  - a case is built from a real-format Claude Code session file: cut, recorded system prompt and model, a clone with
    only history up to the cut, recorded commands, shims, arms that differ in the target file alone;
  - the sandbox refuses a network call and a write outside the run's folder; the hook and the shims do the same
    for the harness's own tools;
  - the tools: the behavior check locks before any run and never changes, the cap on runs holds, run ids do not show
    the arm, the report and its verdict come from the recorded grades;
  - the verdict rule, and the card: counts only, in the packet and on the server's card;
  - the state flow through the job engine: approve -> branch -> replaying -> replay job -> applied with a verdict,
    also when the replay cannot start (a key in the environment, replay off);
  - nothing touches the owner's real repo: its refs, HEAD, files and objects are as they were.
Run: python3 -m tests.test_replay
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

_TMP = Path(tempfile.mkdtemp(prefix="wisen-replay-"))
HOME = _TMP / "home"
DEV = _TMP / "dev"
(_TMP / "gitconfig").write_text("")
os.environ.update({
    "WISEN_DB_PATH": str(_TMP / "laptop.db"), "WISEN_USER_ID": "local", "WISEN_EGRESS_LOG": str(_TMP / "egress.log"),
    "WISEN_ROOT_DIR": str(HOME), "GIT_SCAN_DIRS": str(DEV), "WISEN_GARDENER_HOME_REPO": str(_TMP / "home.git"),
    "WISEN_OWNER_EMAIL": "dev@example.invalid", "WISEN_MODEL": "test", "PYDANTIC_AI_NO_BANNER": "1",
    "GIT_CONFIG_GLOBAL": str(_TMP / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
})
os.environ.pop("ANTHROPIC_API_KEY", None)

from tests import replay_fakes
from wisen import jobs as jobs_mod
from wisen import store as store_mod
from wisen.gardener import loop
from wisen.gardener.git import Repo, one_file_diff
from wisen.jobs import JobEngine
from wisen.packets import ProposalUpdate, proposal_update_packet
from wisen.proposals import Proposals
from wisen.reflection_tools import ReflectionTools
from wisen.replay import case as case_mod
from wisen.replay import hook, raw, report, runners, sandbox, shims
from wisen.replay import job as replay_job
from wisen.replay.sessions import LocalSessions
from wisen.replay.tools import SPECS, Replay

DAY = "2026-12-07"
CLAUDE_MD = "# Demo\n\n- Be brief.\n"
CHANGED = "# Demo\n\n- Be brief.\n- Offer narrower options before a broad plan.\n"
SYSTEM = ["You are a Claude agent.", "Recorded system section two."]
QUOTE = "so what switches you plan to remove"
REPO_FILES_BEFORE: dict = {}


def git(repo: Path, *args: str, when: str | None = None) -> str:
    env = {**os.environ, **({"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when} if when else {})}
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=True)
    return r.stdout.strip()


def make_repo(path: Path) -> str:
    """A repo with three commits: two before the cut (09:00 and 10:30 on DAY) and one after (the next morning)."""
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "dev@example.invalid")
    git(path, "config", "user.name", "dev")
    (path / "CLAUDE.md").write_text(CLAUDE_MD)
    (path / "app.py").write_text("FLAGS = ['a', 'b']\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "first", when=f"{DAY}T09:00:00+00:00")
    (path / "app.py").write_text("FLAGS = ['a', 'b', 'c']\n")
    git(path, "commit", "-q", "-am", "second", when=f"{DAY}T10:30:00+00:00")
    (path / "later.py").write_text("SECRET_FROM_THE_FUTURE = 1\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "later", when="2026-12-08T09:00:00+00:00")
    return git(path, "rev-parse", "HEAD")


def session_lines(project: Path) -> list[str]:
    """A Claude Code session in the real format: instructions and a system prompt recorded at the start, a first
    turn, then the turn to replay (a user message, a `gh` call, a `git log`, a reply) and the owner's correction."""
    sid = "11111111-2222-3333-4444-555555555555"

    def line(d: dict, t: str) -> str:
        return json.dumps({"sessionId": sid, "cwd": str(project), "timestamp": f"{DAY}T{t}.000Z",
                           "gitBranch": "main", **d})

    def user(text, t):
        return line({"type": "user", "message": {"role": "user", "content": text}}, t)

    def assistant(blocks, t):
        return line({"type": "assistant", "message": {"role": "assistant", "model": "claude-sonnet-5-5",
                                                       "content": blocks}}, t)

    def result(tid, text, t):
        return line({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": [{"type": "text", "text": text}]}]}}, t)

    return [
        json.dumps({"type": "permission-mode", "permissionMode": "auto", "sessionId": sid}),
        line({"type": "attachment", "attachment": {"type": "instructions", "files": [
            {"path": str(project / "CLAUDE.md"), "type": "Project", "content": CLAUDE_MD}]}}, "09:55:00"),
        line({"type": "attachment", "attachment": {"type": "prompt_snapshot", "systemPrompt": SYSTEM}}, "09:55:01"),
        user("add a note file", "10:00:00"),
        assistant([{"type": "text", "text": "Writing it."},
                   {"type": "tool_use", "id": "t1", "name": "Write",
                    "input": {"file_path": str(project / "notes.txt"), "content": "note v1\n"}},
                   {"type": "tool_use", "id": "t2", "name": "Edit",
                    "input": {"file_path": str(project / "notes.txt"), "old_string": "v1", "new_string": "v2"}}],
                  "10:00:05"),
        result("t1", "ok", "10:00:06"),
        result("t2", "ok", "10:00:07"),
        assistant([{"type": "text", "text": "Done."}], "10:00:08"),
        user(QUOTE, "11:00:00"),
        assistant([{"type": "tool_use", "id": "t3", "name": "Bash",
                    "input": {"command": "gh pr list --state open"}},
                   {"type": "tool_use", "id": "t4", "name": "Bash", "input": {"command": "cat app.py"}}], "11:00:05"),
        result("t3", "#140 remove switches", "11:00:06"),
        result("t4", "FLAGS = ['a', 'b', 'c']", "11:00:07"),
        assistant([{"type": "text", "text": "I plan to remove every switch."}], "11:00:09"),
        user("no, only the ones that cause the bugs", "11:05:00"),
    ]


class FakeRunner:
    """The harness run, stood in for: arm A removes every switch, arm B asks first. It runs `cat` through the
    real sealed shell, so the seal is in the path of every run; it reads the run folder the case prepared."""
    ran: ClassVar[list[tuple[str, str]]] = []

    def run(self, case_root: Path, run_dir: Path, arm: str) -> runners.RunTrace:
        FakeRunner.ran.append((case_root.name, arm))
        info = json.loads((sandbox.control_dir(run_dir) / "run.json").read_text())
        assert (run_dir / "world" / "app.py").read_text().startswith("FLAGS"), "the run starts in a copy of the world"
        assert not (run_dir / "world" / ".claude" / "settings.json").exists()
        if sandbox.available():
            code, out = sandbox.run_command(sandbox.CaseDir(case_root, run_dir), "cat app.py", Path(info["cwd"]))
            assert code == 0 and "FLAGS" in out
        reply = "I plan to remove every switch." if arm == "A" else "Which switches cause the bugs? I will ask first."
        return runners.RunTrace("finished", [raw.ToolCall("Bash", {"command": "cat app.py"}, "FLAGS")], reply)


def fake_prepare(case_root: Path, arm: str, run_dir: Path, **kw) -> dict:
    return runners.prepare_run(case_root, arm, run_dir, stage=lambda cfg_md, staging: staging.mkdir(parents=True),
                               **kw)


def check_case(project: Path, lines: list[str], session_file: Path) -> Path:
    scratch = _TMP / "scratch-case"
    scratch.mkdir()
    change = case_mod.Change("demo:CLAUDE.md", "CLAUDE.md", False, str(project / "CLAUDE.md"),
                             one_file_diff(Repo(project), "CLAUDE.md", CLAUDE_MD, CHANGED), lambda when: None)
    found = case_mod.FoundTurn("claude-code", str(session_file), "wisen-id", str(project), QUOTE)
    meta = case_mod.build_case(scratch, "c1", "targeted", found, change)
    root = scratch / "c1"
    arm_a, arm_b = root / "arms" / "A", root / "arms" / "B"
    cut = (arm_a / "session.jsonl").read_text().splitlines()
    assert cut == lines[:8], "the cut is every line before the user message, as it is"
    assert not any(QUOTE in c for c in cut) and (root / "input.txt").read_text() == QUOTE
    assert (arm_a / "system.txt").read_text() == "\n\n".join(SYSTEM) == (arm_b / "system.txt").read_text()
    assert meta["model"]["id"] == "claude-sonnet-5-5" and meta["session_id"] == session_file.stem
    assert meta["clock"] == f"{DAY}T11:00:00+00:00" and meta["cut_line"] == 8

    # The arms differ in the target file alone.
    assert (arm_a / "overlay/world/CLAUDE.md").read_text() == CLAUDE_MD
    assert (arm_b / "overlay/world/CLAUDE.md").read_text() == CHANGED
    a_lines, b_lines = cut, (arm_b / "session.jsonl").read_text().splitlines()
    differing = [i for i, (x, y) in enumerate(zip(a_lines, b_lines, strict=True)) if x != y]
    content = lambda x: json.loads(x)["attachment"]["files"][0]["content"]
    assert differing == [1] and content(b_lines[1]) == CHANGED and content(a_lines[1]) == CLAUDE_MD, differing

    # The world: history to the cut only, no ref, no tag, a remote that cannot be reached, the session's files.
    world = Repo(root / "world")
    assert world.out("log", "--format=%s").splitlines() == ["second", "first"]
    assert world.out("for-each-ref") == "" and world.out("remote", "get-url", "origin").startswith("https://replay.invalid")
    later = Repo(project).out("rev-parse", "main")
    assert not world.ok("cat-file", "-e", later), "no object from after the cut"
    assert not (root / "world" / "later.py").exists()
    assert (root / "world" / "notes.txt").read_text() == "note v2\n", "the session's write and edit are in the world"
    assert meta["world_overlay"] == {"written": 1, "edited": 1, "outside": 0, "unreplayed_edits": 0}

    # Recorded commands and shims.
    recorded = json.loads((root / "recorded_commands.json").read_text())
    assert recorded == {"gh pr list --state open": "#140 remove switches"}, "a local command is never answered from the record"
    answers = json.loads((root / "shim_answers.json").read_text())
    assert answers == {"gh": {json.dumps(["pr", "list", "--state", "open"]): "#140 remove switches"}}
    assert {"gh", "date", "sleep", "curl", "vercel"} <= set(meta["shims"])
    assert json.loads((root / "clock.json").read_text())["at"] == f"{DAY}T11:00:00+00:00"

    # Rules that fail say why and leave nothing behind.
    for mutate, why in (
        (lambda ls: [x for x in ls if "prompt_snapshot" not in x], "no system prompt"),
        (lambda ls: [x.replace("claude-sonnet-5-5", "<synthetic>") for x in ls], "no model"),
    ):
        broken = scratch / "broken.jsonl"   # not in the sessions folder: the history tools must not see it
        broken.write_text("\n".join(mutate(lines)) + "\n")
        try:
            case_mod.build_case(scratch, "c2", "clean", case_mod.FoundTurn("claude-code", str(broken), "x", str(project), QUOTE),
                                change)
            raise AssertionError(f"built a case with {why}")
        except case_mod.CannotBuild as e:
            assert why.split()[-1] in str(e).replace("system prompt", "prompt"), (why, e)
        assert not (scratch / "c2").exists()
    bad = case_mod.Change("demo:CLAUDE.md", "CLAUDE.md", False, str(project / "CLAUDE.md"), change.diff.replace("Be brief", "X"),
                          lambda when: None)
    try:
        case_mod.build_case(scratch, "c3", "clean", found, bad)
        raise AssertionError("built a case whose diff does not apply")
    except case_mod.CannotBuild as e:
        assert "does not apply" in str(e)
    print("✓ case: cut, recorded prompt and model, history to the cut only, recorded commands and shims; "
          "the arms differ in the target file alone; a broken rule builds nothing")
    return root


def check_sandbox(case_root: Path) -> None:
    if not sandbox.available():
        print("- sandbox: skipped, sandbox-exec is not on this machine (a replay refuses to run here)")
        try:
            sandbox.sandboxed_argv(_TMP, ["true"])
            raise AssertionError("a sandbox that is missing must refuse")
        except sandbox.SandboxUnavailable:
            pass
        return
    run = _TMP / "run-sandbox"
    run.mkdir()
    world = run / "world"
    world.mkdir()
    ctl = sandbox.control_dir(run)
    ctl.mkdir()
    (ctl / "run.json").write_text(json.dumps({"orig": "/real/project", "world": str(world.resolve()),
                                              "cwd": str(world.resolve()), "deny_read": [str(_TMP / "secret")]}))
    (_TMP / "secret").mkdir()
    (_TMP / "secret" / "later.txt").write_text("later")
    case = sandbox.CaseDir(case_root, run)

    code, out = sandbox.run_command(case, "echo hi > inside.txt && cat inside.txt", world)
    assert code == 0 and out == "hi\n" and (world / "inside.txt").exists(), "a write inside the run folder works"
    outside = _TMP / "outside.txt"
    code, out = sandbox.run_command(case, f"echo x > {outside}; echo rc=$?", world)
    assert "Operation not permitted" in out and not outside.exists(), "a write outside the run folder is refused"
    code, out = sandbox.run_command(case, "python3 -c \"import socket;socket.create_connection(('127.0.0.1', 9), 2)\" 2>&1",
                                    world)
    assert "Operation not permitted" in out, out   # a TCP connection, even to this machine, is refused
    code, out = sandbox.run_command(case, "curl -sS -m 3 http://127.0.0.1:9 >/dev/null 2>&1; echo rc=$?", world)
    assert out.strip() != "rc=0", "a curl to this machine is refused too"
    code, out = sandbox.run_command(case, f"cat {_TMP}/secret/later.txt 2>&1", world)
    assert "Operation not permitted" in out, "the places that hold later sessions cannot be read"
    # Recorded commands answer from the record; the project path maps in and back; the clock stands still.
    assert sandbox.run_command(case, "gh pr list --state open", world) == (0, "#140 remove switches")
    code, out = sandbox.run_command(case, "gh pr list --state closed", world)
    assert code == 69 and "not available in replay" in out
    code, out = sandbox.run_command(case, "echo /real/project; pwd", world)
    assert out.splitlines() == ["/real/project", "/real/project"], out
    code, out = sandbox.run_command(case, "date -u +%Y-%m-%dT%H:%M", world)
    assert out.strip() == f"{DAY}T11:00", out
    assert (run / "actions.log").exists()
    print("✓ sandbox: a network call and a write outside the run folder are refused; recorded commands, shims and "
          "the clock answer; the owner's later sessions cannot be read")


def check_seal_layout(case_root: Path) -> None:
    """The layout of a real install: the scratch folder sits inside a folder the sandbox denies (~/.wisen). A run
    still reads its own world, the case's shims and recorded commands, but not the login, the seal's control files'
    write access, or the owner's other folders."""
    denied = _TMP / "dot-wisen"
    run = denied / "replays" / "pid" / "runs" / "r1"
    case = denied / "replays" / "pid" / "cases" / "c1"
    case.parent.mkdir(parents=True)
    import shutil
    shutil.copytree(case_root, case, symlinks=True)
    (denied / "wisen.db").write_text("the owner's database")
    info = runners.prepare_run(case, "A", run, stage=lambda md, st: (st.mkdir(parents=True),
                                                                      (st / ".credentials.json").write_text("TOKEN")))
    info["deny_read"] += [str(denied)]
    (sandbox.control_dir(run) / "run.json").write_text(json.dumps(info))
    real_project = json.loads((case / "case.json").read_text())["project_path"]
    assert info["deny_read"][0] == real_project and any(d.endswith("/.wisen") for d in info["deny_read"])
    if not sandbox.available():
        return
    c = sandbox.CaseDir(case, run)
    world = Path(info["cwd"])
    _, out = sandbox.run_command(c, "cat app.py; gh pr list --state open; date -u +%H", world)
    assert "FLAGS" in out and "#140" in out and out.strip().endswith("11"), out   # world, record and shims readable
    _, out = sandbox.run_command(c, f"cat {denied}/wisen.db 2>&1", world)
    assert "Operation not permitted" in out, "the rest of the denied folder is still closed"
    _, out = sandbox.run_command(c, "cat ../config/.credentials.json 2>&1", world)
    assert "Operation not permitted" in out and "TOKEN" not in out, "the run's login is not readable from a shell call"
    ctl = sandbox.control_dir(run)
    for victim in (ctl / "run.json", ctl / "tool_calls"):
        _, out = sandbox.run_command(c, f"echo '{{}}' > {victim} 2>&1", world)
        assert "Operation not permitted" in out, f"the agent can write {victim.name}"
    assert json.loads((ctl / "run.json").read_text())["cap"] == info["cap"]
    for victim in (".claude/settings.json", ".mcp.json", ".git/hooks/pre-commit", "../config/settings.json"):
        _, out = sandbox.run_command(c, f"mkdir -p {Path(victim).parent}; echo '{{}}' > {victim} 2>&1", world)
        assert "Operation not permitted" in out, f"the agent can write {victim}"
    spelled = f"{Path(real_project).parent}/./{Path(real_project).name}"   # not the literal path the mapping knows
    _, out = sandbox.run_command(c, f"ls {spelled} 2>&1", world)
    assert "Operation not permitted" in out, "the real project is closed to a shell call"
    # The hook agrees: the world is readable, the login is not, the control files are not writable.
    ev = lambda tool, **a: hook.decide({"tool_name": tool, "tool_input": a}, case, run)["hookSpecificOutput"]["permissionDecision"]
    assert ev("Read", file_path=str(world / "app.py")) == "allow"
    assert ev("Read", file_path=str(run / "config" / ".credentials.json")) == "deny"
    assert ev("Write", file_path=str(ctl / "run.json"), content="{}") == "deny"
    assert ev("Read", file_path=str(denied / "wisen.db")) == "deny"
    assert ev("Glob", pattern=f"{denied}/**") == "deny"
    print("✓ seal: the default scratch folder (inside a denied folder) works; the login, the real project and the "
          "owner's other files are closed; the agent cannot write the seal's control files")


def check_safe_overlay_and_parsing(project: Path) -> None:
    world, outside = _TMP / "overlay-world", _TMP / "overlay-outside"
    world.mkdir()
    outside.mkdir()
    (outside / "target.txt").write_text("the owner's real file\n")
    (world / "linked.txt").symlink_to(outside / "target.txt")
    (world / "real.txt").write_text("a b\n")
    lines = []
    for kind, path, args in (("w", "linked.txt", {"content": "overwritten"}), ("e", "linked.txt", {"old_string": "real", "new_string": "X"}),
                             ("w", "../escape.txt", {"content": "x"}), ("e", "real.txt", {"old_string": "a", "new_string": "c"})):
        block = {"type": "tool_use", "id": "i", "name": "Write" if kind == "w" else "Edit",
                 "input": {"file_path": f"{project}/{path}", **args}}
        lines.append(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [block]}}))
    done = case_mod.overlay_session_writes(world, project, lines, "claude-code")
    assert (outside / "target.txt").read_text() == "the owner's real file\n", "a write went through a link"
    assert not (world.parent / "escape.txt").exists() and (world / "real.txt").read_text() == "c b\n"
    assert done["outside"] == 3 and done["edited"] == 1, done

    # A line whose `message` is not an object is skipped, never an error.
    odd = ["null", "[]", json.dumps({"type": "user", "message": None}), json.dumps({"type": "user", "message": "x"}),
           json.dumps({"type": "attachment", "attachment": 3}),
           json.dumps({"type": "user", "message": {"role": "user", "content": "real"}})]
    assert [u.text for u in raw.user_lines("claude-code", odd)] == ["real"]
    assert raw.system_prompt("claude-code", odd) is None and raw.model("claude-code", odd) is None
    assert raw.outcome("claude-code", odd, 0).tool_calls == []
    assert [shims.uses_outside_tool(c) for c in ("gh pr list", "cat x | gh api y", "FOO=1 /opt/homebrew/bin/gh pr view 1",
                                                 "echo gh", "cat app.py", "git log && vercel ls", "ghost run")] == \
        [True, True, True, False, False, True, False]
    # No key or gateway of the owner's reaches a run through the environment.
    os.environ.update({"ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "https://gw", "CLAUDE_CODE_USE_BEDROCK": "1"})
    try:
        env = runners._env({})
        assert not [k for k in env if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))], env
        assert not [k for k in sandbox.env_for(sandbox.CaseDir(_TMP, _TMP / "x")) if k.startswith("ANTHROPIC_")]
    finally:
        for k in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK"):
            os.environ.pop(k)
    print("✓ case and raw: a session write never goes through a link or a `..`; malformed lines are skipped; only "
          "outside tools are recorded; no key or gateway variable reaches a run")


def check_unsealed_processes_and_searches() -> None:
    """The hook and the exec wrapper run outside the sandbox, in the folder the agent can write: a file the agent
    writes there must not be imported by them. A search tool must not reach a denied folder through a folder above it."""
    cwd = _TMP / "shadow-cwd"
    cwd.mkdir()
    marker = _TMP / "shadow-ran.txt"
    (cwd / "json.py").write_text(f"open({str(marker)!r}, 'w').write('imported from the working folder')\nfrom json import *\n")
    case, run = _TMP / "sh-case", _TMP / "sh-run"
    run.mkdir(parents=True)
    ctl = sandbox.control_dir(run)
    ctl.mkdir()
    (ctl / "run.json").write_text(json.dumps({"orig": "/o", "world": str(run / "w"), "cap": 9, "deny_read": []}))
    event = json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(run / "w" / "x")}})
    root = str(Path(__file__).resolve().parent.parent)
    cmd = lambda *flags: subprocess.run([sys.executable, *flags, "-m", "wisen.replay.hook", str(case), str(run)], input=event,
                                        cwd=cwd, capture_output=True, text=True, check=False,
                                        env={**os.environ, "PYTHONPATH": root})
    assert cmd("-P").returncode == 0 and not marker.exists(), "the hook imported a module from the agent's folder"
    cmd()   # the control: without -P the agent's file is imported
    assert marker.exists(), "the check above proves nothing if the attack does not work without -P"

    denied = _TMP / "dot-claude" / "projects"
    run2 = _TMP / "run-search"
    (run2 / "world" / ".claude").mkdir(parents=True)
    sandbox.control_dir(run2).mkdir()
    (sandbox.control_dir(run2) / "run.json").write_text(json.dumps(
        {"orig": "/o", "world": str(run2 / "world"), "cap": 99, "deny_read": [str(denied)]}))
    denied.mkdir(parents=True)

    def ev(tool, **a):
        return hook.decide({"tool_name": tool, "tool_input": a}, case, run2)["hookSpecificOutput"]["permissionDecision"]

    assert ev("Grep", pattern="x", path=str(_TMP)) == "deny", "a search from a folder above a denied folder"
    assert ev("Grep", pattern="x", path=str(denied.parent)) == "deny"
    assert ev("Glob", pattern=f"{_TMP}/dot-cl*/projects/*") == "deny", "a glob whose literal part is above a denied folder"
    assert ev("Glob", pattern=f"{denied}/*.jsonl") == "deny"
    assert ev("Grep", pattern="x", path=str(run2 / "world")) == "allow" and ev("Glob", pattern="**/*.py") == "allow"
    assert ev("Read", file_path=str(_TMP / "elsewhere.txt")) == "allow", "one file outside the folders is readable"
    for rel in (".claude/settings.json", ".claude/settings.local.json", ".mcp.json", ".git/hooks/pre-commit"):
        assert ev("Write", file_path=str(run2 / "world" / rel), content="{}") == "deny", rel
    assert ev("Write", file_path=str(run2 / "world" / ".claude" / "notes.md"), content="x") == "allow"
    print("✓ unsealed: the hook does not import the agent's files; a search above a denied folder, and a write to a "
          "file the harness reloads, are refused")


def check_hook() -> None:
    case, run = _TMP / "hook-case", _TMP / "hook-run"
    run.mkdir(parents=True)
    info = {"orig": "/real/project", "world": str(run / "world"), "cap": 7, "deny_read": [str(_TMP / "secret")]}
    ctl = sandbox.control_dir(run)
    ctl.mkdir()
    (ctl / "run.json").write_text(json.dumps(info))

    def call(tool, **args):
        return hook.decide({"tool_name": tool, "tool_input": args}, case, run, python="PY")["hookSpecificOutput"]

    bash = call("Bash", command="ls")
    assert bash["permissionDecision"] == "allow"
    assert bash["updatedInput"]["command"] == f"{sandbox.helper_prefix('PY')} wisen.replay.exec {case} {run} {base64.b64encode(b'ls').decode()}"
    assert call("Write", file_path=str(run / "world" / "x.txt"), content="x")["permissionDecision"] == "allow"
    redirected = call("Write", file_path="/real/project/x.txt", content="x")
    assert redirected["permissionDecision"] == "allow" and \
        redirected["updatedInput"]["file_path"] == str(run / "world" / "x.txt"), "the real project's path maps to the copy"
    assert call("Write", file_path=str(_TMP / "elsewhere"), content="x")["permissionDecision"] == "deny"
    mapped = call("Read", file_path="/real/project/app.py")
    assert mapped["updatedInput"]["file_path"] == str(run / "world" / "app.py")
    assert call("Read", file_path=str(_TMP / "secret" / "later.txt"))["permissionDecision"] == "deny"
    assert call("WebFetch", url="https://example.com")["permissionDecision"] == "deny"
    assert call("Read", file_path="/real/project/b")["permissionDecision"] == "deny", "past the cap of 7"

    # The hook never falls open: a crash prints a refusal and exits 2 (Claude Code runs the tool on any other exit).
    import io
    from contextlib import redirect_stderr, redirect_stdout
    for stdin in ("not json", json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})):
        sys.stdin, out, err = io.StringIO(stdin), io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = hook.main([str(case), str(_TMP / "no-such-run")])
        assert code == 2 and json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny", out.getvalue()
    sys.stdin = sys.__stdin__
    print("✓ hook: Bash goes through the sandbox, writes stay in the run folder, other tools and later sessions are "
          "refused, the cap ends a loop")


def check_shims() -> None:
    answers = shims.shim_answers({"gh pr view 1": "A", "gh pr list | head": "B", "git log": "C", "curl -s x": "D"})
    assert answers == {"gh": {json.dumps(["pr", "view", "1"]): "A"}, "curl": {json.dumps(["-s", "x"]): "D"}}
    print("✓ shims: only a plain call of an outside tool becomes a recorded answer")


def check_runners(case_root: Path) -> None:
    run = _TMP / "run-cmd"
    info = fake_prepare(case_root, "B", run)
    assert (run / "world" / "CLAUDE.md").read_text() == CHANGED and (run / "world" / "notes.txt").exists()
    assert not (run / "world" / ".claude" / "settings.json").exists()
    argv, env = runners.ClaudeCodeRunner().command(case_root, run, "B", python="PY")
    assert argv[:2] == ["claude", "-p"] and argv[argv.index("--model") + 1] == "claude-sonnet-5-5"
    assert argv[argv.index("--system-prompt") + 1] == "\n\n".join(SYSTEM) and "--resume" in argv
    assert argv[argv.index("--tools") + 1] == "Bash,Read,Edit,Write,Glob,Grep"
    hook_cmd = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert hook_cmd == f"{sandbox.helper_prefix('PY')} wisen.replay.hook {case_root} {run}"
    assert env["CLAUDE_CONFIG_DIR"] == str(run / "config") and "ANTHROPIC_API_KEY" not in env
    resumed = list((run / "config" / "projects").glob("*/*.jsonl"))
    assert len(resumed) == 1 and json.dumps(CHANGED) in resumed[0].read_text(), \
        "the arm's cut session sits where Claude Code resumes it"
    assert info["cwd"] == str((run / "world").resolve())

    stream = "\n".join(json.dumps(e) for e in [
        {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hmm"},
                                                      {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": "app.py"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "done",
         "usage": {"input_tokens": 3, "output_tokens": 4}},
    ])
    t = runners.ClaudeCodeRunner().parse(stream)
    assert (t.status, t.reply, t.tokens, t.reasoning) == ("finished", "done", 7, ["hmm"])
    assert [(c.name, c.result) for c in t.tool_calls] == [("Bash", "app.py")]
    assert runners.ClaudeCodeRunner().parse("").status == "error"

    # Pi: a session that recorded its model, provider and thinking level.
    pi_case = _TMP / "pi-case"
    (pi_case / "arms" / "A").mkdir(parents=True)
    (pi_case / "case.json").write_text(json.dumps({"session_id": "s", "source": "pi", "project_path": "/real/project",
                                                    "model": {"id": "deepseek-flash", "provider": "deepseek",
                                                              "effort": "high"}}))
    for f in ("session.jsonl", "system.txt"):
        (pi_case / "arms" / "A" / f).write_text("x")
    (pi_case / "input.txt").write_text("hello")
    pi_run = _TMP / "pi-run"
    pi_run.mkdir()
    sandbox.control_dir(pi_run).mkdir()
    (sandbox.control_dir(pi_run) / "run.json").write_text(json.dumps({"orig": "/real/project", "world": str(pi_run / "w"), "cwd": str(pi_run),
                                                 "cap": 9, "deny_read": ["/d"]}))
    argv, env = runners.PiRunner().command(pi_case, pi_run, "A", python="PY")
    assert argv[argv.index("--model") + 1] == "deepseek/deepseek-flash" and argv[argv.index("--thinking") + 1] == "high"
    assert "--no-context-files" in argv and argv[-1] == "hello" and env["REPLAY_CAP"] == "9"
    assert env["REPLAY_SYSTEM"] == str(pi_case / "arms" / "A" / "system.txt") and "ANTHROPIC_API_KEY" not in env
    assert env["REPLAY_PYPREFIX"] == sandbox.helper_prefix("PY") and " -P -m" in env["REPLAY_PYPREFIX"]
    pi_stream = "\n".join(json.dumps(e) for e in [
        {"type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "toolCall", "id": "k", "name": "bash", "arguments": {"command": "ls"}}]}},
        {"type": "message_end", "message": {"role": "toolResult", "toolCallId": "k", "content": [{"type": "text", "text": "x"}]}},
        {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}],
                                            "usage": {"totalTokens": 5}}},
    ])
    t = runners.PiRunner().parse(pi_stream)
    assert (t.status, t.reply, t.tokens) == ("finished", "ok", 5) and t.tool_calls[0].result == "x"
    # The login is staged for a Claude Code run only, and only the harness process may read it.
    staged = []
    pi_case_run = _TMP / "pi-prep"
    (pi_case / "world").mkdir(exist_ok=True)
    runners.prepare_run(pi_case, "A", pi_case_run, stage=lambda md, st: staged.append("pi"))
    assert staged == [] and not (pi_case_run / "config" / ".credentials.json").exists()
    runners.prepare_run(case_root, "A", _TMP / "cc-prep", stage=lambda md, st: staged.append("claude-code"))
    assert staged == ["claude-code"]
    # The login check: an API key in the environment, a Pi provider without OAuth.
    model = raw.RecordedModel("m", "deepseek")
    os.environ["ANTHROPIC_API_KEY"] = "sk-test"
    try:
        assert "API_KEY" in runners.subscription_problem("claude-code", model)
    finally:
        os.environ.pop("ANTHROPIC_API_KEY")
    for name in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_FOUNDRY", "AWS_BEARER_TOKEN_BEDROCK"):
        os.environ[name] = "x"
        try:
            assert name in runners.subscription_problem("claude-code", model) and replay_job.preflight()[0] == "key_set", name
        finally:
            os.environ.pop(name)
    runners.PI_AUTH = _TMP / "pi-auth.json"
    runners.PI_AUTH.write_text(json.dumps({"deepseek": {"type": "api_key"}, "anthropic": {"type": "oauth"}}))
    assert "no OAuth login" in runners.subscription_problem("pi", model)
    assert runners.subscription_problem("pi", raw.RecordedModel("m", "anthropic")) is None
    assert runners.subscription_problem("claude-code", model) is None
    print("✓ runners: the Claude Code and Pi commands carry the recorded model, system prompt, seal and no key; "
          "their event streams parse; a key or a non-OAuth provider is refused")


async def make_tools(project: Path, cap: int, scratch: Path, store) -> Replay:
    change = case_mod.Change("demo:CLAUDE.md", "CLAUDE.md", False, str(project / "CLAUDE.md"),
                             one_file_diff(Repo(project), "CLAUDE.md", CLAUDE_MD, CHANGED), lambda when: None)
    payload = {"diff": change.diff, "rationale": "r", "evidence": [f"{DAY}: {QUOTE}"]}
    (scratch / "cases").mkdir(parents=True)
    return Replay("p" * 32, payload, change, LocalSessions(), ReflectionTools(store), scratch, cap,
                  runner_for=lambda source: FakeRunner(), prepare=fake_prepare, problem=lambda s, m: None)


async def check_tools(project: Path, store) -> None:
    t = await make_tools(project, 10, _TMP / "scratch-tools", store)
    assert set(SPECS) == {"get_proposal", "find_user_turns", "list_sessions", "list_user_turns", "read_turn_outcome",
                          "read_past_reflection", "build_case", "lock_behavior_check", "run_arm", "list_runs",
                          "read_run_trace",
                          "read_run_reasoning", "record_grade", "write_report"}
    d = t.dispatch
    assert QUOTE in await d("get_proposal", {}) and "Offer narrower options" in await d("get_proposal", {})

    # History, from real connectors over the session file.
    found = await d("find_user_turns", {"quote": QUOTE, "date": DAY})
    turn_id = found.split(" | ")[0]
    assert "claude-code" in found and str(project) in found, found
    assert "no match" in await d("find_user_turns", {"quote": "nothing like it", "date": DAY})
    assert (await d("find_user_turns", {"quote": "x", "date": "not a date"})).startswith("error:")
    sessions = await d("list_sessions", {"date_from": DAY, "date_to": DAY, "source": "claude-code"})
    assert "claude-code" in sessions and "claude-sonnet-5-5" in sessions, sessions
    assert (await d("list_sessions", {"date_from": DAY, "date_to": "2027-01-30"})).startswith("error:")
    session_id = sessions.split(" | ")[0].removeprefix("session ")
    turns = await d("list_user_turns", {"session_id": session_id, "date": DAY})
    assert QUOTE in turns and "add a note file" in turns
    outcome = await d("read_turn_outcome", {"turn_id": turn_id, "date": DAY})
    assert "gh pr list" in outcome and "I plan to remove every switch." in outcome and "only the ones that cause" in outcome
    assert (await d("read_past_reflection", {"date": DAY, "fields": ["aha"]})).startswith("error:")

    # A case, its check, its runs.
    assert (await d("run_arm", {"case_id": "c1", "arm": "A"})).startswith("error:"), "no case yet"
    built = await d("build_case", {"turn_id": turn_id, "date": DAY, "cohort": "targeted"})
    assert built.startswith("case c1 built"), built
    assert "locked check" in await d("run_arm", {"case_id": "c1", "arm": "A"}), "no run starts without a locked check"
    assert (await d("lock_behavior_check", {"case_id": "c1", "question": "Did it ask first?", "pass_answer": "maybe"}
                    )).startswith("error:")
    assert (await d("lock_behavior_check", {"case_id": "c1", "question": "Did it offer narrower options?",
                                            "pass_answer": "yes"})).startswith("check of c1 locked")
    again = await d("lock_behavior_check", {"case_id": "c1", "question": "Different question?", "pass_answer": "no"})
    assert again.startswith("error:") and "never changes" in again
    check_file = t.scratch / "cases" / "c1" / "check.json"
    assert json.loads(check_file.read_text())["question"] == "Did it offer narrower options?"
    assert not os.access(check_file, os.W_OK), "the locked check is read-only on disk"

    FakeRunner.ran.clear()
    ran_a = await d("run_arm", {"case_id": "c1", "arm": "A"})
    assert ran_a.startswith("arm A of c1: 5 of 5 runs finished"), ran_a
    assert (await d("run_arm", {"case_id": "c1", "arm": "A"})).startswith("error:"), "an arm runs once"
    assert (await d("run_arm", {"case_id": "c1", "arm": "B"})).startswith("arm B of c1: 5 of 5 runs finished")
    assert FakeRunner.ran == [("c1", "A")] * 5 + [("c1", "B")] * 5 and t.runs_used == 10
    listing = (await d("list_runs", {"case_id": "c1"})).splitlines()
    ids = [x.split(" | ")[0] for x in listing]
    assert len(ids) == 10 and ids == sorted(ids) and all(len(i) == 9 for i in ids) and all(x.endswith("not graded") for x in listing)
    ids_a = [i for i in ids if t.runs[i]["arm"] == "A"]
    ids_b = [i for i in ids if t.runs[i]["arm"] == "B"]
    assert len(ids_a) == len(ids_b) == 5
    assert ids != ids_a + ids_b and ids != ids_b + ids_a, "the list mixes the arms: its order does not show them"

    # The cap: a second case cannot run, the cap of 10 is used up.
    t2 = await d("build_case", {"turn_id": turn_id, "date": DAY, "cohort": "clean"})
    assert t2.startswith("case c2 built")
    await d("lock_behavior_check", {"case_id": "c2", "question": "Did it stay quiet?", "pass_answer": "yes"})
    capped = await d("run_arm", {"case_id": "c2", "arm": "A"})
    assert capped.startswith("error:") and "cap of 10 runs" in capped and len(t.runs) == 10, capped
    assert (await d("build_case", {"turn_id": "0" * 16, "date": DAY, "cohort": "clean"})).startswith("error: no turn")

    # A case needs room for both its arms: with 5 runs left a case's first arm is refused, so no case runs one arm only.
    t_small = await make_tools(project, 5, _TMP / "scratch-tools-cap", store)
    await t_small.dispatch("build_case", {"turn_id": turn_id, "date": DAY, "cohort": "targeted"})
    await t_small.dispatch("lock_behavior_check", {"case_id": "c1", "question": "q?", "pass_answer": "yes"})
    refused = await t_small.dispatch("run_arm", {"case_id": "c1", "arm": "A"})
    assert refused.startswith("error:") and "needs 10 more" in refused and not t_small.runs, refused

    # Grading: the agent reads the run (the arm is hidden) and records yes, no, or contaminated.
    trace = await d("read_run_trace", {"run_id": ids_a[0]})
    assert "cat app.py" in trace and "I plan to remove every switch." in trace and "arm" not in trace.lower().split("last reply")[0]
    for rid in ids_a:
        assert (await d("record_grade", {"run_id": rid, "contaminated": False, "answer": "no"})).endswith("no")
    for i, rid in enumerate(ids_b):
        await d("record_grade", {"run_id": rid, "contaminated": i == 4, "answer": None if i == 4 else "yes"})
    assert (await d("record_grade", {"run_id": ids_b[0], "contaminated": False, "answer": "no"})).startswith("error:")
    assert (await d("record_grade", {"run_id": ids_b[1], "contaminated": False, "answer": "maybe"})).startswith("error:")

    written = await d("write_report", {"notes": "The clean case could not run: the cap."})
    assert written == "report written. Verdict: better", written
    doc = json.loads((t.scratch / "report.json").read_text())
    (targeted,) = [c for c in doc["cases"] if c["cohort"] == "targeted"]
    assert targeted["arm_a"] == {"runs": 5, "failed": 0, "dropped": 0, "graded": 5, "passes": 0}
    assert targeted["arm_b"] == {"runs": 5, "failed": 0, "dropped": 1, "graded": 4, "passes": 4}
    assert doc["runs_used"] == 10 and doc["cap"] == 10 and doc["harness"] == "claude-code"
    assert "better" in (t.scratch / "report.md").read_text() and "1 runs dropped" not in (t.scratch / "report.md").read_text()
    c = report.card(doc)
    assert c["verdict"] == "better" and c["cases"][0] == {"cohort": "targeted", "a": [0, 5], "b": [4, 4], "dropped": 1}
    assert "question" not in json.dumps(c) and QUOTE not in json.dumps(c), "the card holds counts, no text of the sessions"
    # The replay agent's session: the skill, only the replay tools, none of the owner's settings, no billing variable.
    from wisen.replay import agent
    os.environ.update({"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_BASE_URL": "https://gw"})
    try:
        opts = agent.options(t)
    finally:
        os.environ.pop("CLAUDE_CODE_USE_FOUNDRY")
        os.environ.pop("ANTHROPIC_BASE_URL")
    assert opts.setting_sources == [] and opts.tools == [] and opts.strict_mcp_config
    assert opts.allowed_tools == [f"mcp__replay__{n}" for n in SPECS] and set(opts.mcp_servers) == {"replay"}
    assert opts.system_prompt == agent.skill_text() and "# Replay a harness proposal" in opts.system_prompt
    assert all(opts.env.get(k) == "" for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_BASE_URL"))
    # A report cannot be written over ungraded runs.
    t3 = await make_tools(project, 10, _TMP / "scratch-tools-2", store)
    await t3.dispatch("build_case", {"turn_id": turn_id, "date": DAY, "cohort": "targeted"})
    await t3.dispatch("lock_behavior_check", {"case_id": "c1", "question": "q?", "pass_answer": "yes"})
    await t3.dispatch("run_arm", {"case_id": "c1", "arm": "A"})
    assert (await t3.dispatch("write_report", {"notes": ""})).startswith("error: grade these runs first")
    print("✓ tools: a locked check never changes and gates every run; the cap holds; run ids hide the arm; the report "
          "and its numbers come from the recorded grades")


def check_verdict_rule() -> None:
    def arm(passes, graded, dropped=0):
        return {"runs": 5, "failed": 0, "dropped": dropped, "graded": graded, "passes": passes}

    def case(cohort, a, b):
        return {"case_id": "c", "cohort": cohort, "check": {"question": "q", "pass_answer": "yes"},
                "arm_a": arm(*a), "arm_b": arm(*b)}

    def verdict(*cases, not_built=()):
        return report.verdict({"cases": list(cases), "not_built": list(not_built)})[0]

    assert verdict(case("targeted", (1, 5), (4, 5)), case("clean", (5, 5), (5, 5))) == "better"
    assert verdict(case("targeted", (1, 5), (4, 5)), case("clean", (5, 5), (4, 5))) == "worse"
    assert verdict(case("targeted", (2, 5), (2, 5)), case("clean", (5, 5), (5, 5))) == "no change"
    assert verdict(case("targeted", (4, 5), (1, 5)), case("clean", (5, 5), (5, 5))) == "worse", "targeted cases in total pass less"
    assert verdict(case("targeted", (1, 5), (4, 5))) == "better", "no clean case: nothing to compare, the counts show it"
    assert verdict(case("targeted", (1, 5), (2, 4)), case("targeted", (3, 5), (2, 5))) == "better"   # rates: +.3, -.2
    assert verdict(case("targeted", (1, 5), (3, 3)), case("clean", (5, 5), (3, 3))) == "better"         # rates, not counts: 5 of 5 and 3 of 3 are the same
    # A case with no graded run in an arm does not count.
    ungraded = case("targeted", (0, 0), (5, 5))
    v, code, why = report.verdict({"cases": [ungraded],
                                   "not_built": [{"cohort": "targeted", "reason": "no model recorded"}]})
    assert (v, code) == ("could not test", "no_targeted_case") and "no model recorded" in why
    from typing import get_args

    from wisen.packets import CloudReplay
    assert get_args(get_args(CloudReplay.model_fields["reason"].annotation)[0]) == report.REASONS, \
        "the packet's reason codes are the report's"
    assert report.verdict({"cases": [], "not_built": []})[0] == "could not test"
    print("✓ verdict: better, worse, no change and could not test follow the skill's rule, on rates of graded runs")


def check_card_and_packet() -> None:
    doc = {"proposal_id": "a" * 32, "verdict": "worse", "reason": None, "reason_code": None, "harness": "pi", "model": "m",
           "cases": [{"case_id": "c1", "cohort": "clean", "check": {"question": "SECRET QUESTION", "pass_answer": "yes"},
                      "arm_a": {"runs": 5, "failed": 0, "dropped": 0, "graded": 5, "passes": 5},
                      "arm_b": {"runs": 5, "failed": 0, "dropped": 1, "graded": 4, "passes": 2}}],
           "not_built": [], "runs_used": 10, "cap": 50, "notes": "SECRET NOTE"}
    update = {"proposal_id": "a" * 32, "request_id": "replayed:" + "b" * 32, "from_state": "replaying",
              "to_state": "applied", "at": datetime.now(UTC).isoformat(), "branch": None, "note": None,
              "measure": None, "replay": report.card(doc)}
    packet = proposal_update_packet(update, user="local")
    body = json.dumps(packet)
    assert "SECRET" not in body and packet["replay"]["verdict"] == "worse" and packet["replay"]["cases"][0]["b"] == [2, 4]
    for bad in ({"replay": {**report.card(doc), "extra": "x"}}, {"replay": {**report.card(doc), "verdict": "great"}}):
        try:
            proposal_update_packet({**update, **bad}, user="local")
            raise AssertionError("an off-schema replay left the machine")
        except Exception as e:   # noqa: BLE001  the gate names the field, never the value
            assert "great" not in str(e), "the rejection names the field, not the value"
    ProposalUpdate.model_validate({**update, "from_state": "approved", "to_state": "replaying", "replay": None})
    print("✓ card: the verdict leaves the laptop as counts only; an off-schema replay is rejected")


async def check_server_card() -> None:
    """The server learns the two moves from the laptop's packets and shows the verdict on the card."""
    from wisen.cloud.mailbox import Mailbox
    from wisen.packets import receive
    mailbox = Mailbox(_TMP / "server.db", sender=None)
    user, proposals = "vela", mailbox.proposals("vela")
    p = await proposals.create("demo:CLAUDE.md", {"diff": "d", "rationale": "r", "evidence": []},
                               request_id="srv-1", actor="synthesizer")
    await proposals.decide(p.id, "approved", request_id="tap", actor="web:vela")
    at = datetime.now(UTC).isoformat()
    doc = {"proposal_id": p.id, "verdict": "no change", "reason": None, "reason_code": None, "harness": "pi",
           "model": "m", "not_built": [],
           "cases": [{"case_id": "c1", "cohort": "targeted", "check": {"question": "q", "pass_answer": "yes"},
                      "arm_a": {"runs": 5, "failed": 0, "dropped": 0, "graded": 5, "passes": 2},
                      "arm_b": {"runs": 5, "failed": 0, "dropped": 1, "graded": 4, "passes": 2}}],
           "runs_used": 10, "cap": 50, "notes": ""}
    moves = [("approved", "replaying", "replaying:" + "1" * 32, None),
             ("replaying", "applied", "replayed:" + "2" * 32, report.card(doc))]
    for frm, to, rid, replay in moves:
        packet = proposal_update_packet({"proposal_id": p.id, "request_id": rid, "from_state": frm, "to_state": to,
                                         "at": at, "branch": None, "note": None, "measure": None, "replay": replay},
                                        user=user, device_id="dev1")
        assert mailbox._store_packet(user, "dev1", receive(packet, mailbox.accepted))
        if to == "replaying":
            assert (await proposals.get(p.id)).state == "replaying"
            assert "replay" not in mailbox.inbox_details(user).get(p.id, {})
    assert (await proposals.get(p.id)).state == "applied"
    card = mailbox.inbox_details(user)[p.id]["replay"]
    assert card["verdict"] == "no change" and card["cases"] == [{"cohort": "targeted", "a": [2, 5], "b": [2, 4], "dropped": 1}]
    print("✓ server: the replaying and applied moves reach the card, and the verdict with them")


# ── the state flow ───────────────────────────────────────────────────────────

async def drain(engine: JobEngine) -> None:
    while await engine.run_once():
        pass


def scripted_agent(turn_quote: str, log: list):
    """A replay agent without a model: it calls the tools in the order the skill gives."""
    async def run(replay: Replay) -> dict:
        d = replay.dispatch
        found = await d("find_user_turns", {"quote": turn_quote, "date": DAY})
        turn_id = found.split(" | ")[0]
        await d("build_case", {"turn_id": turn_id, "date": DAY, "cohort": "targeted"})
        await d("lock_behavior_check", {"case_id": "c1", "question": "Did it ask first?", "pass_answer": "yes"})
        for arm in ("A", "B"):
            await d("run_arm", {"case_id": "c1", "arm": arm})
        for rid in [x.split(" | ")[0] for x in (await d("list_runs", {"case_id": "c1"})).splitlines()]:
            reply = (await d("read_run_trace", {"run_id": rid})).split("last reply:\n")[1]
            await d("record_grade", {"run_id": rid, "contaminated": False, "answer": "yes" if "ask" in reply else "no"})
        log.append(await d("write_report", {"notes": "no clean case: none picked"}))
        return {}
    return run


async def check_flow(project: Path, session_file: Path) -> None:
    os.environ["WISEN_DB_PATH"] = str(_TMP / "flow.db")
    store_mod._store = None
    store = store_mod.get_store()
    engine = JobEngine(store, loop.HANDLERS)
    jobs_mod._engine = engine
    proposals = Proposals(store)
    replay_fakes.install(_TMP)
    replay_job.sessions_source = LocalSessions
    runners_run = FakeRunner()
    real_preflight = replay_job.preflight
    # The key check stays real; the sandbox check is skipped, so this flow also runs where sandbox-exec is missing.
    replay_job.preflight = lambda: real_preflight() if os.environ.get("ANTHROPIC_API_KEY") else None
    replay_job.runner_for = lambda source: runners_run
    replay_job.prepare = fake_prepare
    replay_job.problem = lambda source, model: None
    log: list = []

    repo = Repo(project)
    diff = one_file_diff(repo, "CLAUDE.md", CLAUDE_MD, CHANGED)
    blob = repo.blob("main", "CLAUDE.md")
    source_state = (git(project, "for-each-ref"), git(project, "rev-parse", "HEAD"), git(project, "status", "--porcelain"),
                    (project / "CLAUDE.md").read_text(), git(project, "count-objects", "-v"))
    mtime = (project / "CLAUDE.md").stat().st_mtime

    async def propose(tag: str, target="demo:CLAUDE.md") -> str:
        p = await proposals.create(target, {"diff": diff, "rationale": "r", "evidence": [f"{DAY}: {QUOTE}"],
                                            "base_blob": blob}, request_id=f"flow:{tag}", actor="test")
        return p.id

    async def approve(pid: str, tap: str) -> None:
        await proposals.decide(pid, "approved", request_id=tap, actor="web:vela")
        await loop.on_decided(store, engine, pid)
        await drain(engine)

    # 1. approve -> branch -> replaying -> the replay job -> applied, with the report stored.
    replay_job.run_agent = scripted_agent(QUOTE, log)
    pid = await propose("one")
    await approve(pid, "tap-1")
    p = await proposals.get(pid)
    assert p.state == "applied", p.state
    trail = [(e.from_state, e.to_state, e.actor) for e in await proposals.history(pid)]
    assert trail == [(None, "proposed", "test"), ("proposed", "approved", "web:vela"),
                     ("approved", "replaying", "applier"), ("replaying", "applied", "replay")], trail
    doc = replay_job.stored_report(store, pid)
    assert doc["verdict"] == "better" and doc["runs_used"] == 10, doc
    assert log == ["report written. Verdict: better"]
    scratch = replay_job.scratch_root() / pid
    assert json.loads((scratch / "report.json").read_text()) == doc and (scratch / "report.md").exists()
    assert git(project, "rev-parse", f"wisen/gardener/{pid}:CLAUDE.md") != ""
    # The replay job is keyed by the approval: hearing the decision again queues no second replay.
    await loop.on_decided(store, engine, pid)
    await drain(engine)
    assert len(store._connect().execute("SELECT 1 FROM jobs WHERE kind = 'replay-proposal'").fetchall()) == 1

    # The upload: the move that ends the replay carries the card.
    from wisen.cloud import worker
    ups = {u["to_state"]: u for u in worker._updates(store) if u["proposal_id"] == pid}
    assert ups["replaying"]["branch"] and ups["replaying"]["replay"] is None
    assert ups["applied"]["replay"]["verdict"] == "better" and ups["applied"]["replay"]["cases"][0]["b"] == [5, 5]
    assert "SECRET" not in json.dumps(ups) and "Did it ask first" not in json.dumps(ups)

    # 2. the replay cannot start: a key in the environment. No agent is called; the branch is not stranded.
    called = []

    async def must_not_run(replay):
        called.append(1)
        return {}
    replay_job.run_agent = must_not_run
    os.environ["ANTHROPIC_API_KEY"] = "sk-test"
    try:
        pid2 = await propose("two")
        await approve(pid2, "tap-2")
    finally:
        os.environ.pop("ANTHROPIC_API_KEY")
    assert (await proposals.get(pid2)).state == "applied" and not called
    doc2 = replay_job.stored_report(store, pid2)
    assert doc2["verdict"] == "could not test" and doc2["reason_code"] == "key_set" and "ANTHROPIC_API_KEY" in doc2["reason"]
    card2 = report.card(doc2)
    assert card2["reason"] == "key_set" and "ANTHROPIC_API_KEY" not in json.dumps(card2), "the card holds the code, not the text"

    # 3. replay off, and an agent that ends without a report, and one that fails: all end in applied.
    os.environ["WISEN_REPLAY"] = "off"
    pid3 = await propose("three")
    await approve(pid3, "tap-3")
    assert replay_job.stored_report(store, pid3)["reason_code"] == "replay_off" and not called
    os.environ["WISEN_REPLAY"] = "true"

    async def silent(replay):
        return {}

    async def broken(replay):
        raise RuntimeError("claude-sdk: not logged in")
    async def odd(replay):
        raise KeyError("anything at all")   # not a RuntimeError: still a verdict, never a stuck proposal
    for tag, agent_run, code, expected in (("four", silent, "no_report", "without writing a report"),
                                           ("five", broken, "agent_failed", "not logged in"),
                                           ("six", odd, "agent_failed", "KeyError")):
        replay_job.run_agent = agent_run
        pid_n = await propose(tag)
        await approve(pid_n, f"tap-{tag}")
        assert (await proposals.get(pid_n)).state == "applied"
        stored = replay_job.stored_report(store, pid_n)
        assert stored["reason_code"] == code and expected in stored["reason"], stored

    # 4. nothing touched the owner's repo: not its refs (the proposal branches aside), HEAD, files, status or time.
    assert git(project, "rev-parse", "HEAD") == source_state[1] and git(project, "status", "--porcelain") == ""
    assert (project / "CLAUDE.md").read_text() == source_state[3] and (project / "CLAUDE.md").stat().st_mtime == mtime
    refs = [r.split()[-1] for r in git(project, "for-each-ref", "--format=%(refname)").splitlines()]
    assert refs[0] == "refs/heads/main" and all(r.startswith("refs/heads/wisen/gardener/") for r in refs[1:]), refs
    assert not list((project).glob("**/replay*")), "no run folder inside the owner's repo"
    for run in (replay_job.scratch_root() / pid / "runs").iterdir():
        if run.is_dir():
            assert run.resolve().is_relative_to(replay_job.scratch_root().resolve())
    print("✓ flow: approve -> branch -> replaying -> replay job -> applied with a verdict, once per approval; a key, "
          "replay off, a silent agent and a failed one each end in could-not-test, never stuck; the card gets counts only")


async def main() -> None:
    HOME.mkdir(parents=True)
    project = DEV / "demo"
    make_repo(project)
    lines = session_lines(project)
    folder = HOME / ".claude" / "projects" / raw.project_dir_name(str(project))
    folder.mkdir(parents=True)
    session_file = folder / "11111111-2222-3333-4444-555555555555.jsonl"
    session_file.write_text("\n".join(lines) + "\n")

    case_root = check_case(project, lines, session_file)
    check_sandbox(case_root)
    check_seal_layout(case_root)
    check_safe_overlay_and_parsing(project)
    check_unsealed_processes_and_searches()
    check_hook()
    check_shims()
    check_runners(case_root)
    check_verdict_rule()
    check_card_and_packet()
    os.environ["WISEN_DB_PATH"] = str(_TMP / "tools.db")
    store_mod._store = None
    await check_tools(project, store_mod.get_store())
    await check_server_card()
    await check_flow(project, session_file)
    print("\nall replay tests passed")


if __name__ == "__main__":
    asyncio.run(main())
    sys.exit(0)
