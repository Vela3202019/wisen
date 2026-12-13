"""
The proposal loop as durable jobs on the laptop (wisen/jobs.py). The Synthesizer writes the proposals
(wisen/synthesis/harness.py checks them, wisen/synthesis/job.py runs the steps that record them); this
file replays each draft, records it as a proposal, and carries a proposal from decision to merge. After the merge no job runs: wisen/gardener/after_merge.py reads
the nightly run's data:

  apply-proposal    apply:<proposal>:<approval> an approval: the branch (wisen/gardener/applier.py)
  expire-proposal   expire-proposal:<proposal>  7 days unanswered (wisen/proposals.py)

`on_decided` is how a decision (from the server's feed, the CLI, or an
expiry) turns into the next job. See docs/plan/cloud-architecture.md §5.
"""
import asyncio
import hashlib
import json
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from wisen import config
from wisen.evals import runner, verification
from wisen.evals.cases import Case, load_cases
from wisen.evals.manifest import require_claude_target
from wisen.gardener import applier
from wisen.gardener.drafts import Draft, change_lines
from wisen.gardener.targets import Refused, Target, resolve
from wisen.jobs import JobContext, JobEngine
from wisen.llm import agent_model_name
from wisen.proposals import Proposals, expire_proposal_job
from wisen.replay.job import HANDLERS as replay_handlers
from wisen.store import SqliteStore

EXPIRES_AFTER = timedelta(days=7)
OPEN = ("proposed", "approved", "replaying", "applied")


# The replay runner's interface (wisen/evals/runner.py); a test swaps in a fake.
async def replay_case(case: Case, variant: runner.Variant, k: int) -> dict:
    """The replay before approval, judged on the chat model (`agent_model_name`) too, so a
    subscription alone covers the whole run (wisen/evals/judge.py)."""
    return await runner.run_case(case, variant, k, model=agent_model_name())


def replay_cap() -> int:
    return int(config.get("gardener", "replay_cases", "WISEN_GARDENER_REPLAY_CASES", "5"))


def claude_dir() -> Path:
    return config.root() / ".claude" / "projects"


# ── reading the store ─────────────────────────────────────────────────────────

def _rows(store: SqliteStore, sql: str, *params) -> list:
    with closing(store._connect()) as conn:
        return conn.execute(sql, (store.user_id, *params)).fetchall()


def open_targets(store: SqliteStore) -> set[str]:
    return {r["target"] for r in _rows(
        store, f"SELECT target FROM proposals WHERE user_id = ? AND state IN ({', '.join('?' * len(OPEN))})", *OPEN)}


def proposed_changes(store: SqliteStore) -> dict[tuple[str, str], dict]:
    """Every change ever proposed, in every state, keyed by its file and the
    lines it adds and removes; the newest proposal of a change wins."""
    return {(r["target"], change_lines(json.loads(r["payload"]).get("diff", ""))):
            {"created_at": r["created_at"], "state": r["state"]} for r in _rows(
        store, "SELECT target, payload, created_at, state FROM proposals WHERE user_id = ? ORDER BY created_at")}


def past_outcomes(store: SqliteStore, limit: int = 50) -> list[dict]:
    """Past proposals in every state, newest first, with their content, the
    owner's decision note, and when they were merged."""
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in _rows(store, """
        SELECT p.id, p.target, p.state, p.payload, p.created_at, d.decision, d.note,
               COALESCE((SELECT g.merged_at FROM proposal_git g WHERE g.proposal_id = p.id),
                        (SELECT at FROM proposal_events e WHERE e.proposal_id = p.id AND e.to_state = 'merged')) AS merged_at
        FROM proposals p
        LEFT JOIN proposal_decisions d ON d.proposal_id = p.id
        WHERE p.user_id = ? ORDER BY p.created_at DESC LIMIT ?""", limit)]


def _cases_for(t: Target) -> list[Case]:
    if t.is_home:
        return load_cases()
    root = t.repo.work_tree.resolve()
    return [c for c in load_cases() if Path(c.project_path).resolve().is_relative_to(root)]


