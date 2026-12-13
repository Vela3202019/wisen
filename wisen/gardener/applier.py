"""
The applier: turns an approved proposal into exactly one commit on one
branch, `wisen/gardener/<proposal id>`, in the target's repo. It runs on the
laptop, the only machine that can see the repo.

Before it writes anything it re-checks, from local records only: the proposal
is approved and the decision record says so; the target passes the
allow-list (wisen/gardener/targets.py); the diff touches that one file and
nothing else; and the file is unchanged since the diff was made. A refusal
moves the proposal to `failed` with the reason; nothing is written.

Exactly once, even across a crash or a reconnect: the base commit is
journaled before the commit is made, and the commit's identity, time
(the approval's) and message are fixed, so a rerun builds the same commit id;
the branch is created only if it does not exist (or already points at that
commit). The commit is built in a temporary index, so no checkout, index or
work tree of yours is touched.

A proposal drafted on the server (stage B) was drafted against the file as
the server saw it, secret-redacted. Where its hunks touch a redacted line the
diff does not apply to the real file as it is, so the applier applies it to
the redacted text instead and keeps the real text of every line the change
does not add (`apply_redacted`): the lines the owner approved are written
exactly, and no placeholder replaces a real value.

Merge detection (`detect_merges`) watches applied branches: in the default
branch (merged, also by squash: the file there matches the branch), or
deleted unmerged (abandoned). A merge starts the 2-week measure timer. A
published proposal's fate is its pull request's on GitHub, whatever branch it
was based on, so gh is asked instead and the local branch is ignored: merged,
closed unmerged (abandoned), or still open; if gh cannot answer, the pass
reports nothing for it.
"""
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from wisen.gardener import publisher
from wisen.gardener.git import GitError, Repo, diff_paths
from wisen.gardener.targets import Refused, Target, resolve
from wisen.jobs import insert_job, ts
from wisen.proposals import Proposals
from wisen.redact import redact
from wisen.store import SqliteStore

MEASURE_AFTER = timedelta(days=14)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def branch_name(proposal_id: str) -> str:
    return f"wisen/gardener/{proposal_id}"


def record_found(t: Target, when: str) -> None:
    """Home only: make main hold the file as it is on disk, so a branch from
    main changes exactly what the proposal shows, and keep the home repo's
    own index in step with main, so your merge sees a clean tree."""
    repo, main = t.repo, t.repo.resolve("refs/heads/main")
    live = t.live_file()
    blob = repo.out("hash-object", "-w", "--", str(live)) if live.is_file() else None
    if repo.blob(main, t.path) == blob:
        return
    with repo.scratch_index() as env:
        repo.run("read-tree", main, env=env)
        if blob:
            repo.run("update-index", "--add", "--cacheinfo", f"100644,{blob},{t.path}", env=env)
        else:
            repo.run("update-index", "--force-remove", "--", t.path, env=env)
        tree = repo.out("write-tree", env=env)
    commit = repo.commit_tree(tree, main, f"wisen: record {t.path} as found on disk\n", when)
    repo.run("update-ref", "refs/heads/main", commit, main)
    repo.run("read-tree", "refs/heads/main")


def check(store: SqliteStore, proposal_id: str) -> dict:
    """The re-checks; returns what the commit step needs, or {"refused": why}."""
    with closing(store._connect()) as conn:
        row = conn.execute("SELECT * FROM proposals WHERE user_id = ? AND id = ?",
                           (store.user_id, proposal_id)).fetchone()
        memo = conn.execute("SELECT * FROM proposal_decisions WHERE user_id = ? AND proposal_id = ?",
                            (store.user_id, proposal_id)).fetchone()
    if row is None or row["state"] != "approved" or memo is None or memo["decision"] != "approved":
        return {"refused": "no approval on record"}
    payload = json.loads(row["payload"])
    try:
        t = resolve(row["target"])
        # git's own date format; the approval's time, so a rerun commits the same.
        when = f"{int(datetime.fromisoformat(memo['at']).timestamp())} +0000"
        if t.is_home:
            record_found(t, when)
        base = t.base()
        if base is None:
            raise Refused(f"{t.alias} has no default branch to start from")
        if diff_paths(t.repo, payload["diff"]) != [t.path]:
            raise Refused(f"the diff changes files other than {t.path}")
        if t.repo.blob(base, t.path) != payload.get("base_blob"):
            raise Refused(f"{t.name} changed since the diff was made")
    except (Refused, GitError) as e:
        return {"refused": str(e)}
    return {"work_tree": str(t.repo.work_tree), "git_dir": str(t.repo.git_dir) if t.repo.git_dir else None,
            "path": t.path, "base": base, "when": when, "branch": branch_name(proposal_id),
            "redacted": payload.get("origin") == "server"}


