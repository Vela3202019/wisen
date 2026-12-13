"""
Synthesis as a durable job: one day's ingest + Observer + Synthesizer + proposals + save,
checkpointed after each stage by the job engine (a day too big for one Observer call has one step per chunk, then a merge step) (wisen/jobs.py). The
Observer's output is saved to the local store before the Synthesizer runs, so
a failed Synthesizer still leaves it. If the process dies after the Observer,
the rerun starts at the Synthesizer. The Synthesizer's file edits that passed the checks
(wisen/synthesis/harness.py) are replayed and recorded as proposals (wisen/gardener/loop.py)
before the Reflection is saved. The save is the last step, so a day whose proposals failed
is not "already synthesized" and its rerun resumes at the failed step.

`synthesize_day` is the one entry for a day's run (the CLI, the launchd
script and the paired server's device job all go through it), and it is where
a day is left alone: a day with no sessions has nothing to reflect on, and a
day already reflected on is not run again unless a session came in after the
reflection or the run was explicitly asked for (`force`). The skip is
returned as a `Skipped`, which each entry point prints or reports.
"""
import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

from wisen import config
from wisen.gardener import after_merge, loop
from wisen.ingestion.pipeline import ingest_all, ingest_sessions
from wisen.jobs import Job, JobContext, PermanentFailure, get_engine
from wisen.llm import get_model
from wisen.proposals import Proposals
from wisen.store import get_store
from wisen.synthesis import agent, facts, search_observer
from wisen.synthesis.harness import Synthesis
from wisen.synthesis.schema import DayObservation


@dataclass
class Skipped:
    """A day the run left alone, and why."""
    date: str
    reason: str


async def _save_observation(date: str, observation: DayObservation, mode: str, model: str, chunks: int,
                            day_facts: facts.DayFacts) -> None:
    observer_model, prompt_hash = agent.observer_identity(mode, model)
    trace = search_observer.latest_trace(date)
    await get_store().upsert_observation(
        date, observation.model_dump(mode="json"), mode=mode, model=observer_model,
        prompt_hash=prompt_hash, chunks=chunks, trace=trace,
        facts=day_facts.model_dump(mode="json"))


async def run_synthesis_job(ctx: JobContext, args: dict) -> dict:
    date = args["date"]
    try:
        observer_mode = config.observer_mode()
    except ValueError as e:
        raise PermanentFailure(str(e)) from e
    yesterday_doc = await agent.load_yesterday(date)
    model = get_model()
    # The merged rules to watch: the Observer records a situation of each that came up (wisen/gardener/after_merge.py).
    watched = await asyncio.to_thread(after_merge.watched_rules, ctx.engine.store, date)

    # Ingested once per run, however many chunks there are. Only the
    # Observer's outputs are journaled, never the raw sessions it read.
    result = await ingest_all(date)
    # Search mode reads the day through tools, so it never packs it into chunks;
    # `agent.observe` is where the mode picks the Observer.
    chunks = 1
    plan = None if observer_mode == "search" else agent.plan_observer(result, date, yesterday_doc, watched)
    if plan is None or len(plan.prompts) == 1:  # search mode, or a day that fits: one call
        observation = await ctx.step(
            "observe", lambda: agent.observe(result, date, yesterday_doc, model, watched),
            replay_safe=True, output=DayObservation)
    else:
        print(f"  [Stage 1] Day too big for one call: {len(plan.prompts)} parts, "
              f"{plan.split} sessions cut by turns.")
        chunks = len(plan.prompts)
        parts = [
            await ctx.step(f"observe-{i}", lambda prompt=prompt, i=i: agent.observe_part(prompt, model, result, date, i, watched),
                           replay_safe=True, output=DayObservation)
            for i, prompt in enumerate(plan.prompts, 1)
        ]
        observation = await ctx.step(
            "observe-merge", lambda: agent.merge_observations(parts, date, model),
            replay_safe=True, output=DayObservation)
    day_facts = facts.day_facts(result, date)
    # Replay-safe: the save is an upsert by date. Local only, never uploaded.
    await ctx.step(
        "save-observation", lambda: _save_observation(date, observation, observer_mode, model, chunks, day_facts),
        replay_safe=True)
    synthesis = await ctx.step(
        "synthesize", lambda: agent.reflect(observation, day_facts, date, model),
        replay_safe=True, output=Synthesis,
    )
    store = ctx.engine.store
    await ctx.step("metrics", lambda: asyncio.to_thread(loop.record_metrics, store, date), replay_safe=True)
    replays = {}
    for d in synthesis.drafts:
        replays[d.target] = await ctx.step(f"replay:{d.target}", lambda d=d: loop.replay_draft(d),
                                           replay_safe=True, output=dict | None)
    # Keyed by the file and the change, so a rerun finds the proposals it made.
    ids = await ctx.step("propose", lambda: asyncio.to_thread(
        loop.record_proposals, store, Proposals(store, ctx.engine.clock), synthesis.drafts, replays, date),
        replay_safe=True, output=list[str])
    # Replay-safe: the save is an upsert by date. Last, so that a day is done only when its proposals are.
    await ctx.step("save", lambda: agent.save_reflection(synthesis.reflection), replay_safe=True)
    return {"date": date, "observer_mode": observer_mode, "proposals": len(ids)}


async def enqueue_day(date: str) -> Job:
    """Queue the synthesis of `date` under the one request id per day shared
    by the CLI, launchd and the API, so a run never races an interrupted one:
    an unfinished job resumes, a failed one is retried from its last
    checkpoint, and a day that already succeeded is synthesized afresh."""
    return await get_engine().enqueue(
        "synthesize", {"date": date}, request_id=f"daily-synthesis:{date}", rerun=True
    )


async def skip_reason(date: str, force: bool = False) -> str | None:
    """Why `date` is not synthesized now: no agent sessions that day in local
    history (commits are not sessions, and wisen's own runs do not count:
    wisen/connectors/claude_code.py), or a reflection already made after the
    day's last session ended. An explicit request (`force`) overrides both."""
    if force:
        return None
    sessions = (await ingest_sessions(date)).day_sessions(date)
    if not sessions:
        return "no new sessions"
    existing = await get_store().get_reflection(date)
    made = existing.get("synthesized_at") if existing else None
    if made and datetime.fromisoformat(made).astimezone(UTC) >= max(s.ended_at.astimezone(UTC) for s in sessions):
        return f"already synthesized at {made}, no session since"
    return None


async def synthesize_day(date: str, force: bool = False) -> Job | Skipped:
    """Synthesize `date` (see `enqueue_day`) and work the queue until it is
    final, unless `skip_reason` says to leave the day alone."""
    reason = await skip_reason(date, force)
    if reason is not None:
        return Skipped(date, reason)
    engine = get_engine()
    job = await enqueue_day(date)
    return await engine.run_until_done(job.id)
