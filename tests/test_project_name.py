"""
A session's project is the git repo its working directory belongs to: a
worktree maps to its main repo; a deleted or non-git folder keeps its own last
name; a transcript with no cwd falls back to the encoded folder name.
Run from the repo root:  python3 -m tests.test_project_name
"""
import asyncio
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

HOME = Path(tempfile.mkdtemp(prefix="wisen-project-")).resolve()
os.environ["WISEN_ROOT_DIR"] = str(HOME)  # connectors fix their dirs at import

from wisen.chat.search import _parse_claude_code_file
from wisen.connectors import claude_code, codex
from wisen.connectors.project import repo_name, repo_root
from wisen.evals import verification
from wisen.evals.miner import scan_all

DAY = "2026-12-09"
WS = HOME / "workspace"
REPO = WS / "qwestly-agent"
WORKTREE = WS / "_worktrees" / "qwestly-agent_role-only-answers_20261209T170041"
GONE = WS / "_worktrees" / "qwestly-agent_deleted-one_20261209T180000"   # never created
PLAIN = HOME / "tmp" / "scratch"
NOCWD = HOME / "no-cwd-project"


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def make_folders():
    REPO.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=REPO)
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=REPO)
    WORKTREE.parent.mkdir(parents=True)
    git("worktree", "add", "-q", "-b", "wt", str(WORKTREE), cwd=REPO)
    PLAIN.mkdir(parents=True)


def transcript(projects: Path, folder: str, cwd: str | None, sid: str):
    d = projects / folder
    d.mkdir(parents=True, exist_ok=True)
    extra = {"cwd": cwd} if cwd else {}
    events = [
        {"type": "user", "sessionId": sid, "timestamp": f"{DAY}T09:00:00.000Z", **extra,
         "message": {"role": "user", "content": "hello there"}},
        {"type": "assistant", "sessionId": sid, "timestamp": f"{DAY}T09:00:05.000Z", **extra,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}},
    ]
    (d / f"{sid}.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")


def encode(path) -> str:
    return claude_code._encode_project_path(str(path))


async def main():
    make_folders()

    # the helper
    assert repo_name(str(REPO)) == "qwestly-agent"
    assert repo_name(str(REPO / "sub" / "dir")) == "dir"          # not a folder: its own name
    (REPO / "sub").mkdir()
    assert repo_name(str(REPO / "sub")) == "qwestly-agent"        # a subfolder of the repo
    assert repo_name(str(WORKTREE)) == "qwestly-agent", repo_name(str(WORKTREE))
    assert repo_root(str(WORKTREE)) == REPO
    assert repo_name(str(GONE)) == GONE.name                       # folder no longer exists
    assert repo_root(str(GONE)) is None
    assert repo_name(str(PLAIN)) == "scratch"                      # not a git folder
    print("ok: repo_name — repo, subfolder, worktree, deleted folder, non-git folder")

    projects = HOME / ".claude" / "projects"
    transcript(projects, encode(REPO), str(REPO), "s-repo")
    transcript(projects, encode(WORKTREE), str(WORKTREE), "s-worktree")
    transcript(projects, encode(GONE), str(GONE), "s-gone")
    transcript(projects, encode(PLAIN), str(PLAIN), "s-plain")
    transcript(projects, "-Users-dev-demo-app", None, "s-nocwd")
    assert claude_code._CLAUDE_DIR == projects

    got = {s.session_id.rsplit(":", 1)[-1]: s async for s in claude_code.ingest(DAY)}
    for sid, path, name in [
        ("s-repo", REPO, "qwestly-agent"),
        ("s-worktree", WORKTREE, "qwestly-agent"),
        ("s-gone", GONE, GONE.name),
        ("s-plain", PLAIN, "scratch"),
    ]:
        assert got[sid].project_path == str(path), (sid, got[sid].project_path)
        assert got[sid].project_name == name, (sid, got[sid].project_name)
    # no cwd in any event: the old decoding of the folder name
    assert got["s-nocwd"].project_path == "/Users/dev/demo/app", got["s-nocwd"].project_path
    assert got["s-nocwd"].project_name == "app"
    print("ok: claude-code project_path is the event cwd; project_name is the repo")

    # miner / verification: worktree sessions group under their main repo
    tops = {}
    scans = {s.session_id: s for s in scan_all(projects)}
    assert {s.project_path for s in scans.values()} >= {str(WORKTREE), str(REPO)}
    assert verification._toplevel(str(WORKTREE), tops) == str(REPO)
    assert verification._toplevel(str(REPO), tops) == str(REPO)
    assert verification._toplevel(str(GONE), tops) is None
    print("ok: verification groups a worktree with its main repo")

    # chat search
    for sid, name in [("s-worktree", "qwestly-agent"), ("s-nocwd", "app")]:
        folder = encode(WORKTREE) if sid == "s-worktree" else "-Users-dev-demo-app"
        hits = _parse_claude_code_file(projects / folder / f"{sid}.jsonl", re.compile("hello"))
        assert hits and {h.project_name for h in hits} == {name}, (sid, hits)
    print("ok: chat search reports the repo")

    # codex: cwd from session_meta, resolved the same way
    day_dir = HOME / ".codex" / "sessions" / "2026" / "12" / "09"
    day_dir.mkdir(parents=True)
    events = [
        {"timestamp": f"{DAY}T09:00:00+00:00", "type": "session_meta",
         "payload": {"id": "cx", "cwd": str(WORKTREE)}},
        {"timestamp": f"{DAY}T09:00:01+00:00", "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "question"}]}},
    ]
    (day_dir / "rollout-cx.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
    cx = [s async for s in codex.ingest(DAY)]
    assert [(s.project_path, s.project_name) for s in cx] == [(str(WORKTREE), "qwestly-agent")], cx
    print("ok: codex project_name is the repo")


asyncio.run(main())
