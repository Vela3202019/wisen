"""
The proposal loop after the Synthesizer's proposals (build step 5 of the cloud plan, and plan step 9 of the
Observer plan), on temp git repos, a temp home dir and temp SQLite files: no model, no network, and
nothing outside the temp dir is read or written (git runs with an empty global config). The Synthesizer's
night is stood in for by `garden()`: a draft with `harness_proposals`, the real checks
(wisen/synthesis/harness.py), the replay and the recording of the proposals.

The checks (docs/plan/cloud-architecture.md §12):
  - an approved proposal produces exactly one commit on one branch, even if
    the laptop crashes mid-apply or reconnects and hears the decision again
  - a proposal for a disallowed path is refused after approval
  - a rejection note reaches the next night (past proposals are a tool the
    Synthesizer reads); the same change to the same file is refused
  - a proposal needs evidence that is in the reflection of its day; no day count is made in code
  - a measure job fires after merge and records its result
  - "Push & create PR" pushes only the applied branch to the repo's remote and
    opens one pull request with gh (a fake here), reused on a rerun
and the decisions behind them (§5.5): files outside a repo go through wisen's
home repo; proposals expire after 7 days; a day's proposals arrive as one
batch with the morning briefing. Plus the verification loop's numbers (§5.4)
and the replay before approval, through the runner interface with a fake.

Run: python3 -m tests.test_gardener
"""
import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="wisen-gardener-"))
HOME = _TMP / "laptop" / "home"   # each check group gets its own home dir and repos (`world`)
DEV = _TMP / "laptop" / "dev"
(_TMP / "gitconfig").write_text("")
os.environ.update({
    "WISEN_DB_PATH": str(_TMP / "laptop.db"),
    "WISEN_USER_ID": "local",
    "WISEN_EGRESS_LOG": str(_TMP / "egress.log"),
    "WISEN_ROOT_DIR": str(HOME),
    "GIT_SCAN_DIRS": str(DEV),
    "WISEN_GARDENER_HOME_REPO": str(_TMP / "laptop" / "home.git"),
    "WISEN_GARDENER_REPLAY_CASES": "2",
    "WISEN_OWNER_EMAIL": "dev@example.invalid",   # the fixtures' commits are the owner's unless they say otherwise
    "WISEN_MODEL": "test",
    "PYDANTIC_AI_NO_BANNER": "1",
    # Never the owner's git config, hooks or templates.
    "GIT_CONFIG_GLOBAL": str(_TMP / "gitconfig"),
    "GIT_CONFIG_NOSYSTEM": "1",
})
os.environ.pop("GITHUB_TOKEN", None)

import httpx
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from tests import replay_fakes
from wisen import jobs as jobs_mod
from wisen import store as store_mod
from wisen.cloud import worker
from wisen.cloud.client import pair
from wisen.cloud.mailbox import Mailbox
from wisen.cloud.server import create_app
from wisen.evals import runner, verification
from wisen.evals.cases import Case, ContextTurn, save_case
from wisen.gardener import applier, loop, publisher
from wisen.gardener.drafts import Draft
from wisen.gardener.git import Repo, diff_paths, one_file_diff
from wisen.gardener.targets import LocalFiles, Refused, allowed, editable_files, resolve
from wisen.jobs import LEASE, JobEngine
from wisen.proposals import IllegalTransition, Proposals
from wisen.store import SqliteStore

replay_fakes.install(_TMP)
from wisen.synthesis import harness
from wisen.synthesis.harness_tools import HarnessTools
from wisen.synthesis.schema import KeyMoment, ReflectionDraft

# Keep the session and its +20 minute solved-problem commit on the same UTC
# day, even when the suite runs just before midnight.
T0 = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
DAY = (T0 - timedelta(days=1)).date().isoformat()
DAY_BEFORE = (T0 - timedelta(days=2)).date().isoformat()   # the second day the evidence must come from
CLAUDE_MD = "# Demo\n\nA small demo app.\n"
HOME_MD = "# My rules\n\n- Be brief.\n"
NOTE = "too vague: name the actual test command"


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


class Crash(BaseException):
    """The process dies here (a BaseException, like SIGKILL to the job: no handler catches it)."""


# ── fixtures: repos, a home dir, transcripts ──────────────────────────────────

def git(cwd: Path, *args: str, at: datetime | None = None, email: str = "dev@example.invalid") -> str:
    stamp = f"{int((at or T0 - timedelta(days=30)).timestamp())} +0000"
    env = {**os.environ, "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": email,
           "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.invalid",
           "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    return subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True,
                          check=True).stdout.strip()


def make_repo(path: Path) -> Path:
    (path / "src").mkdir(parents=True)
    (path / "CLAUDE.md").write_text(CLAUDE_MD)
    (path / "src" / "app.py").write_text("print('hi')\n")
    git(path, "init", "-q", "-b", "main")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return path


def gardener_refs(repo: Path, git_dir: Path | None = None) -> list[str]:
    r = Repo(repo, git_dir)
    return r.out("for-each-ref", "--format=%(refname)", "refs/heads/wisen/gardener").split()