def _message(proposal_id: str, target: str, rationale: str) -> str:
    first = " ".join(rationale.split())[:200]
    return f"wisen gardener: update {target}\n\n{first}\n\nProposal: {proposal_id}\n"


def commit(info: dict, proposal_id: str, target: str, rationale: str, diff: str) -> dict:
    """Make the branch's one commit (or find it, on a rerun). Raises Refused
    when the diff does not apply or the branch already holds something else."""
    repo = Repo(Path(info["work_tree"]), Path(info["git_dir"]) if info["git_dir"] else None)
    with repo.scratch_index() as env:
        repo.run("read-tree", info["base"], env=env)
        if not repo.ok("apply", "--cached", "--whitespace=nowarn", "-", env=env, input=diff):
            blob = repo.blob(info["base"], info["path"])
            text = apply_redacted(repo.read_blob(blob) if blob else "", diff) if info.get("redacted") else None
            if text is None:
                raise Refused(f"the diff no longer applies to {target}")
            mode = repo.out("ls-tree", info["base"], "--", info["path"]).split(" ", 1)[0] or "100644"
            new = repo.out("hash-object", "-w", "--stdin", input=text)
            repo.run("update-index", "--add", "--cacheinfo", f"{mode},{new},{info['path']}", env=env)
        tree = repo.out("write-tree", env=env)
    sha = repo.commit_tree(tree, info["base"], _message(proposal_id, target, rationale), info["when"])
    if not repo.create_ref(f"refs/heads/{info['branch']}", sha):
        raise Refused(f"branch {info['branch']} already exists with other content")
    return {"commit": sha, "new_blob": repo.blob(sha, info["path"])}


def apply_redacted(real: str, diff: str) -> str | None:
    """`diff` was drafted against `redact(real)`: apply its hunks to that text
    line by line, writing the real line wherever the change keeps one and the
    diff's line wherever it adds one. None when the hunks do not match the
    redacted text, when redaction did not change the file (the diff simply
    does not apply), or when it changed the number of lines (a multi-line
    secret), since then no line maps back."""
    shown = redact(real)
    old, seen = real.splitlines(keepends=True), shown.splitlines(keepends=True)
    if shown == real or len(old) != len(seen):
        return None
    lines = diff.splitlines(keepends=True)
    start = next((n for n, line in enumerate(lines) if line.startswith("@@")), len(lines))
    out, pos, last = [], 0, None
    for line in lines[start:]:
        if m := _HUNK.match(line):
            first = int(m[1]) - 1 if int(m[2] or 1) else int(m[1])
            if first < pos:
                return None
            out += old[pos:first]
            pos = first
        elif line[:1] in (" ", "-"):
            if pos >= len(seen) or seen[pos].rstrip("\r\n") != line[1:].rstrip("\r\n"):
                return None
            if line[0] == " ":
                out.append(old[pos])
            pos += 1
        elif line[:1] == "+":
            out.append(line[1:])
        elif line.startswith("\\"):
            if last == "+":   # the added line ends the file without a newline
                out[-1] = out[-1].removesuffix("\n")
        else:
            return None
        last = line[:1]
    return "".join(out + old[pos:])


def attempt(store: SqliteStore, proposal_id: str) -> str | None:
    """The request id of the approval being acted on (None: no approval on
    record). A proposal that was reset and approved again is a new attempt, so
    its moves carry new request ids; a resend of the same attempt still hits
    its receipt."""
    with closing(store._connect()) as conn:
        memo = conn.execute("SELECT request_id FROM proposal_decisions WHERE user_id = ? AND proposal_id = ?",
                            (store.user_id, proposal_id)).fetchone()
    return memo["request_id"] if memo else None


def move_id(kind: str, store: SqliteStore, proposal_id: str) -> str:
    """The request id of the applier's move for this attempt, in the packet
    format `<kind>:<32 hex>` (wisen/packets.py)."""
    token = f"{proposal_id}:{attempt(store, proposal_id)}"
    return f"{kind}:{hashlib.sha256(token.encode()).hexdigest()[:32]}"


def record_applied(store: SqliteStore, proposals: Proposals, proposal_id: str, info: dict, made: dict) -> None:
    """The branch exists: record where it lives and move approved -> replaying (wisen/replay/job.py moves it on)."""
    now, request_id = ts(proposals.clock()), move_id("replaying", store, proposal_id)
    with store.transaction() as conn:
        proposals.transition_in(conn, proposal_id, "approved", "replaying", request_id, "applier", info["branch"])
        conn.execute(
            "INSERT INTO proposal_git (proposal_id, user_id, git_dir, work_tree, path, branch, base_commit, "
            "commit_sha, new_blob, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (proposal_id) DO NOTHING",
            (proposal_id, store.user_id, info["git_dir"] or "", info["work_tree"], info["path"], info["branch"],
             info["base"], made["commit"], made["new_blob"], now),
        )


