"""
The replay job: what happens after the owner approves a file proposal and the applier has made its branch.

  apply-proposal   (wisen/gardener/loop.py) makes the branch and moves approved -> replaying, then queues:
  replay-proposal  replay:<proposal>:<approval>   this file. One step runs the replay agent (wisen/replay/agent.py)
                   in its scratch folder; the next records its report and moves replaying -> applied.

The replay always ends in `applied` with a verdict, even when it could not test: a replay that fails, finds no
case, or is refused for the key, the sandbox or a missing session never strands the branch. The owner reads the
verdict on the proposal card (better, worse, no change, could not test) and merges or rejects.

Each replay spends the owner's subscription: the approval is the yes for that spend. The cap on runs bounds it
(`[replay].max_runs`, default 50 = 5 runs x 2 arms x 5 cases). The key check (ANTHROPIC_API_KEY unset) and the
sandbox check happen here, before the agent starts, so a refused replay makes no model call.
"""
import asyncio
import json
import os
import shutil
from datetime import datetime
from pathlib import Path

from wisen import config
from wisen.gardener import applier
from wisen.gardener.git import GitError
from wisen.gardener.targets import Refused, resolve
from wisen.jobs import JobContext, ts
from wisen.proposals import Proposals
from wisen.reflection_tools import ReflectionTools
from wisen.replay import agent, enabled, report, runners, sandbox
from wisen.replay.case import Change
from wisen.replay.sessions import LocalSessions
from wisen.replay.tools import Replay
from wisen.store import SqliteStore

DEFAULT_CAP = 50   # 5 runs x 2 arms x 5 cases


def scratch_root() -> Path:
    return Path(config.get("replay", "dir", "WISEN_REPLAY_DIR", "~/.wisen/replays")).expanduser()


def run_cap() -> int:
    return int(config.get("replay", "max_runs", "WISEN_REPLAY_MAX_RUNS", str(DEFAULT_CAP)))


# The replay agent's session; a test swaps in a fake that calls the tools without a model.
async def run_agent(replay: Replay) -> dict:
    return await agent.run(replay)


def sessions_source() -> LocalSessions:
    return LocalSessions()


# The harness side of a run; a test swaps in fakes, so no test starts a harness process or reads a login.
def runner_for(source: str):
    return runners.RUNNERS[source]()


prepare = runners.prepare_run
problem = runners.subscription_problem


def change_for(target: str, diff: str) -> Change:
    """The proposal's file as the case builder needs it. Raises Refused or GitError."""
    t = resolve(target)

    def file_before(when: datetime) -> str | None:
        base = t.base()
        if base is None:
            return None
        commit = t.repo.out("rev-list", "-1", f"--before={when.isoformat()}", base, check=False)
        blob = t.repo.blob(commit, t.path) if commit else None
        return t.repo.read_blob(blob) if blob else None

    return Change(target, t.path, t.is_home, str(t.live_file()), diff, file_before)


def preflight() -> tuple[str, str] | None:
    """(reason code, detail) why no replay may start, or None. Code checks both completely."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "key_set", "ANTHROPIC_API_KEY is set; a replay runs on the subscription and never on an API key"
    if not sandbox.available():
        return "no_sandbox", f"{sandbox.SANDBOX_EXEC} is missing; a replay shell call cannot be sealed on this machine"
    return None


async def replay_once(store: SqliteStore, proposal_id: str, payload: dict, target: str) -> dict:
    """One replay, in a fresh scratch folder. Returns its report. Never raises: whatever goes wrong is a report of
    `could not test`, so the branch is never stranded in `replaying`."""
    try:
        return await _replay_once(store, proposal_id, payload, target)
    except Exception as e:  # noqa: BLE001  the job's edge: any failure is a verdict, not a stuck proposal
        return report.could_not_test(proposal_id, "agent_failed", f"the replay failed: {type(e).__name__}: {e}",
                                     cap=run_cap())


async def _replay_once(store: SqliteStore, proposal_id: str, payload: dict, target: str) -> dict:
    cap = run_cap()
    if not enabled():
        return report.could_not_test(proposal_id, "replay_off", "replay is switched off ([replay].enabled)", cap=cap)
    if (refused := preflight()) is not None:
        return report.could_not_test(proposal_id, *refused, cap=cap)
    scratch = scratch_root() / proposal_id
    shutil.rmtree(scratch, ignore_errors=True)
    (scratch / "cases").mkdir(parents=True)
    try:
        change = await asyncio.to_thread(change_for, target, payload["diff"])
    except (Refused, GitError) as e:
        return report.could_not_test(proposal_id, "file_unreadable", f"the proposal's file cannot be read: {e}",
                                     cap=cap)
    replay = Replay(proposal_id, payload, change, sessions_source(), ReflectionTools(store), scratch, cap,
                    runner_for=lambda source: runner_for(source), prepare=lambda *a: prepare(*a),
                    problem=lambda *a: problem(*a))
    try:
        await run_agent(replay)
    except RuntimeError as e:
        return report.could_not_test(proposal_id, "agent_failed", f"the replay agent failed: {e}", replay.runs_used,
                                     cap)
    if replay.written is None:
        return report.could_not_test(proposal_id, "no_report", "the replay agent ended without writing a report",
                                     replay.runs_used, cap)
    return replay.written


def record_replay(store: SqliteStore, proposals: Proposals, proposal_id: str, doc: dict) -> None:
    """The report and the move replaying -> applied, in one transaction."""
    now = ts(proposals.clock())
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO proposal_replays (proposal_id, user_id, verdict, report, at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (proposal_id) DO NOTHING",
            (proposal_id, store.user_id, doc["verdict"], json.dumps(doc), now))
        proposals.transition_in(conn, proposal_id, "replaying", "applied",
                                applier.move_id("replayed", store, proposal_id), "replay", doc["verdict"])


async def replay_job(ctx: JobContext, args: dict) -> dict:
    store, proposal_id = ctx.engine.store, args["proposal_id"]
    proposals = Proposals(store, ctx.engine.clock)
    p = await proposals.get(proposal_id)
    if p is None or p.state != "replaying":
        return {"state": p.state if p else None}
    # Re-running this step after a crash only spends runs again, up to the cap: the scratch folder starts fresh.
    doc = await ctx.step("replay", lambda: replay_once(store, proposal_id, p.payload, p.target),
                         replay_safe=True, output=dict)
    await ctx.step("record", lambda: asyncio.to_thread(record_replay, store, proposals, proposal_id, doc),
                   replay_safe=True)
    return {"verdict": doc["verdict"]}


HANDLERS = {"replay-proposal": replay_job}


def stored_report(store: SqliteStore, proposal_id: str) -> dict | None:
    from contextlib import closing
    with closing(store._connect()) as conn:
        row = conn.execute("SELECT report FROM proposal_replays WHERE user_id = ? AND proposal_id = ?",
                           (store.user_id, proposal_id)).fetchone()
    return json.loads(row["report"]) if row else None