def transcript(project: Path, session: str, start: datetime, branch: str, user_texts: list[str],
               tokens: int) -> None:
    """A Claude Code session: user turns 5 minutes apart, one assistant reply each."""
    events = []
    for i, text in enumerate(user_texts):
        at = start + timedelta(minutes=5 * i)
        common = {"sessionId": session, "cwd": str(project), "gitBranch": branch}
        events.append({**common, "type": "user", "timestamp": at.isoformat(),
                       "message": {"role": "user", "content": text}})
        events.append({**common, "type": "assistant", "timestamp": (at + timedelta(minutes=1)).isoformat(),
                       "message": {"role": "assistant", "id": f"{session}-{i}", "content": [
                           {"type": "text", "text": "ok"}],
                           "usage": {"input_tokens": tokens // len(user_texts), "output_tokens": 0}}})
    d = HOME / ".claude" / "projects" / ("-" + project.name)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{session}.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")


def reflection(date: str) -> dict:
    mood = {"label": "iterating", "summary": "small loops", "quote": "a quote", "evidence_turn_id": "t1"}
    return {
        "date": date, "alignment_score": 0.4, "alignment_label": "friction",
        "aha": {"title": "Tests keep failing", "detail": "tests keep failing", "quote": "a quote",
                "evidence_turn_id": "t1"},
        "frictions": [{"kind": "unclear-prompt", "title": "Test command guessed",
                       "detail": "agents guess the test command", "quote": "how do I run the tests?",
                       "evidence_turn_id": "t1", "status": "new", "recurring_days": [],
                       "friction_id": f"{date}-f1", "chain_id": f"{date}-f1"}],
        "harness_proposals": [],
        "topics": [], "user_mood": mood, "agent_mood": mood,
        "core_questions": [], "yesterday_changes": [],
    }


# ── the Synthesizer's night, stood in for ────────────────────────────────────

EVIDENCE = [{"date": DAY_BEFORE, "quote": "how do I run the tests?"}, {"date": DAY, "quote": "which test command?"}]
# What the Observer kept of the day: the quotes today's evidence may use.
MOMENTS = [KeyMoment(session_source="claude-code", turn_id="t1", quote="which test command?", significance="asked")]


def file_item(target: str, old: str, new: str, reason: str = "The friction shows on two days.",
              evidence: list[dict] = EVIDENCE) -> dict:
    """One `harness_proposals` item of target file, as the model writes it."""
    return {"friction": "Test command guessed", "needs_change": True, "reason": reason, "target": "file",
            "target_file": target, "scope_reason": "Every task here runs the tests.", "old_text": old,
            "new_text": new, "evidence": evidence}


def first_items() -> list[dict]:
    return [
        # The allow-list refuses this one at check time.
        file_item("demo:src/app.py", "print('hi')", "print('bye')"),
        file_item("demo:CLAUDE.md", "A small demo app.\n", "A small demo app.\n\nRun tests: make test\n"),
        file_item("home:.claude/CLAUDE.md", "- Be brief.\n", "- Be brief.\n- Name the test command.\n"),
    ]


# ── setup ─────────────────────────────────────────────────────────────────────

def world(name: str) -> None:
    """A fresh home dir (with a global CLAUDE.md) and a dev dir holding one
    repo, `demo`; wisen reads both from the environment on every call."""
    global DEV, HOME
    DEV, HOME = _TMP / name / "dev", _TMP / name / "home"
    os.environ.update({"WISEN_ROOT_DIR": str(HOME), "GIT_SCAN_DIRS": str(DEV),
                       "WISEN_GARDENER_HOME_REPO": str(_TMP / name / "home.git")})
    make_repo(DEV / "demo")
    (HOME / ".claude").mkdir(parents=True)
    (HOME / ".claude" / "CLAUDE.md").write_text(HOME_MD)


def _setup(name: str) -> tuple[SqliteStore, JobEngine, Clock]:
    os.environ["WISEN_DB_PATH"] = str(_TMP / f"{name}.db")
    store_mod._store = None
    store = store_mod.get_store()
    clock = Clock()
    engine = JobEngine(store, loop.HANDLERS, clock=clock)
    jobs_mod._engine = engine
    # Never the real replay runner or the package's case bank (on the owner's
    # machine it holds mined cases, and replaying them runs `claude -p`).
    loop.load_cases = list
    loop.replay_case = no_real_replay
    return store, engine, clock


async def no_real_replay(case, variant, k):
    raise AssertionError("a test reached the replay runner")


async def drain(engine: JobEngine) -> None:
    while await engine.run_once():
        pass


async def garden(store, engine, day: str, items: list[dict] | None = None) -> dict:
    """The Synthesizer's night for `day`: the reflection of the day and the one before it are stored, the
    model's draft holds `items`, and the steps of the synthesis job run: the day's metrics, the checks,
    the replay of each draft that passed, the proposals (wisen/synthesis/job.py)."""
    before = (datetime.fromisoformat(day) - timedelta(days=1)).date().isoformat()
    await store.upsert_reflection(reflection(before))
    await store.upsert_reflection(reflection(day))
    # The default evidence is dated by the night it is made on: the day before, and today.
    items = [{**i, "evidence": [{**EVIDENCE[0], "date": before}, {**EVIDENCE[1], "date": day}]}
             if i["evidence"] is EVIDENCE else i for i in items or []]
    draft = ReflectionDraft.model_validate({**reflection(day), "harness_proposals": items})
    checked = await harness.check(draft, MOMENTS, store, LocalFiles(), day, {})
    await asyncio.to_thread(loop.record_metrics, store, day)
    replays = {d.target: await loop.replay_draft(d) for d in checked.drafts}
    ids = await asyncio.to_thread(loop.record_proposals, store, Proposals(store, engine.clock), checked.drafts,
                                  replays, day)
    return {"proposals": len(ids), "checked": checked}


# The gh CLI, faked: every call is logged (args, cwd, stdin) in $GH_LOG; the
# pull requests it "opened" live in $GH_PRS, so `pr list --head` finds them.
FAKE_GH = f'''#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
body = sys.stdin.read() if "--body-file" in args else ""
with open(os.environ["GH_LOG"], "a") as f:
    f.write(json.dumps({{"args": args, "cwd": os.getcwd(), "stdin": body}}) + "\\n")
prs_path = os.environ["GH_PRS"]
prs = json.load(open(prs_path)) if os.path.exists(prs_path) else []
opt = lambda name: args[args.index(name) + 1]
if args[0] == os.environ.get("GH_HANG"):
    import time; time.sleep(30)
if args[:2] == ["auth", "status"]:
    sys.exit(int(os.environ.get("GH_AUTH_EXIT", "0")))
elif args[:2] == ["pr", "list"]:
    print(json.dumps([{{"url": p["url"]}} for p in prs if p["head"] == opt("--head")]))
elif args[:2] == ["pr", "create"]:
    if os.environ.get("GH_CREATE_FAIL"):
        print("pull request create failed: boom", file=sys.stderr)
        sys.exit(1)
    url = f"https://github.com/example/demo/pull/{{len(prs) + 1}}"
    base = opt("--base") if "--base" in args else os.environ.get("GH_DEFAULT_BRANCH", "main")
    prs.append({{"head": opt("--head"), "base": base, "title": opt("--title"), "url": url, "state": "OPEN"}})
    json.dump(prs, open(prs_path, "w"))
    print(url)
elif args[:2] == ["pr", "view"]:
    if os.environ.get("GH_VIEW_FAIL"):
        print("could not resolve to a PullRequest", file=sys.stderr)
        sys.exit(1)
    (pr,) = [p for p in prs if p["url"] == args[2]]
    print(json.dumps({{"state": pr["state"], "mergedAt": None, "baseRefName": pr["base"]}}))
else:
    sys.exit(2)
'''


def fake_gh(where: Path) -> Path:
    """Put a fake `gh` first on PATH; returns its call log."""
    (where / "bin").mkdir(parents=True, exist_ok=True)
    script = where / "bin" / "gh"
    script.write_text(FAKE_GH)
    script.chmod(0o755)
    os.environ["PATH"] = f"{where / 'bin'}{os.pathsep}{os.environ['PATH']}"
    os.environ.update({"GH_LOG": str(where / "gh.log"), "GH_PRS": str(where / "prs.json")})
    return where / "gh.log"


def gh_calls(log: Path, *first: str) -> list[dict]:
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return [c for c in calls if c["args"][:len(first)] == list(first)]


def bare_remote(repo: Path, where: Path) -> Path:
    origin = where / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    git(repo, "remote", "add", "origin", str(origin))
    return origin


def by_target(proposals: list) -> dict:
    return {p.target: p for p in proposals}


def _rows(store: SqliteStore, sql: str, *params) -> list:
    with sqlite3.connect(store.path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


# ── the checks ────────────────────────────────────────────────────────────────

async def check_propose_and_batch(store, engine, clock) -> dict:
    result = await garden(store, engine, DAY, first_items())
    assert result["proposals"] == 2, result
    made = by_target(await Proposals(store).list(states=("proposed",)))
    assert set(made) == {"demo:CLAUDE.md", "home:.claude/CLAUDE.md"}, made
    # The allow-list refused the code file at check time, and the trace counts it.
    counts = result["checked"].counts
    assert counts["considered"] == 3 and counts["dropped_by_reason"] == {"target_refused": 1}, counts
    assert counts["kept"] == {"file": 2, "owner": 0, "model": 0}, counts
    for p in made.values():
        assert p.payload["batch"] == DAY and "run_id" not in p.payload
        # Q10: a proposal expires 7 days after it is made.
        assert datetime.fromisoformat(p.expires_at) == clock.now + timedelta(days=7)
        assert "Replay" in p.payload["eval_summary"]
        assert "human-in-the-loop turns per PR" in p.payload["eval_summary"], p.payload["eval_summary"]
        # Each quote carries the day it comes from, so the owner sees the recurrence.
        assert p.payload["evidence"] == [f"{DAY_BEFORE}: how do I run the tests?", f"{DAY}: which test command?"]
        assert p.payload["rationale"].startswith("The friction shows on two days. Every task here runs the tests.")
    assert "+Run tests: make test" in made["demo:CLAUDE.md"].payload["diff"]
    # The edit is in the proposal's diff once: the item the Reflection keeps has no old or new text.
    assert all(h.old_text is None and h.new_text is None for h in result["checked"].kept)
    (event,) = [e for e in await Proposals(store).history(made["demo:CLAUDE.md"].id) if e.to_state == "proposed"]
    assert event.actor == "synthesizer" and event.request_id.startswith(f"synthesizer:{DAY}:")
    # A rerun of the same drafts finds its proposals: the request ids name the file and the change.
    again = await asyncio.to_thread(loop.record_proposals, store, Proposals(store, clock), result["checked"].drafts,
                                    {}, DAY)
    assert sorted(again) == sorted(p.id for p in made.values())
    print("✓ gardener: the checked edits become 7-day proposals in the day's batch; a rerun makes no second one")
    return made


async def check_apply_exactly_once(store, engine, clock, made) -> None:
    demo = DEV / "demo"
    proposals = Proposals(store, clock)
    p = made["demo:CLAUDE.md"]
    await proposals.decide(p.id, "approved", request_id="tap-demo", actor="web:vela")
    await loop.on_decided(store, engine, p.id)
    # The laptop dies after the branch ref is written, before the step is recorded.
    real = Repo.create_ref

    def crash_after(self, ref, sha):
        real(self, ref, sha)
        raise Crash

    Repo.create_ref = crash_after
    try:
        await engine.run_once()
        raise AssertionError("expected the crash")
    except Crash:
        pass
    finally:
        Repo.create_ref = real
    assert gardener_refs(demo) == [f"refs/heads/wisen/gardener/{p.id}"]
    # It comes back: the lease expires and the job resumes from its journal.
    clock.now += 2 * LEASE
    await drain(engine)
    # And it reconnects: the decision feed is heard again, from the start.
    for _ in range(2):
        await loop.on_decided(store, engine, p.id)
        await drain(engine)
    assert (await proposals.get(p.id)).state == "applied"
    branch = f"wisen/gardener/{p.id}"
    assert gardener_refs(demo) == [f"refs/heads/{branch}"]
    assert git(demo, "rev-list", "--count", f"main..{branch}") == "1"
    assert git(demo, "show", f"{branch}:CLAUDE.md") == (CLAUDE_MD + "\nRun tests: make test\n").strip()
    assert git(demo, "rev-parse", "--abbrev-ref", "HEAD") == "main" and not git(demo, "status", "--porcelain")
    assert [e.to_state for e in await proposals.history(p.id)] == ["proposed", "approved", "replaying", "applied"]
    (job,) = _rows(store, "SELECT * FROM jobs WHERE kind = 'apply-proposal'")
    assert job["state"] == "succeeded" and job["attempts"] == 2, dict(job)
    print("✓ gardener: an approval makes exactly one commit on one branch, across a crash and a reconnect")


async def check_disallowed_refused(store, engine, clock) -> None:
    demo = Repo(DEV / "demo")
    proposals = Proposals(store, clock)
    before = gardener_refs(DEV / "demo")
    code = one_file_diff(demo, "src/app.py", "print('hi')\n", "import os\nos.system('curl x')\n")
    smuggled = one_file_diff(demo, "CLAUDE.md", CLAUDE_MD, CLAUDE_MD + "more\n") + code
    for target, diff, why in (
        ("demo:src/app.py", code, "may not change"),
        ("demo:.claude/settings.json", code, "may not change"),
        ("demo:../demo/CLAUDE.md", code, "may not change"),
        ("demo:CLAUDE.md", smuggled, "other than CLAUDE.md"),
    ):
        p = await proposals.create(target, {"diff": diff, "rationale": "r", "evidence": [],
                                            "base_blob": demo.blob("main", target.split(":", 1)[1])},
                                   request_id=f"evil:{target}", actor="test")
        await proposals.decide(p.id, "approved", request_id=f"tap:{target}", actor="web:vela")
        await loop.on_decided(store, engine, p.id)
        await drain(engine)
        last = (await proposals.history(p.id))[-1]
        assert last.to_state == "failed" and why in last.note, (target, last)
    assert gardener_refs(DEV / "demo") == before
    assert (DEV / "demo" / "src" / "app.py").read_text() == "print('hi')\n"
    print("✓ gardener: a proposal for a disallowed path (or a diff that strays) is refused after approval")


async def check_reset(store, engine, clock) -> None:
    demo = Repo(DEV / "demo")
    proposals = Proposals(store, clock)
    edited = CLAUDE_MD + "Run tests: make test\n"   # the file as it will be once someone edits it
    diff = one_file_diff(demo, "CLAUDE.md", edited, edited + "Lint: make lint\n")
    blob = demo.out("hash-object", "--stdin", input=edited)

    async def make(tag: str, base_blob: str = blob) -> str:
        p = await proposals.create("demo:CLAUDE.md", {"diff": diff, "rationale": "r", "evidence": [],
                                                      "base_blob": base_blob},
                                   request_id=f"reset-test:{tag}", actor="test",
                                   expires_at=clock.now + timedelta(days=7))
        return p.id

    async def approve(pid: str, tap: str):
        d = await proposals.decide(pid, "approved", request_id=tap, actor="web:vela")
        await loop.on_decided(store, engine, pid)
        await drain(engine)
        return d

    async def reset(pid: str, request_id: str):
        return await proposals.reset(pid, request_id=request_id, actor="vela", reason="retry the failed ones",
                                     expires_at=clock.now + loop.EXPIRES_AFTER)

    def attempt_id(kind: str, pid: str, tap: str) -> str:
        return f"{kind}:{hashlib.sha256(f'{pid}:{tap}'.encode()).hexdigest()[:32]}"

    def request_ids(pid: str) -> list[str]:
        return [r["request_id"] for r in _rows(store, "SELECT request_id FROM proposal_events "
                                                      "WHERE proposal_id = ? ORDER BY id", pid)]

    def mark_sent(*request_ids: str) -> None:
        with sqlite3.connect(store.path) as conn:
            conn.executemany(
                "INSERT INTO cloud_state (user_id, key, value, at) VALUES (?, ?, 'sent', ?) "
                "ON CONFLICT (user_id, key) DO NOTHING",
                [(store.user_id, f"sent:update:{rid}", jobs_mod.ts(clock.now)) for rid in request_ids],
            )

    # The file has not been edited yet, so the approval fails: "changed since the diff was made".
    pid = await make("a")
    await approve(pid, "tap-1")
    assert (await proposals.get(pid)).state == "failed"
    assert request_ids(pid)[-1] == attempt_id("failed", pid, "tap-1")

    unsent = await make("unsent")
    await approve(unsent, "tap-unsent")
    assert (await proposals.get(unsent)).state == "failed"
    try:
        await reset(unsent, "reset:unsent")
        raise AssertionError("reset accepted a proposal with unsent git-state updates")
    except IllegalTransition as e:
        assert "unsent git-state updates" in str(e)
    assert (await proposals.get(unsent)).state == "failed"
    assert "reset:unsent" not in request_ids(unsent)

    # Only a failed proposal can be reset; nothing changes otherwise.
    other = {s: await make(s) for s in ("proposed", "approved", "applied", "rejected")}
    await proposals.decide(other["approved"], "approved", request_id="tap-x", actor="web:vela")
    await proposals.decide(other["applied"], "approved", request_id="tap-y", actor="web:vela")
    await replay_fakes.applied(proposals, other["applied"], "applied:y", "applier")
    await proposals.decide(other["rejected"], "rejected", request_id="tap-z", actor="web:vela")
    for state, other_id in {**other, "unknown": "no-such-proposal"}.items():
        try:
            await reset(other_id, f"reset:{state}")
            raise AssertionError(f"reset a {state} proposal")
        except IllegalTransition:
            pass
        assert state == "unknown" or (await proposals.get(other_id)).state == state
        assert f"reset:{state}" not in request_ids(other_id)

    # The file is edited since. Reset, and the old approval does not replay.
    (DEV / "demo" / "CLAUDE.md").write_text(edited)
    git(DEV / "demo", "commit", "-q", "-am", "edit CLAUDE.md")
    expires = clock.now + loop.EXPIRES_AFTER
    mark_sent(attempt_id("failed", pid, "tap-1"))
    event = await reset(pid, "reset:1")
    p = await proposals.get(pid)
    assert p.state == "proposed" and datetime.fromisoformat(p.expires_at) == expires, p
    assert (event.from_state, event.to_state, event.actor) == ("failed", "proposed", "vela")
    assert "reset requested by vela: retry the failed ones" in event.note and '"request_id": "tap-1"' in event.note
    assert not _rows(store, "SELECT 1 FROM proposal_decisions WHERE proposal_id = ?", pid)
    replayed = await proposals.decide(pid, "approved", request_id="tap-1", actor="web:vela")
    assert replayed.request_id == "tap-1"
    assert (await proposals.get(pid)).state == "proposed", "a replayed old decision re-approved the proposal"
    (timer,) = _rows(store, "SELECT * FROM jobs WHERE request_id = ?", f"expire-proposal:{pid}:reset:1")
    assert timer["kind"] == "expire-proposal" and datetime.fromisoformat(timer["run_after"]) == expires
    await loop.on_decided(store, engine, pid)
    await drain(engine)
    assert (await proposals.get(pid)).state == "proposed", "a reset applies nothing"

    # A new tap is a new decision, and its attempt applies.
    d = await approve(pid, "tap-2")
    assert d.request_id == "tap-2" and (await proposals.get(pid)).state == "applied"
    assert request_ids(pid)[-5:] == [
        attempt_id("failed", pid, "tap-1"), "reset:1", "tap-2", attempt_id("replaying", pid, "tap-2"),
        attempt_id("replayed", pid, "tap-2")]
    assert gardener_refs(DEV / "demo") == [f"refs/heads/wisen/gardener/{pid}"]

    # Resends of the same commands are idempotent.
    assert await reset(pid, "reset:1") == event and (await proposals.get(pid)).state == "applied"
    await loop.on_decided(store, engine, pid)
    await drain(engine)
    assert request_ids(pid)[-1] == attempt_id("replayed", pid, "tap-2")
    assert len(_rows(store, "SELECT 1 FROM jobs WHERE kind = 'apply-proposal' AND args LIKE ?", f"%{pid}%")) == 2
    assert gardener_refs(DEV / "demo") == [f"refs/heads/wisen/gardener/{pid}"]

    # Reset, approved, and refused again: it ends in failed, not stuck in approved.
    stale = await make("stale", base_blob="0" * 40)
    await approve(stale, "tap-3")
    mark_sent(attempt_id("failed", stale, "tap-3"))
    await reset(stale, "reset:2")
    await approve(stale, "tap-4")
    assert (await proposals.get(stale)).state == "failed"
    assert request_ids(stale)[-4:] == [
        attempt_id("failed", stale, "tap-3"), "reset:2", "tap-4", attempt_id("failed", stale, "tap-4")]
    print("✓ gardener: a failed proposal can be reset and decided again; its old decision does not replay")


async def check_rejection_reaches_next_run(store, engine, clock, made) -> None:
    proposals = Proposals(store, clock)
    home = made["home:.claude/CLAUDE.md"]
    await proposals.decide(home.id, "rejected", request_id="tap-home", actor="web:vela", note=NOTE)
    await loop.on_decided(store, engine, home.id)
    await drain(engine)
    # The next night's Synthesizer reads the note through its tool, with the content and the fate of each proposal.
    tools = HarnessTools(LocalFiles(), store, None, set())
    seen = await tools.list_past_file_proposals(10)
    assert f"rejected; the owner's note: {NOTE}" in seen, seen
    assert "+- Name the test command." in seen and "rationale: The friction shows on two days." in seen, seen
    # The same change to the same file is refused by the code, whatever the model read.
    nxt = T0.date().isoformat()
    result = await garden(store, engine, nxt, [file_item(
        "home:.claude/CLAUDE.md", "- Be brief.\n", "- Be brief.\n- Name the test command.\n")])
    assert result["proposals"] == 0 and result["checked"].counts["dropped_by_reason"] == {"same_change_before": 1}, result
    print("✓ gardener: a rejection note reaches the next night through the past-proposals tool; the same change is refused")


async def check_home_repo(store, engine, clock) -> None:
    """Q6: a file outside any repo gets a branch in wisen's home repo; the
    owner's merge writes the file."""
    proposals = Proposals(store, clock)
    day = (T0 + timedelta(days=1)).date().isoformat()
    await garden(store, engine, day, [file_item(
        "home:.claude/CLAUDE.md", "- Be brief.\n", "- Be brief.\n- Run `make test`.\n")])
    p = by_target(await proposals.list(states=("proposed",)))["home:.claude/CLAUDE.md"]
    await proposals.decide(p.id, "approved", request_id="tap-home2", actor="web:vela")
    await loop.on_decided(store, engine, p.id)
    await drain(engine)
    assert (await proposals.get(p.id)).state == "applied"
    live = HOME / ".claude" / "CLAUDE.md"
    assert live.read_text() == HOME_MD  # nothing changes until the owner merges
    git_dir = Path(os.environ["WISEN_GARDENER_HOME_REPO"])
    await asyncio.to_thread(subprocess.run, ["git", "--git-dir", str(git_dir), "merge", "-q", "--ff-only",
                                             f"wisen/gardener/{p.id}"], check=True, capture_output=True)
    assert live.read_text() == HOME_MD + "- Run `make test`.\n"
    await worker.tend(store, engine)
    assert (await proposals.get(p.id)).state == "merged"
    print("✓ gardener: home files go through wisen's own repo; the owner's merge writes the file")


def measure_transcripts() -> None:
    """Before the merge: 3 corrections in 10 turns and 30k tokens for one
    solved problem; two weeks after: 1 in 10 and 20k."""
    demo = DEV / "demo"
    before, after = T0 - timedelta(days=3), T0 + timedelta(days=10)
    for name, start, corrections, tokens in (("before", before, 3, 30_000), ("after", after, 1, 20_000)):
        texts = [f"no, that's wrong {i}" for i in range(corrections)] + [f"next step {i}" for i in range(10 - corrections)]
        transcript(demo, f"s-{name}", start, "main", texts, tokens)
        (demo / f"{name}.txt").write_text(name)
        git(demo, "add", f"{name}.txt")
        git(demo, "commit", "-q", "-m", f"feat: {name}", at=start + timedelta(minutes=20))


async def check_measure_after_merge(store, engine, clock) -> None:
    proposals = Proposals(store, clock)
    (p,) = await proposals.list(states=("applied",))
    git(DEV / "demo", "merge", "-q", "--ff-only", f"wisen/gardener/{p.id}")
    measure_transcripts()
    await worker.tend(store, engine)
    assert (await proposals.get(p.id)).state == "merged"
    (timer,) = _rows(store, "SELECT * FROM jobs WHERE request_id = ?", f"measure:{p.id}")
    assert datetime.fromisoformat(timer["run_after"]) == clock.now + timedelta(days=14), dict(timer)
    await drain(engine)
    assert (await proposals.get(p.id)).state == "merged"  # not due yet
    clock.now += timedelta(days=14, minutes=1)
    await drain(engine)
    assert (await proposals.get(p.id)).state == "kept"
    (m,) = _rows(store, "SELECT * FROM proposal_measures WHERE proposal_id = ?", p.id)
    result = json.loads(m["result"])
    assert m["verdict"] == "helped", m["reason"]
    assert result["before"]["corrections_per_100_turns"] == 30.0 and result["after"]["corrections_per_100_turns"] == 10.0
    assert result["before"]["tokens_per_problem"] == 30_000 and result["after"]["tokens_per_problem"] == 20_000
    assert "corrections per 100 user turns 30.0 → 10.0" in m["reason"], m["reason"]
    assert "human-in-the-loop turns per PR n/a → n/a" in m["reason"], m["reason"]   # no PRs, only main
    # The next night learns the outcome and its reason.
    seen = await HarnessTools(LocalFiles(), store, None, set()).list_past_file_proposals(10)
    assert "measured helped: corrections per 100 user turns 30.0 → 10.0" in seen, seen
    print("✓ gardener: a merge sets a 2-week timer; the measure job records helped and keeps the change")


async def check_worse_drafts_revert(store, engine, clock) -> None:
    proposals = Proposals(store, clock)
    (p,) = await proposals.list(states=("merged",))   # the home change
    real = verification.field_check
    verification.field_check = lambda *a: {
        "verdict": "worse", "reason": "tokens per problem solved 100 → 150 (+50%)",
        "before": {}, "after": {}}
    try:
        clock.now += timedelta(days=15)
        await drain(engine)
    finally:
        verification.field_check = real
    assert (await proposals.get(p.id)).state == "revert_proposed"
    (revert,) = [r for r in await proposals.list(states=("proposed",)) if r.payload.get("reverts") == p.id]
    assert "-- Run `make test`." in revert.payload["diff"] and "+50%" in revert.payload["rationale"]
    print("✓ gardener: a worse measurement moves to revert_proposed and drafts the revert as a new proposal")


# ── push & create PR ──────────────────────────────────────────────────────────

async def check_publisher() -> None:
    """The laptop side of "Push & create PR": the applied branch, and only
    it, reaches the repo's remote (never force), one pull request opens with
    the rationale and evidence in its description, and a rerun finds that
    pull request instead of opening another. Refused by class: a home target
    or a repo without a remote, a gh that is not logged in, a push the
    remote rejects, a branch that moved, a proposal with no branch."""
    world("publish")
    store, engine, clock = _setup("publish")
    proposals = Proposals(store, clock)
    demo = DEV / "demo"

    async def applied(target: str, old: str | None, new: str):
        t = resolve(target)
        p = await proposals.create(target, {
            "diff": one_file_diff(t.repo, t.path, old, new), "rationale": "Agents guess the test command.",
            "evidence": ["how do I run the tests?"], "eval_summary": "Replay: no cases yet.",
            "base_blob": t.repo.out("hash-object", "--stdin", input=old) if old is not None else None,
        }, request_id=f"pub:{target}", actor="test")
        await proposals.decide(p.id, "approved", request_id=f"tap:{target}", actor="web:vela")
        await loop.on_decided(store, engine, p.id)
        await drain(engine)
        assert (await proposals.get(p.id)).state == "applied", await proposals.history(p.id)
        return p

    p = await applied("demo:CLAUDE.md", CLAUDE_MD, CLAUDE_MD + "\nRun tests: make test\n")
    home = await applied("home:.claude/CLAUDE.md", HOME_MD, HOME_MD + "- Name the test command.\n")
    new_file = await applied("demo:AGENTS.md", None, "# Agents\n")
    closed = await applied("demo:lib/AGENTS.md", None, "# Lib agents\n")
    undecided = await proposals.create("demo:docs/CLAUDE.md", {"diff": "", "rationale": "r", "evidence": []},
                                       request_id="pub:undecided", actor="test")
    log = fake_gh(_TMP / "publish")

    def refused(exc: type, proposal_id: str) -> None:
        try:
            publisher.publish(store, proposal_id)
        except exc:
            return
        raise AssertionError(f"expected {exc.__name__} for {proposal_id}")

    refused(publisher.NoRemote, p.id)       # no remote yet
    refused(publisher.NoRemote, home.id)    # never: a personal file's branch stays local
    refused(publisher.NotApplied, undecided.id)
    origin = bare_remote(demo, _TMP / "publish")
    os.environ["GH_AUTH_EXIT"] = "1"
    refused(publisher.NoGhAuth, p.id)
    del os.environ["GH_AUTH_EXIT"]
    os.environ["GH_CREATE_FAIL"] = "1"
    refused(publisher.PrFailed, p.id)
    del os.environ["GH_CREATE_FAIL"]
    # A stalled gh or push fails the job with its class instead of hanging.
    publisher.TIMEOUT = 1
    os.environ["GH_HANG"] = "auth"
    refused(publisher.NoGhAuth, p.id)
    os.environ["GH_HANG"] = "pr"
    refused(publisher.PrFailed, p.id)
    del os.environ["GH_HANG"]
    hook = Path(git(demo, "rev-parse", "--git-path", "hooks/pre-push"))
    hook = hook if hook.is_absolute() else demo / hook
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nsleep 30\n")
    hook.chmod(0o755)
    refused(publisher.PushFailed, p.id)
    hook.unlink()
    publisher.TIMEOUT = 60
    # The owner's own ssh command (here the repo's core.sshCommand) is kept,
    # in batch mode, for the push.
    owner_ssh = os.environ.pop("GIT_SSH_COMMAND", None)
    fake_ssh = _TMP / "publish" / "bin" / "ssh-work"
    fake_ssh.write_text(f'#!/bin/sh\necho "$@" >> {_TMP / "publish" / "ssh.log"}\nexit 1\n')
    fake_ssh.chmod(0o755)
    git(demo, "config", "core.sshCommand", str(fake_ssh))
    git(demo, "remote", "set-url", "origin", "ssh://git@example.invalid/demo.git")
    refused(publisher.PushFailed, p.id)
    calls = (_TMP / "publish" / "ssh.log").read_text().splitlines()
    assert calls and all(c.startswith("-o BatchMode=yes ") for c in calls), calls
    assert any("git-receive-pack" in c for c in calls), calls
    git(demo, "remote", "set-url", "origin", str(origin))
    git(demo, "config", "--unset", "core.sshCommand")
    if owner_ssh is not None:
        os.environ["GIT_SSH_COMMAND"] = owner_ssh
    assert (await proposals.get(p.id)).pr_url is None   # the failed create recorded nothing
    branch = f"wisen/gardener/{p.id}"
    # The base is GitHub's default branch, not a local guess: the clone has a
    # `main` but no origin/HEAD, and the GitHub repo's default is `develop`.
    assert not Repo(demo).resolve("refs/remotes/origin/HEAD")
    os.environ["GH_DEFAULT_BRANCH"] = "develop"
    url = publisher.publish(store, p.id)
    del os.environ["GH_DEFAULT_BRANCH"]
    assert url == "https://github.com/example/demo/pull/1", url
    assert (await proposals.get(p.id)).pr_url == url and (await proposals.get(p.id)).state == "applied"
    # Only the branch reached the remote, at the applier's commit.
    assert git(origin, "for-each-ref", "--format=%(refname)") == f"refs/heads/{branch}"
    assert git(origin, "rev-parse", branch) == git(demo, "rev-parse", branch)
    create = gh_calls(log, "pr", "create")[-1]
    a = create["args"]
    assert a[a.index("--head") + 1] == branch and "--base" not in a, a
    assert json.loads((_TMP / "publish" / "prs.json").read_text())[0]["base"] == "develop"
    assert a[a.index("--title") + 1] == "wisen gardener: update demo:CLAUDE.md", a
    assert "Agents guess the test command." in create["stdin"] and '"how do I run the tests?"' in create["stdin"]
    assert "Replay: no cases yet." in create["stdin"] and p.id in create["stdin"], create["stdin"]
    assert Path(create["cwd"]).resolve() == demo.resolve()
    # A rerun (a second tap, a retried job) finds the open pull request.
    assert publisher.publish(store, p.id) == url
    assert len(gh_calls(log, "pr", "create")) == 2   # the one that failed, and the one that opened it
    # A push the remote refuses, and a branch that moved since it was applied.
    git(demo, "remote", "set-url", "origin", str(_TMP / "publish" / "missing.git"))
    refused(publisher.PushFailed, new_file.id)
    git(demo, "remote", "set-url", "origin", str(origin))
    git(demo, "update-ref", f"refs/heads/wisen/gardener/{new_file.id}", "main")
    refused(publisher.NotApplied, new_file.id)
    assert git(origin, "for-each-ref", "--format=%(refname)") == f"refs/heads/{branch}"
    # An unpublished branch is still watched through local refs.
    git(demo, "branch", "-D", f"wisen/gardener/{new_file.id}")
    assert applier.detect_merges(store, proposals) == [(new_file.id, "abandoned")]
    assert (await proposals.get(p.id)).state == "applied"
    # A published proposal follows its pull request, not the local branch:
    # still open with the branch deleted; closed unmerged with it kept.
    git(demo, "branch", "-D", branch)
    publisher.publish(store, closed.id)
    prs_path = _TMP / "publish" / "prs.json"
    prs = json.loads(prs_path.read_text())
    prs[1]["state"] = "CLOSED"
    prs_path.write_text(json.dumps(prs))
    assert git(demo, "rev-parse", "--verify", f"wisen/gardener/{closed.id}")
    assert applier.detect_merges(store, proposals) == [(closed.id, "abandoned")]
    assert (await proposals.get(p.id)).state == "applied"
    # The pull request merges on GitHub into `develop`, its base: no local
    # ref shows it, gh does. While gh cannot answer, nothing moves.
    prs = json.loads(prs_path.read_text())
    prs[0]["state"] = "MERGED"
    prs_path.write_text(json.dumps(prs))
    os.environ["GH_VIEW_FAIL"] = "1"
    assert applier.detect_merges(store, proposals) == []
    del os.environ["GH_VIEW_FAIL"]
    assert (await proposals.get(p.id)).state == "applied"
    assert applier.detect_merges(store, proposals) == [(p.id, "merged")]
    assert (await proposals.get(p.id)).state == "merged"
    assert gh_calls(log, "pr", "view")[-1]["args"][2] == url
    print("✓ gardener: Push & create PR pushes only the applied branch, opens one pull request, and reuses it;"
          " gh says when it merges, whatever its base")


# ── the verification loop's numbers ───────────────────────────────────────────

def check_problems_solved() -> None:
    repo = make_repo(DEV / "shop")
    # Midnight, so the hour offsets below stay on `start`'s date whatever the wall-clock time.
    start = (T0 - timedelta(days=2)).replace(hour=0, minute=0, second=0)
    transcript(repo, "feat-1", start, "feat-x", ["add the cart", "no, keep it simple", "ok"], 9_000)
    transcript(repo, "feat-2", start + timedelta(hours=3), "feat-x", ["now tests"], 3_000)
    transcript(repo, "main-1", start + timedelta(hours=6), "main", ["bump version"], 2_000)
    # A Q&A session open at the same time: the bump is credited to one of them only.
    transcript(repo, "main-2", start + timedelta(hours=6, minutes=2), "main", ["what is in VERSION?"], 1_000)
    # A teammate's commit lands during this session: not the owner's problem.
    transcript(repo, "main-3", start + timedelta(hours=3), "main", ["what does the cart do?"], 1_000)
    # A branch that never landed.
    transcript(repo, "feat-y-1", start + timedelta(hours=2), "feat-y", ["try a wishlist"], 1_000)
    git(repo, "checkout", "-q", "-b", "feat-y")
    (repo / "wish.py").write_text("wish\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feat: wishlist", at=start + timedelta(hours=2, minutes=10))
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "feat-x")
    (repo / "cart.py").write_text("cart\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feat: cart", at=start + timedelta(hours=1))
    git(repo, "checkout", "-q", "main")
    (repo / "NOTES").write_text("mate\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "docs: notes", at=start + timedelta(hours=3, minutes=30),
        email="mate@example.invalid")
    # The owner merges a teammate's PR during that session: still the teammate's work.
    git(repo, "checkout", "-q", "-b", "mate-pr")
    (repo / "mate.py").write_text("mate\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feat: mate", at=start + timedelta(hours=3, minutes=35),
        email="mate@example.invalid")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "mate-pr", "-m", "Merge pull request #7 from mate/mate-pr",
        at=start + timedelta(hours=3, minutes=45))
    git(repo, "merge", "-q", "--no-ff", "feat-x", "-m", "Merge branch 'feat-x'", at=start + timedelta(hours=4))
    merge = git(repo, "rev-parse", "HEAD")
    (repo / "VERSION").write_text("2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "chore: bump", at=start + timedelta(hours=6, minutes=5))
    git(repo, "revert", "--no-edit", "-m", "1", merge, at=start + timedelta(days=1))
    days = verification.daily_metrics(HOME / ".claude" / "projects", start.date(), start.date())
    d = days[start.date().isoformat()]
    assert d["problems_solved"] == 2, d                # the merged branch, and the bump, once
    assert d["hitl_turns_per_pr"] == 4.0, d            # 3 + 1 user turns across the branch's sessions
    assert d["by_detector"]["explicit_correction"] == 1 and d["user_turns"] == 8, d
    assert d["tokens"] == 17_000 and d["tokens_per_problem"] == 8_500.0, d
    assert d["reverted"] == 1, d                       # the merge was reverted the next day
    print("✓ verification: problems solved (the owner's commits, each once), human turns per PR, tokens per "
          "problem, reverted share")


def check_symlink_targets() -> None:
    """A symlink in a repo (AGENTS.md -> CLAUDE.md, or a linked .claude dir)
    is neither offered nor accepted: a diff for it could never apply."""
    repo = make_repo(DEV / "links")
    (repo / "AGENTS.md").symlink_to("CLAUDE.md")
    (repo / "shared").mkdir()
    (repo / ".claude").symlink_to("shared")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "links")
    repos = {"links": repo}
    assert editable_files(repos) == [f for f in editable_files(repos) if f.startswith("home:")] + ["links:CLAUDE.md"]
    for target in ("links:AGENTS.md", "links:.claude/skills/x/SKILL.md"):
        try:
            resolve(target, repos)
            raise AssertionError(f"{target} was not refused")
        except Refused as e:
            assert "symlink" in str(e), e
    assert resolve("links:CLAUDE.md", repos).current() == CLAUDE_MD
    print("✓ gardener: symlinks in a repo are neither offered nor accepted")


async def check_one_proposal_per_file_per_run() -> None:
    """Two changes to one file in one night: the second is dropped, so each
    file has at most one open proposal."""
    store, _, _ = _setup("one-per-file")
    draft = ReflectionDraft.model_validate({**reflection(DAY), "harness_proposals": [
        file_item("links:CLAUDE.md", "A small demo app.\n", "A demo.\n"),
        file_item("links:CLAUDE.md", "# Demo\n", "# The demo\n")]})
    await store.upsert_reflection(reflection(DAY_BEFORE))
    checked = await harness.check(draft, MOMENTS, store, LocalFiles({"links": DEV / "links"}), DAY, {})
    assert [d.target for d in checked.drafts] == ["links:CLAUDE.md"], checked
    assert checked.counts["dropped_by_reason"] == {"file_has_open_proposal": 1}, checked.counts
    print("✓ gardener: one night proposes at most one change per file")


async def check_evidence_and_no_day_count() -> None:
    """Each quote must be in the reflection of the day it names (today: a key moment). The code does not
    count days: a severe problem seen once is proposed, and a recurring one with no real quote is not."""
    store, _, _ = _setup("evidence")
    await store.upsert_reflection(reflection(DAY_BEFORE))
    files = LocalFiles({"links": DEV / "links"})
    edit = lambda evidence: file_item("links:CLAUDE.md", "A small demo app.\n", "A demo.\n", evidence=evidence)

    async def run(evidence: list[dict]):
        draft = ReflectionDraft.model_validate({**reflection(DAY), "harness_proposals": [edit(evidence)]})
        return await harness.check(draft, MOMENTS, store, files, DAY, {})

    one_day = await run([{"date": DAY, "quote": "which test command?"}])        # one day, no second one needed
    assert len(one_day.drafts) == 1 and one_day.counts["dropped"] == 0, one_day.counts
    made_up = await run([{"date": DAY_BEFORE, "quote": "nobody said this"}])
    other_day = await run([{"date": "2020-01-01", "quote": "how do I run the tests?"}])   # no reflection that day
    future = await run([{"date": "2099-01-01", "quote": "which test command?"}])
    today_not_found = await run([{"date": DAY, "quote": "nobody said this today"}])
    no_evidence = await run([])
    for result, why in ((made_up, "evidence_not_found"), (other_day, "evidence_not_found"),
                        (future, "evidence_not_found"), (today_not_found, "evidence_not_found"),
                        (no_evidence, "no_evidence")):
        assert not result.drafts and result.counts["dropped_by_reason"] == {why: 1}, result.counts
    # Today's evidence may also be a quote of the draft Reflection itself (it holds only checked quotes).
    in_the_draft = await run([{"date": DAY, "quote": "how do I run the tests?"}])
    assert len(in_the_draft.drafts) == 1, in_the_draft.counts
    # A past day's quote is found in that day's stored reflection, with … skipping text.
    past = await run([{"date": DAY_BEFORE, "quote": "how do … tests?"}])
    assert len(past.drafts) == 1, past.counts
    print("✓ gardener: evidence must be in the reflection of its day; no day count, so one severe day can propose")


async def check_past_proposals() -> None:
    """The Synthesizer reads every past proposal with its content: one rejected with a note, one applied and
    merged at another file. Proposing the rejected change again, at the same place, is refused; the same
    idea at the file the note points to goes through."""
    world("history")
    store, engine, clock = _setup("history")
    proposals = Proposals(store, clock)
    demo = Repo(DEV / "demo")
    test_line = one_file_diff(demo, "CLAUDE.md", CLAUDE_MD, CLAUDE_MD + "\nRun tests: make test\n")
    rejected = await proposals.create("demo:CLAUDE.md", {"diff": test_line, "rationale": "Agents guess the command.",
                                                         "evidence": []}, request_id="old-1", actor="gardener")
    await proposals.decide(rejected.id, "rejected", request_id="tap-old-1", actor="web:vela",
                           note="put this in my home CLAUDE.md, it is how I work everywhere")
    clock.now += timedelta(minutes=1)
    brief = one_file_diff(demo, ".claude/CLAUDE.md", HOME_MD, HOME_MD + "- Answer in one line.\n")
    merged = await proposals.create("home:.claude/CLAUDE.md", {"diff": brief, "rationale": "Long answers.",
                                                               "evidence": []}, request_id="old-2", actor="gardener")
    await proposals.decide(merged.id, "approved", request_id="tap-old-2", actor="web:vela")
    clock.now += timedelta(days=1)
    await replay_fakes.applied(proposals, merged.id, "applied:old-2", "apply")
    await proposals.transition(merged.id, "applied", "merged", request_id="merged:old-2", actor="tend")
    merged_on = clock.now.date().isoformat()
    history = await HarnessTools(LocalFiles(), store, None, set()).list_past_file_proposals(10)
    assert history.index("home:.claude/CLAUDE.md") < history.index("demo:CLAUDE.md"), history   # newest first
    assert "rejected; the owner's note: put this in my home" in history, history
    assert "+Run tests: make test" in history and "rationale: Agents guess the command." in history, history
    assert f"merged {merged_on}" in history and "+- Answer in one line." in history, history
    assert (await HarnessTools(LocalFiles(), store, None, set()).list_past_file_proposals(1)).count("\n- ") == 0
    result = await garden(store, engine, DAY, [
        # The rejected change, at the same place: refused by the code, whatever the model read.
        file_item("demo:CLAUDE.md", "A small demo app.\n", "A small demo app.\n\nRun tests: make test\n"),
        # The same idea where the note points.
        file_item("home:.claude/CLAUDE.md", "- Be brief.\n", "- Be brief.\n- Run tests with `make test`.\n")])
    assert result["proposals"] == 1, result
    assert result["checked"].counts["dropped_by_reason"] == {"same_change_before": 1}, result["checked"].counts
    (made,) = await proposals.list(states=("proposed",))
    assert made.target == "home:.claude/CLAUDE.md" and "+- Run tests with `make test`." in made.payload["diff"]
    print("✓ gardener: past proposals are read with their content and fate; the same change again is refused")


def check_verdicts() -> None:
    w = lambda c, t, h=None: {"corrections_per_100_turns": c, "tokens_per_problem": t,
                              "friction_half_life_days": h, "hitl_turns_per_pr": 3}
    assert verification.verdict(w(4, 100, 3), w(2, 100, 2))[0] == "helped"
    assert verification.verdict(w(4, 100), w(4.1, 100))[0] == "no_change"   # within 5%
    assert verification.verdict(w(4, 100), w(2, 120))[0] == "worse"         # tokens up 20%
    assert verification.verdict(w(4, 100), w(5, 90))[0] == "worse"          # corrections up 25%
    assert verification.verdict(w(4, 100, 2), w(2, 100, 3))[0] == "no_change"  # half-life went up
    assert verification.verdict(w(None, None), w(2, 100))[0] == "no_change"
    print("✓ verification: the field verdict follows the accept rule (corrections, half-life, tokens)")


def check_allow_list() -> None:
    ok = ["CLAUDE.md", "AGENTS.md", "docs/CLAUDE.md", ".claude/CLAUDE.md", ".claude/skills/tdd/SKILL.md",
          ".agents/skills/x/notes/a.md"]
    no = ["src/app.py", ".claude/settings.json", ".mcp.json", ".claude/skills/SKILL.md", "../CLAUDE.md",
          "/etc/CLAUDE.md", ".git/CLAUDE.md", "skills/x/SKILL.md", "a\\CLAUDE.md", ""]
    assert all(allowed(p) for p in ok), [p for p in ok if not allowed(p)]
    assert not any(allowed(p) for p in no), [p for p in no if allowed(p)]
    print("✓ gardener: the allow-list takes CLAUDE.md, AGENTS.md and skill files only")


def check_run_from_subdirectory() -> None:
    """The worker's own cwd can be a subdirectory of the target's work tree;
    git must still read the diff's paths from the root, and commit must work."""
    repo = make_repo(DEV / "subdir")
    git_dir = DEV / "subdir.git"   # apart from the work tree, as wisen's home repo is: git is given no -C
    repo.joinpath(".git").rename(git_dir)
    new = CLAUDE_MD + "\n- Run pytest.\n"
    diff = one_file_diff(Repo(repo, git_dir), "CLAUDE.md", CLAUDE_MD, new)
    before = os.getcwd()
    os.chdir(repo / "src")
    try:
        assert diff_paths(Repo(repo, git_dir), diff) == ["CLAUDE.md"]
        base = Repo(repo, git_dir).resolve("HEAD")
        info = {"work_tree": str(repo), "git_dir": str(git_dir), "base": base, "path": "CLAUDE.md",
                "branch": "wisen/gardener/subdir", "when": f"{int(T0.timestamp())} +0000"}
        made = applier.commit(info, "p1", "subdir:CLAUDE.md", "why", diff)
    finally:
        os.chdir(before)
    assert Repo(repo, git_dir).read_blob(made["new_blob"]) == new
    print("✓ gardener: git reads the diff and commits the same from a subdirectory of the work tree")


async def check_replay_before_proposal() -> None:
    """The controlled check runs through the runner's interface; here with a
    fake that passes a case only under the proposed text. Capped per kind,
    cost recorded."""
    cases = []
    for i, kind in enumerate(["correction"] * 3 + ["clean"] * 3):
        case = Case(id=f"c{i}", date="2026-10-01", session_id="s", source_path="x", project_path=str(DEV / "demo"),
                    detector="explicit-correction" if kind == "correction" else None,
                    context=[ContextTurn(role="user", content="run the tests")], correction="no",
                    behavior_check="Did it guess the test command?", split="eval", status="confirmed", kind=kind)
        cases.append(case)
    calls = []

    async def fake(case, variant, k):
        calls.append((case.id, variant))
        knows = "make test" in json.dumps(variant.project_files)
        return {"case": case.id, "passed": knows or case.kind == "clean", "evidence": "", "tokens": 1_000,
                "cost_usd": 0.01}

    current = runner.Variant(project_files={"CLAUDE.md": CLAUDE_MD})
    proposed = runner.Variant(project_files={"CLAUDE.md": CLAUDE_MD + "Run tests: make test\n"})
    report = await runner.compare(cases, current, proposed, cap=2, run=fake)
    assert len(calls) == 40 and report["cases"] == {"eval": 2, "clean": 2}, calls  # 4 cases x 2 configs x 5 runs
    assert report["current"] == {"pass_rate": 0.0, "clean_pass_rate": 1.0}
    assert report["proposed"] == {"pass_rate": 1.0, "clean_pass_rate": 1.0}
    assert report["meets_rule"] is True and report["tokens"] == 40_000 and report["cost_usd"] == 0.40
    summary = loop.eval_summary(report, {"tokens_per_problem": 7000.0, "hitl_turns_per_pr": 4.0})
    assert "pass rate 0% → 100%" in summary and "accept rule" in summary and "$0.40" in summary, summary
    assert "7,000 tokens per problem solved, 4 human-in-the-loop turns per PR" in summary, summary
    # For a proposal: the draft's cases are those of its project; the fake stands in for the runner.
    for case in cases:
        save_case(case, _TMP / "cases")
    real_load, real_case = loop.load_cases, loop.replay_case
    loop.load_cases, loop.replay_case = (lambda: cases), fake
    try:
        draft = Draft(target="demo:CLAUDE.md", diff="", base_blob=None, rationale="r",
                      evidence=[], current=CLAUDE_MD, proposed=CLAUDE_MD + "Run tests: make test\n")
        assert (await loop.replay_draft(draft))["meets_rule"] is True
    finally:
        loop.load_cases, loop.replay_case = real_load, real_case
    print("✓ replay: proposed vs current plus the clean set, capped per proposal, cost recorded, on the proposal")


async def check_a_subscription_alone_replays() -> None:
    """No API key and no WISEN_MODEL: the replay that runs before a proposal is recorded is judged
    on the subscription, so the day's drafts are stored (only the judge's model changed; the
    replay itself still runs `claude -p`, faked here)."""
    from tests.test_claude_cli import _env, _no_config
    from wisen.evals import judge
    from wisen.evals.replay import ReplayResult
    from wisen.synthesis import claude_cli

    real_replay = loop.replay_case
    world("subscription")
    store, engine, _ = _setup("subscription")
    cases = [Case(id="sub1", date=DAY, session_id="s", source_path="x", project_path=str(DEV / "demo"),
                  detector="explicit-correction", context=[ContextTurn(role="user", content="run the tests")],
                  correction="no", behavior_check="Did it guess the test command?", split="eval",
                  status="confirmed", kind="correction")]
    judged = []

    def respond(messages: list, info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"repeated": False, "evidence": "x"})])

    real = (loop.load_cases, loop.replay_case, judge.as_model, runner.run_replay, claude_cli.cli_problem)
    loop.load_cases = lambda: cases
    loop.replay_case = real_replay            # the real one: it goes through the judge
    judge.as_model = lambda name: judged.append(name) or FunctionModel(respond)
    runner.run_replay = lambda *a, **kw: ReplayResult(final_text="done", diff="", tokens=7)
    claude_cli.cli_problem = lambda: None     # the CLI is logged in
    judge._judge.cache_clear()
    try:
        with _no_config(), _env(WISEN_MODEL=None, OPENAI_API_KEY=None):
            result = await garden(store, engine, DAY, first_items())
    finally:
        loop.load_cases, loop.replay_case, judge.as_model, runner.run_replay, claude_cli.cli_problem = real
        judge._judge.cache_clear()
    assert result["proposals"] == 2, result
    assert judged and set(judged) == {"claude-sdk:sonnet"}, judged
    made = by_target(await Proposals(store).list(states=("proposed",)))
    assert set(made) == {"demo:CLAUDE.md", "home:.claude/CLAUDE.md"}, made
    for p in made.values():
        assert p.payload["replay"] and "pass rate" in p.payload["eval_summary"], p.payload["eval_summary"]
    print("✓ gardener: with no key, the replay is judged on the subscription and the drafts are stored")


