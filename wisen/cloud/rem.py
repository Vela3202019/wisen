"""
REM on the server (stage B, docs/plan/cloud-architecture.md §3.2): the
Synthesizer runs here, over packets only, so the morning reflection is made
while every laptop sleeps. The laptops' Observers (NREM) read the raw history
and send their notes as observation packets. The Synthesizer proposes changes
to instruction files against the files the laptops uploaded as config
snapshots (wisen/gardener/targets.py `SnapshotFiles`). Applying an approved
change stays on the laptop that sent the file.

  synthesize       server-synthesis:<date>   merge every laptop's notes on the
                                             day, synthesize, record the file
                                             proposals that passed the checks,
                                             then publish the reflection (one
                                             push, with the batch)

Synthesis runs on `claude -p` on the owner's subscription by default
(WISEN_SYNTH_MODEL, set by `wisen cloud serve` in stage B;
wisen/synthesis/claude_cli.py), or on the API model with WISEN_SYNTH_MODEL=api.
Chat runs on DeepSeek when WISEN_CHAT_MODEL is set, else on the subscription
(wisen/chat/agent.py).

Imported only when a stage-B job runs, so a stage-A server loads no model code.
"""
import asyncio
import hashlib
import json
from typing import get_origin

from wisen.gardener import loop
from wisen.jobs import JobContext
from wisen.llm import get_model
from wisen.synthesis import agent
from wisen.synthesis.harness import Synthesis
from wisen.synthesis.schema import DayObservation


def merge_observations(notes: list[tuple[str, dict]]) -> DayObservation:
    """One DayObservation from each laptop's notes on the same day, so the
    day gets one reflection: each text field keeps every laptop's text under
    its device name, and the lists are joined (repeats dropped)."""
    if len(notes) == 1:
        return DayObservation.model_validate(notes[0][1])
    merged: dict = {}
    for name, field in DayObservation.model_fields.items():
        if name in ("turn_corrections", "watched_situations"):  # local-only; not part of CloudObservation
            continue
        if get_origin(field.annotation) is list:
            items = [item for _, note in notes for item in note[name]]
            merged[name] = [item for i, item in enumerate(items) if item not in items[:i]]
        else:
            merged[name] = "\n\n".join(f"[{device}] {note[name]}" for device, note in notes if note[name])
    return DayObservation.model_validate(merged)


async def synthesize_job(mailbox, ctx: JobContext, args: dict) -> dict:
    store, day = ctx.engine.store, args["date"]
    user = store.user_id
    reason = await ctx.step("check", lambda: asyncio.to_thread(
        mailbox.skip_reason, user, day, args.get("force", False)), replay_safe=True, output=str | None)
    if reason is not None:
        print(f"[server] synthesize {day} skipped: {reason}")
        return {"date": day, "skipped": reason}

    # Merged afresh on every run, so a retry or a rerun takes in notes sent
    # since the last one; the steps that use them are named by those notes.
    # The proposals are recorded before the reflection is saved, and the
    # reflection is published after both, so the one push names the day's
    # batch. Notes sent during the run are taken in once more; later ones
    # rerun the day the usual way.
    key, made = await _settle(mailbox, ctx, day, None)
    await ctx.step(f"publish:{key}", lambda: asyncio.to_thread(mailbox.publish_result, user, day), replay_safe=True)
    newer, more = await _settle(mailbox, ctx, day, key)
    if newer != key:
        await ctx.step(f"publish:{newer}", lambda: asyncio.to_thread(mailbox.publish_result, user, day),
                       replay_safe=True)
    return {"date": day, "proposals": made + more}


def _key(notes: list[tuple[str, dict, str]]) -> str:
    return hashlib.sha256(json.dumps([(device, at) for device, _, at in notes]).encode()).hexdigest()[:16]


async def _settle(mailbox, ctx: JobContext, day: str, key: str | None) -> tuple[str, int]:
    """Synthesize and save the day until no notes arrive while it works; the
    key of the notes the saved reflection holds, and how many proposals the
    passes made. `key`: those already saved."""
    made = 0
    while (new := _key(notes := await asyncio.to_thread(mailbox.observations, ctx.engine.store.user_id, day))) != key:
        if (saved := await _save(mailbox, ctx, day, notes, new)) is None:
            continue   # newer notes arrived: go round again with them
        made += saved
        key = new
    return key, made


async def _save(mailbox, ctx: JobContext, day: str, notes: list[tuple[str, dict, str]], key: str) -> int | None:
    """One pass: synthesize the notes, record the file proposals that passed, save the reflection. The number
    of proposals, or None when notes arrived during the pass: it is stale, and the next pass, which has them,
    is the one that proposes and saves."""
    store = ctx.engine.store
    observation = merge_observations([(device, note) for device, note, _ in notes])
    files = await asyncio.to_thread(mailbox.snapshot, store.user_id)
    # The server has the notes, not the transcripts: no day facts. It reads its own record of past days,
    # and the files that the laptops uploaded.
    synthesis = await ctx.step(f"synthesize:{key}",
                               lambda: agent.reflect(observation, None, day, get_model(), store, files),
                               replay_safe=True, output=Synthesis)
    if _key(await asyncio.to_thread(mailbox.observations, store.user_id, day)) != key:
        return None
    # Not replayed: replay runs coding agents over transcripts, which never leave the laptop.
    ids = await ctx.step(f"propose:{key}", lambda: asyncio.to_thread(
        loop.record_proposals, store, mailbox.proposals(store.user_id), synthesis.drafts, {}, day,
        loop.NOT_REPLAYED), replay_safe=True, output=list[str])
    reflection = synthesis.reflection
    # Stamped with the newest note it reflects on, which `skip_reason` compares with. Last, so that the
    # day is done only when its proposals are.
    await ctx.step(f"save:{key}", lambda: store.upsert_reflection(
        {**reflection.model_dump(), "synthesized_at": max(at for _, _, at in notes)}), replay_safe=True)
    return len(ids)
