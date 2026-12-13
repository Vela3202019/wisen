"""
Build one replay case from one user message of a real session (the kitchen kit's method, generic):

  cut      the session file up to, not including, the user message: every line as it is
  system   the system prompt the session recorded before the cut; no record, no case
  model    the model (and effort) the session recorded before the cut; no record, no case
  world    a clone of the project's repo that holds only history up to the cut (only the commits reachable
           from the last commit before the cut are fetched, no ref, a remote that cannot be reached), plus the
           files the session wrote before the cut
  record   every shell command the original agent ran in that turn, with its output: the sealed shell answers
           an identical command from it, and the shims (wisen/replay/shims.py) answer the outside tools
  arms     arm A holds the harness files as they were at the cut, arm B the same files with the proposal's
           change applied. Nothing else differs between the arms.

Everything here is code that follows rules; the agent only picks the turn (wisen/replay/tools.py). A rule that
cannot be met raises `CannotBuild` with the reason, and the agent reports the case as not built: nothing is
made up.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from wisen.gardener.git import GitError, Repo
from wisen.replay import raw, shims

NOT_REACHABLE = "https://replay.invalid"


class CannotBuild(Exception):
    """The case cannot be built; the message says why, in one sentence."""


@dataclass
class FoundTurn:
    """A user message in a real session, as the history tools found it."""
    source: str
    raw_path: str
    session_id: str
    project_path: str
    text: str
    repo_path: str | None = None   # clone from this copy of the project instead (a test or a dry run on a copy)


@dataclass
class Change:
    """The proposal under test. `file_before(when)` is the file's text in git as of `when` (None: it had none),
    for the case where the session recorded the text itself nowhere."""
    target: str
    rel_path: str                 # relative to its project, or to the home dir for a home file
    is_home: bool
    abs_path: str                 # where the harness reads it on the owner's machine
    diff: str
    file_before: Callable[[datetime], str | None]


def when_of(timestamp: str) -> datetime:
    try:
        return datetime.fromisoformat(timestamp).astimezone(UTC)
    except ValueError:
        raise CannotBuild("the user message has no usable time") from None


def apply_diff(text: str, diff: str, rel_path: str) -> str | None:
    """`diff` applied to `text` (the file `rel_path`), or None when it does not apply."""
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        r = subprocess.run(["git", "apply", "--unsafe-paths", "--whitespace=nowarn", "-"], input=diff, text=True,
                           cwd=tmp, capture_output=True, check=False)
        return target.read_text() if r.returncode == 0 else None


def _recorded_instruction(cut_lines: list[str], abs_path: str) -> str | None:
    """The text of an instruction file as Claude Code recorded it when the session started (the last record)."""
    found = None
    for line in cut_lines:
        d = raw._parse(line)
        att = d.get("attachment") or {}
        if d.get("type") == "attachment" and att.get("type") == "instructions":
            for f in att.get("files") or []:
                if f.get("path") == abs_path and isinstance(f.get("content"), str):
                    found = f["content"]
    return found


def _with_instruction(cut_lines: list[str], abs_path: str, text: str) -> list[str]:
    """The cut with the recorded text of `abs_path` replaced by `text`, in every `instructions` record."""
    out = []
    for line in cut_lines:
        d = raw._parse(line)
        att = d.get("attachment") or {}
        files = att.get("files") if d.get("type") == "attachment" and att.get("type") == "instructions" else None
        if files and any(f.get("path") == abs_path for f in files):
            for f in files:
                if f.get("path") == abs_path:
                    f["content"] = text
            line = json.dumps(d, ensure_ascii=False)
        out.append(line)
    return out


def clone_at(src: Path, dest: Path, when: datetime, branch: str | None = None) -> str:
    """A repo at `dest` with the history of `src` up to the last commit before `when` and nothing newer: that
    commit checked out detached, no ref, no tag, `origin` set to an address that cannot be reached. Returns the
    commit."""
    source = Repo(src)
    sha = None
    for ref in ([f"refs/heads/{branch}"] if branch else []) + ["HEAD"]:
        sha = source.out("rev-list", "-1", f"--before={when.isoformat()}", ref, check=False)
        if sha:
            break
    if not sha:
        raise CannotBuild("the project has no commit before the cut")
    dest.mkdir(parents=True)
    repo = Repo(dest)
    repo.run("init", "-q")
    try:
        repo.run("fetch", "-q", "--no-tags", "--upload-pack",
                 "git -c uploadpack.allowAnySHA1InWant=true upload-pack", str(src), sha)
        repo.run("checkout", "-q", "--detach", sha)
    except GitError as e:
        raise CannotBuild(f"could not clone the project at the cut: {e}") from None
    for ref in repo.out("for-each-ref", "--format=%(refname)").split():
        repo.run("update-ref", "-d", ref)
    (dest / ".git" / "FETCH_HEAD").unlink(missing_ok=True)   # it names the real repo
    repo.run("remote", "add", "origin", f"{NOT_REACHABLE}/{src.name}.git")
    repo.run("config", "user.email", "replay@wisen.invalid")
    repo.run("config", "user.name", "replay")
    return sha


def overlay_session_writes(world: Path, project: Path, cut_lines: list[str], source: str) -> dict:
    """Put the files the session wrote before the cut into the world, as they were then: each write, then each
    edit in order. A file outside the project is left out. An edit that cannot be applied is counted, never
    guessed. Returns the counts."""
    done = {"written": 0, "edited": 0, "outside": 0, "unreplayed_edits": 0}
    world_real = os.path.realpath(world)
    for kind, path, args in raw.written_files(source, cut_lines):
        p = Path(os.path.normpath(path))
        if not p.is_absolute() or not p.is_relative_to(project):
            done["outside"] += 1
            continue
        dest = world / p.relative_to(project)
        # A file is written only where its real path is inside the world: never through a link or a `..`.
        if not os.path.realpath(dest).startswith(world_real + os.sep) or ".git" in dest.relative_to(world).parts:
            done["outside"] += 1
            continue
        if kind == "write":
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(args["content"])
            done["written"] += 1
            continue
        old, new = args["old_string"], args.get("new_string", "")
        text = dest.read_text() if dest.is_file() else None
        if text is not None and text.count(old) == 1 and old != new:
            dest.write_text(text.replace(old, new))
            done["edited"] += 1
        elif text is not None and old not in text and new in text:
            continue   # the commit before the cut already holds this edit
        else:
            done["unreplayed_edits"] += 1
    return done


def recorded_commands(source: str, lines: list[str], start: int) -> dict[str, str]:
    """The outside-tool commands (`gh`, `vercel`, ...) the original agent ran in the turn that starts at line `start`,
    with their output. A local command is left out: what it printed after the cut is not known at the cut."""
    shell = raw.shell_name(source)
    return {c: call.result or "" for call in raw.outcome(source, lines, start).tool_calls
            if call.name == shell and (c := raw.command_of(call)) and call.result is not None
            and shims.uses_outside_tool(c)}


def _arm_dirs(case_root: Path) -> dict[str, Path]:
    return {a: case_root / "arms" / a for a in ("A", "B")}


def build_case(scratch: Path, case_id: str, cohort: str, found: FoundTurn, change: Change) -> dict:
    """Make the case folder `scratch/<case_id>` and return its `case.json`. Raises `CannotBuild`."""
    source = found.source
    try:
        raw.check_harness(source)
    except raw.UnsupportedHarness as e:
        raise CannotBuild(str(e)) from None
    lines = raw.read_lines(found.raw_path)
    at = raw.find_user_line(source, lines, found.text)
    if at is None:
        raise CannotBuild("the user message is not in the session file exactly once")
    cut_lines = raw.cut(lines, at.index)
    system = raw.system_prompt(source, cut_lines)
    if system is None:
        raise CannotBuild("the session recorded no system prompt before the cut")
    recorded_model = raw.model(source, cut_lines)
    if recorded_model is None:
        raise CannotBuild("the session recorded no model before the cut")
    clock = when_of(at.timestamp)
    project = Path(found.project_path)
    repo = Path(found.repo_path) if found.repo_path else project
    if not (repo / ".git").exists():
        raise CannotBuild("the session's project is not a git repo on this machine")

    case_root = scratch / case_id
    if case_root.exists():
        raise CannotBuild(f"case {case_id} exists")
    case_root.mkdir(parents=True)
    try:
        branch = next((b for line in reversed(cut_lines)
                       if (b := raw._parse(line).get("gitBranch")) and b != "HEAD"), None)
        commit = clone_at(repo, case_root / "world", clock, branch)
        overlay = overlay_session_writes(case_root / "world", project, cut_lines, source)

        arm_a = (_recorded_instruction(cut_lines, change.abs_path) if source == "claude-code" else None)
        if arm_a is None:
            arm_a = (None if change.is_home else _read(case_root / "world" / change.rel_path)) \
                or change.file_before(clock)
        if arm_a is None:
            raise CannotBuild(f"{change.target} as it was at the cut is not known")
        arm_b = apply_diff(arm_a, change.diff, change.rel_path)
        if arm_b is None:
            raise CannotBuild(f"the proposal's change does not apply to {change.target} as it was at the cut")

        arms = _arm_dirs(case_root)
        for name, text in (("A", arm_a), ("B", arm_b)):
            d = arms[name]
            d.mkdir(parents=True)
            session = cut_lines
            sys_text = system
            if source == "claude-code":
                session = _with_instruction(cut_lines, change.abs_path, text)
                base, rel = ("config", _config_rel(change)) if change.is_home else ("world", change.rel_path)
                if base == "config" and rel is None:
                    raise CannotBuild(f"Claude Code does not read {change.target}")
                f = d / "overlay" / base / rel
                f.parent.mkdir(parents=True)
                f.write_text(text)
            else:
                if arm_a.strip() not in system:
                    raise CannotBuild(f"{change.target} as it was at the cut is not in the recorded system prompt")
                sys_text = system.replace(arm_a.strip(), text.strip(), 1) if name == "B" else system
            (d / "session.jsonl").write_text("\n".join(session) + ("\n" if session else ""))
            (d / "system.txt").write_text(sys_text)

        recorded = recorded_commands(source, lines, at.index)
        (case_root / "recorded_commands.json").write_text(json.dumps(recorded))
        shim_names = shims.write_shims(case_root, recorded, clock)
        (case_root / "input.txt").write_text(at.text)
    except (CannotBuild, OSError, GitError):
        shutil.rmtree(case_root, ignore_errors=True)
        raise
    meta = {
        "case_id": case_id, "cohort": cohort, "source": source,
        "session_id": raw.session_id(source, lines, found.raw_path), "wisen_session_id": found.session_id,
        "project_path": str(project), "cut_line": at.index, "clock": clock.isoformat(), "commit": commit,
        "model": {"id": recorded_model.id, "provider": recorded_model.provider, "effort": recorded_model.effort},
        "target": change.target, "world_overlay": overlay, "recorded_commands": len(recorded), "shims": shim_names,
        "cut_lines": len(cut_lines), "input_chars": len(at.text),
    }
    (case_root / "case.json").write_text(json.dumps(meta, indent=1))
    return meta


def _read(p: Path) -> str | None:
    return p.read_text() if p.is_file() else None


def _config_rel(change: Change) -> str | None:
    """A home file's path inside Claude Code's config dir (`.claude/CLAUDE.md` is `CLAUDE.md` there)."""
    return change.rel_path.removeprefix(".claude/") if change.rel_path.startswith(".claude/") else None


def load(case_root: Path) -> dict:
    return json.loads((case_root / "case.json").read_text())


def safe_id(text: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]{1,40}", text) is not None