def record_failed(proposals: Proposals, proposal_id: str, reason: str) -> None:
    request_id = move_id("failed", proposals.store, proposal_id)
    with proposals.store.transaction() as conn:
        proposals.transition_in(conn, proposal_id, "approved", "failed", request_id, "applier", reason[:1000])


# ── merge detection ───────────────────────────────────────────────────────────

def git_row(store: SqliteStore, proposal_id: str) -> sqlite3.Row | None:
    with closing(store._connect()) as conn:
        return conn.execute("SELECT * FROM proposal_git WHERE user_id = ? AND proposal_id = ?",
                            (store.user_id, proposal_id)).fetchone()


def _merged(repo: Repo, row: sqlite3.Row, pr_url: str | None) -> tuple[bool | None, datetime | None, str]:
    """True if merged; False if the branch (or its pull request) is gone
    unmerged; None if still open."""
    if pr_url:
        details = publisher.pr_details(repo, pr_url)
        merged = {"MERGED": True, "CLOSED": False}.get(details["state"])
        try:
            when = datetime.fromisoformat(details.get("mergedAt") or "") if merged else None
        except ValueError:
            when = None
        return merged, when, "github" if when else "detected"
    refs = ["refs/heads/main"] if row["git_dir"] else repo.default_refs()
    for ref in refs:
        if repo.ok("merge-base", "--is-ancestor", row["commit_sha"], ref):
            merges = repo.out("log", "--first-parent", "--merges", "--ancestry-path", "--reverse",
                              "--format=%H %ct", f"{row['commit_sha']}..{ref}").splitlines()
            for merged in merges:
                commit, stamp = merged.split()
                if not repo.ok("merge-base", "--is-ancestor", row["commit_sha"], f"{commit}^1"):
                    return True, datetime.fromtimestamp(int(stamp), UTC), "git"
            # Fast-forwarded: the approval commit time is not the merge time.
            return True, None, "detected"
        if row["new_blob"] and repo.blob(ref, row["path"]) == row["new_blob"]:
            # Squash/rebase: find the last change of this path on the default branch.
            stamp = repo.out("log", "-1", "--first-parent", "--format=%ct", ref, "--", row["path"])
            return (True, datetime.fromtimestamp(int(stamp), UTC), "git") if stamp.isdigit() else (
                True, None, "detected")
    return (None if repo.resolve(f"refs/heads/{row['branch']}") else False), None, "detected"


def detect_merges(store: SqliteStore, proposals: Proposals) -> list[tuple[str, str]]:
    """Move applied proposals whose branch merged (or was deleted unmerged,
    or whose pull request was closed unmerged).
    A merge sets the measure timer in the same transaction. Safe to call
    any time: each move has a fixed request id."""
    moved = []
    with closing(store._connect()) as conn:
        applied = conn.execute(
            "SELECT id, pr_url FROM proposals WHERE user_id = ? AND state = 'applied'", (store.user_id,)).fetchall()
    for proposal_id, pr_url in applied:
        row = git_row(store, proposal_id)
        if row is None:
            continue
        repo = Repo(Path(row["work_tree"]), Path(row["git_dir"]) if row["git_dir"] else None)
        try:
            merged, merge_time, time_source = _merged(repo, row, pr_url)
        except (GitError, publisher.PublishError) as e:
            print(f"[gardener] cannot check {row['branch']}: {e}")
            continue
        if merged is None:
            continue
        now = proposals.clock()
        if time_source == "git" and not datetime.fromisoformat(row["applied_at"]) <= merge_time <= now:
            merge_time, time_source = None, "detected"
        with store.transaction() as conn:
            if merged:
                proposals.transition_in(conn, proposal_id, "applied", "merged", f"merged:{proposal_id}", "applier",
                                        row["branch"])
                anchor = merge_time or now
                conn.execute("UPDATE proposal_git SET merged_at = COALESCE(merged_at, ?), merge_time_source = ? "
                             "WHERE proposal_id = ?", (ts(anchor), time_source, proposal_id))
                insert_job(conn, store.user_id, "measure-proposal", {"proposal_id": proposal_id},
                           request_id=f"measure:{proposal_id}", run_after=anchor + MEASURE_AFTER, max_attempts=3,
                           now=now)
            else:
                proposals.transition_in(conn, proposal_id, "applied", "abandoned", f"abandoned:{proposal_id}",
                                        "applier", f"pull request {pr_url} was closed unmerged" if pr_url
                                        else f"{row['branch']} was deleted unmerged")
        moved.append((proposal_id, "merged" if merged else "abandoned"))
    return moved