def _variants(t: Target, d: Draft) -> tuple[runner.Variant, runner.Variant] | None:
    try:
        require_claude_target(t.path, home=t.is_home)
    except ValueError:
        return None
    if t.is_home:
        rel = t.path.removeprefix(".claude/")
        files = lambda text: {rel: text}
        return runner.Variant(config_files=files(d.current)), runner.Variant(config_files=files(d.proposed))
    files = lambda text: {t.path: text}
    return runner.Variant(project_files=files(d.current)), runner.Variant(project_files=files(d.proposed))


async def replay_draft(d: Draft) -> dict | None:
    """The controlled check before approval: replay the file's cases under
    the current and the proposed text. None when there is nothing to replay."""
    cap = replay_cap()
    if cap <= 0:
        return None
    t = resolve(d.target)
    variants = _variants(t, d)
    cases = await asyncio.to_thread(_cases_for, t)
    if variants is None or not cases:
        return None
    report = await runner.compare(cases, *variants, cap=cap, run=replay_case)
    return report if report["replays"] else None


def _pct(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.0%}"


def cost_now(store: SqliteStore, day: str) -> dict:
    """The two headline cost numbers as they stand: 7-day medians up to `day`."""
    end = date.fromisoformat(day)
    first = end - timedelta(days=verification.ROLLING_DAYS - 1)
    days = {r["date"]: json.loads(r["doc"]) for r in _rows(
        store, "SELECT date, doc FROM daily_metrics WHERE user_id = ? AND date BETWEEN ? AND ?",
        first.isoformat(), day)}
    return {k: verification._median(days, k, first, end) for k in ("tokens_per_problem", "hitl_turns_per_pr")}


def _num(value: float | None) -> str:
    return "n/a" if value is None else f"{value:,g}"


NO_CASES = "Replay: no confirmed cases for this file yet, so the expected gain is unknown."
# Replay runs coding agents over the mined transcripts, which never leave the laptop.
NOT_REPLAYED = "Replay: not run, because this proposal was drafted on the server and replay needs the laptop."


def eval_summary(report: dict | None, cost: dict, missing: str = NO_CASES) -> str:
    now = (f" Cost now (7-day medians): {_num(cost['tokens_per_problem'])} tokens per problem solved, "
           f"{_num(cost['hitl_turns_per_pr'])} human-in-the-loop turns per PR.")
    if report is None:
        return missing + now
    cur, new = report["current"], report["proposed"]
    rule = {True: "yes", False: "no", None: "not enough cases to tell"}[report["meets_rule"]]
    if report["tokens_unmeasured"]:
        spent = (f"at least {report['tokens']:,} tokens, but the model reported no usage for "
                 f"{report['tokens_unmeasured']} of {report['replays']} replays")
    else:
        spent = (f"{report['tokens']:,} tokens"
                 + (f", ${report['cost_usd']:.2f}" if report["cost_usd"] is not None else ""))
    return (f"Replay on {report['cases']['eval']} eval and {report['cases']['clean']} clean-set cases: "
            f"pass rate {_pct(cur['pass_rate'])} → {_pct(new['pass_rate'])}; clean set "
            f"{_pct(cur['clean_pass_rate'])} → {_pct(new['clean_pass_rate'])}. Meets the accept rule "
            f"(paired improvement and clean-set non-regression): {rule}. Replay cost: {spent}.{now}")


def record_proposals(store: SqliteStore, proposals: Proposals, drafts: list[Draft], replays: dict, day: str,
                     missing: str = NO_CASES) -> list[str]:
    """The drafts as proposals, in one transaction. A draft's request id names its file and its change, so
    a rerun finds the proposal it made instead of making a second one. `replays` is the replay report
    of each draft, by target."""
    now = proposals.clock()
    cost = cost_now(store, day)
    ids = []
    with store.transaction() as conn:
        for d in drafts:
            report = replays.get(d.target)
            payload = {"diff": d.diff, "rationale": d.rationale, "evidence": d.evidence,
                       "eval_summary": eval_summary(report, cost, missing), "batch": day,
                       "base_blob": d.base_blob, "replay": report}
            if d.device_id is not None:
                payload["device_id"] = d.device_id   # the laptop that applies it
            if d.chain_id is not None:
                payload["chain_id"] = d.chain_id     # the friction chain it is made from (after-merge checks)
            key = hashlib.sha256(f"{d.target}\n{change_lines(d.diff)}".encode()).hexdigest()[:16]
            ids.append(proposals.create_in(conn, d.target, payload, f"synthesizer:{day}:{key}",
                                           "synthesizer", now + EXPIRES_AFTER).id)
    return ids