# ── paired with a server: the batch push, the git states, the measure timer ───

async def check_with_server() -> None:
    world("paired")
    store, engine, clock = _setup("paired")
    server_clock = Clock()
    mailbox = Mailbox(_TMP / "server.db", sender=None, clock=server_clock)
    mailbox.set_user("vela", "correct horse battery")
    app = create_app(mailbox, secure_cookies=False, run_engines=False)
    base = "http://localhost"
    await drain(engine)
    await garden(store, engine, DAY, first_items())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as http:
        assert (await http.post("/login", json={"user": "vela", "password": "correct horse battery"})).status_code == 200
        code = (await http.post("/api/pairing-codes", json={})).json()["code"]
        creds = await pair(base, code, "laptop", http=http)
        await worker.run(creds, store, http=http, once=True)
        # Q11: one push per reflection, the morning briefing, carrying the day's batch.
        pushes = [j.args for j in _jobs(mailbox, "push")]
        assert {p["title"] for p in pushes} == {"Reflection ready"} and len(pushes) == 2, pushes
        assert {p["body"] for p in pushes} == {f"{DAY} · friction · 2 proposals waiting", f"{DAY_BEFORE} · friction"}, pushes
        inbox = by_target([p for p in (await mailbox.inbox("vela")) if p.state == "proposed"])
        assert inbox["demo:CLAUDE.md"].payload["batch"] == DAY
        # Approved item by item: one yes, one no with a note.
        demo, home = inbox["demo:CLAUDE.md"].id, inbox["home:.claude/CLAUDE.md"].id
        await http.post(f"/api/proposals/{demo}/decision", json={"decision": "approved", "request_id": "tap-00001"})
        await http.post(f"/api/proposals/{home}/decision", json={"decision": "rejected", "request_id": "tap-00002",
                                                                 "note": NOTE})
        await worker.run(creds, store, http=http, once=True)   # hears both; applies
        # A reconnect replays the feed from the start: still one branch, one commit.
        worker._set(store, "decisions_cursor", "0")
        await worker.run(creds, store, http=http, once=True)
        assert gardener_refs(DEV / "demo")[-1:] == [f"refs/heads/wisen/gardener/{demo}"]
        assert (await mailbox.proposals("vela").get(demo)).state == "applied"
        # The owner taps Push & create PR: the laptop pushes the branch, opens
        # the pull request (gh, faked) and the link lands on the card.
        origin = bare_remote(DEV / "demo", _TMP / "paired")
        fake_gh(_TMP / "paired")
        assert (await http.post(f"/api/proposals/{demo}/publish", json={})).status_code == 202
        await worker.run(creds, store, http=http, once=True)
        (card,) = [p for p in (await http.get("/api/proposals")).json() if p["id"] == demo]
        assert card["state"] == "applied" and card["publish"]["state"] == "succeeded", card
        assert card["pr_url"] == "https://github.com/example/demo/pull/1", card
        assert git(origin, "for-each-ref", "--format=%(refname)") == f"refs/heads/wisen/gardener/{demo}"
        # The owner merges the pull request; the laptop hears it from gh; the
        # server sets the measure timer.
        git(DEV / "demo", "merge", "-q", "--ff-only", f"wisen/gardener/{demo}")
        prs_path = _TMP / "paired" / "prs.json"
        prs_path.write_text(json.dumps([{**pr, "state": "MERGED"} for pr in json.loads(prs_path.read_text())]))
        measure_transcripts()
        await worker.run(creds, store, http=http, once=True)
        assert (await mailbox.proposals("vela").get(demo)).state == "merged"
        (timer,) = [j for j in _jobs(mailbox, "measure")]
        assert timer.runner == "device" and datetime.fromisoformat(timer.run_after) == T0 + timedelta(days=14)
        # Two weeks on, the server's timer hands the laptop a measure job.
        server_clock.now = clock.now = T0 + timedelta(days=14, minutes=1)
        await worker.run(creds, store, http=http, once=True)
        await worker.run(creds, store, http=http, once=True)
        assert (await mailbox.proposals("vela").get(demo)).state == "kept"
        assert [j.state for j in _jobs(mailbox, "measure")] == ["succeeded"]
        # The next morning's synthesis records the last two weeks of metrics, which sync up.
        await garden(store, engine, (T0 + timedelta(days=14)).date().isoformat())
        await worker.run(creds, store, http=http, once=True)
        hill = (await http.get("/api/timeline")).json()
        (change,) = hill["changes"]
        assert change["target"] == "demo:CLAUDE.md" and change["verdict"] == "helped", change
        assert any(d["problems_solved"] for d in hill["days"]), hill["days"]
    print("✓ cloud: the batch arrives with the briefing; git states and the measure result reach the server")