def record_metrics(store: SqliteStore, day: str, days: int = 14) -> int:
    """Recompute the last `days` days of verification metrics up to `day`."""
    end = date.fromisoformat(day)
    rows = verification.daily_metrics(claude_dir(), end - timedelta(days=days - 1), end)
    with store.transaction() as conn:
        for d, doc in rows.items():
            conn.execute(
                "INSERT INTO daily_metrics (user_id, date, doc) VALUES (?, ?, ?) "
                "ON CONFLICT (user_id, date) DO UPDATE SET doc = excluded.doc",
                (store.user_id, d, json.dumps(doc)),
            )
    return len(rows)


# ── decisions ─────────────────────────────────────────────────────────────────

async def on_decided(store: SqliteStore, engine: JobEngine, proposal_id: str) -> None:
    """After a decision or an expiry: an approval queues the applier. It is keyed by
    request id, so hearing a decision twice queues nothing new. A rejection note
    reaches the Synthesizer through `list_past_file_proposals` the next night."""
    p = await Proposals(store).get(proposal_id)
    if p is None:
        return
    if p.state == "approved":
        approval = await asyncio.to_thread(applier.attempt, store, proposal_id)
        await engine.enqueue("apply-proposal", {"proposal_id": proposal_id}, request_id=f"apply:{proposal_id}:{approval}")


async def expire_job(ctx: JobContext, args: dict) -> dict:
    result = await expire_proposal_job(ctx, args)
    if result["expired"]:
        await on_decided(ctx.engine.store, ctx.engine, args["proposal_id"])
    return result


# ── apply ─────────────────────────────────────────────────────────────────────

async def queue_replay(ctx: JobContext, proposal_id: str) -> str:
    """Queue the replay of a proposal whose branch exists. Keyed by the approval, so queuing twice is one job."""
    approval = await asyncio.to_thread(applier.attempt, ctx.engine.store, proposal_id)
    job = await ctx.engine.enqueue("replay-proposal", {"proposal_id": proposal_id},
                                   request_id=f"replay:{proposal_id}:{approval}", max_attempts=2)
    return job.id


async def apply_job(ctx: JobContext, args: dict) -> dict:
    store, proposal_id = ctx.engine.store, args["proposal_id"]
    proposals = Proposals(store, ctx.engine.clock)
    p = await proposals.get(proposal_id)
    if p is None or p.state not in ("approved", "replaying"):
        return {"state": p.state if p else None}
    if p.state == "approved":
        info = await ctx.step("check", lambda: asyncio.to_thread(applier.check, store, proposal_id),
                              replay_safe=True, output=dict)
        reason = info.get("refused")
        if reason is None:
            try:
                # Replay-safe by construction: the same journaled base and the
                # approval's time make the same commit, and the branch is created
                # only if it is absent, so a rerun cannot make a second one.
                made = await ctx.step("commit", lambda: asyncio.to_thread(
                    applier.commit, info, proposal_id, p.target, p.payload["rationale"], p.payload["diff"]),
                    replay_safe=True, output=dict)
            except Refused as e:
                reason = str(e)
        if reason is not None:
            await ctx.step("refuse", lambda: asyncio.to_thread(applier.record_failed, proposals, proposal_id, reason),
                           replay_safe=True)
            return {"failed": reason}
        await ctx.step("record", lambda: asyncio.to_thread(
            applier.record_applied, store, proposals, proposal_id, info, made), replay_safe=True)
    # The branch exists and the proposal is `replaying`: a replay agent tests it (wisen/replay/job.py).
    await ctx.step("queue-replay", lambda: queue_replay(ctx, proposal_id), replay_safe=True, output=str)
    row = await asyncio.to_thread(applier.git_row, store, proposal_id)
    return {"branch": row["branch"], "commit": row["commit_sha"]}


HANDLERS = {
    **replay_handlers,
    "apply-proposal": apply_job,
    "expire-proposal": expire_job,
}