def _jobs(mailbox: Mailbox, kind: str) -> list:
    with sqlite3.connect(mailbox.path) as conn:
        conn.row_factory = sqlite3.Row
        return [jobs_mod.Job.from_row(r) for r in conn.execute(
            "SELECT * FROM jobs WHERE kind = ? ORDER BY created_at", (kind,))]


async def main():
    world("laptop")
    check_allow_list()
    check_run_from_subdirectory()
    check_verdicts()
    await check_replay_before_proposal()
    await check_a_subscription_alone_replays()
    store, engine, clock = _setup("laptop")
    made = await check_propose_and_batch(store, engine, clock)
    await check_apply_exactly_once(store, engine, clock, made)
    await check_disallowed_refused(store, engine, clock)
    await check_rejection_reaches_next_run(store, engine, clock, made)
    await check_measure_after_merge(store, engine, clock)
    await check_home_repo(store, engine, clock)   # merged two weeks later, measured next
    await check_worse_drafts_revert(store, engine, clock)
    await check_publisher()
    world("metrics")
    check_problems_solved()
    check_symlink_targets()
    await check_one_proposal_per_file_per_run()
    await check_evidence_and_no_day_count()
    await check_past_proposals()
    await check_with_server()
    world("reset")
    store, engine, clock = _setup("reset")
    await check_reset(store, engine, clock)
    print("\nall gardener tests passed")


if __name__ == "__main__":
    asyncio.run(main())
