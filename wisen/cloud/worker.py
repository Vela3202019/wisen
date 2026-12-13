"""
`wisen worker`: the laptop's daemon for a paired server. It only connects out
(launchd keeps it alive; the laptop never opens a port):

  1. sync up    proposals not uploaded yet first (so a day's batch is there
                before its reflection's push), each with its decision if made
                while unpaired, then the git states the laptop
                decided for proposals (applied, merged, measured, …), each day's metrics,
                and each day's reflection, when it changed since the last upload;
                the subscription usage (percentages and reset times) goes up every pass
  2. poll       one long poll returns a device job to run and any decisions
                made since the last one
  3. decisions  recorded in the local proposal table (the server decides; the
                first decision is kept), signalled to any job waiting on it,
                and turned into jobs (apply)
  4. jobs       run here, heartbeating the server's lease, then reported back
                as a job_status packet: the daily synthesis, a measure, and
                the owner's "Push & create PR" for an applied proposal
                (wisen/gardener/publisher.py), whose status carries the
                pull request's link, and a question asked in Telegram
                (answered by the chat agent and sent back as an answer packet)

It also runs the laptop's own job engine (the proposal jobs and timers) and
checks applied proposal branches for merges. Unpaired, `run_local` does only
that: local-only mode.

Stage B (`[cloud].stage = "b"`, WISEN_CLOUD_STAGE; docs/plan/cloud-architecture.md
§3.2) is this laptop's opt-in to send more: the server synthesizes and proposes
file changes, so the laptop keeps it supplied (`dream_up`) with its Observer's
notes on today and yesterday (observation packets, refreshed at most every
OBSERVE_EVERY while sessions come in) and the current text of the files
wisen may change (config snapshot packets, secret-redacted), and answers its
'observe' jobs. It no longer uploads reflections (the server makes them), and
it applies the approved proposals the server drafted from its files.

What it last uploaded and how far it has read the decision feed are stored in
the local SQLite file, so a restart picks up where it stopped.
"""
import asyncio
import json
import sys
import time
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta

from wisen import config
from wisen.cloud.client import (
    POLL_WAIT,
    CloudClient,
    Credentials,
    Refused,
    Revoked,
    Unavailable,
)
from wisen.egress import EgressRejected
from wisen.jobs import LEASE, JobEngine, get_engine, ts
from wisen.packets import (
    MAX_SNAPSHOT,
    after_merge_packet,
    answer_packet,
    config_snapshot_packet,
    job_status_packet,
    metrics_packet,
    observation_packet,
    proposal_packet,
    proposal_update_packet,
    result_packet,
    usage_packet,
)
from wisen.proposals import DECISIONS, IllegalTransition, Proposal, Proposals, _proposal
from wisen.replay.report import card as replay_card
from wisen.store import SqliteStore
from wisen.usage import ClaudeThrottled, claude_usage, codex_usage

SYNC_EVERY = 300.0  # seconds between sync-up passes while idle
BACKOFF_CAP = 60.0
OBSERVE_EVERY = timedelta(hours=2)   # stage B: the most often a day is observed again (one model call each)
SNAPSHOT_EVERY = timedelta(hours=1)  # stage B: how often the editable files are read for a snapshot
CLAUDE_INTERVAL = timedelta(minutes=30)  # how often the Claude usage endpoint is fetched


class SynthesisFailed(Exception):
    pass


class UnknownJobKind(Exception):
    pass


class MeasureFailed(Exception):
    pass


class StageBOff(Exception):
    """The server asked for this laptop's notes, but it has not opted into stage B."""


def stage_b() -> bool:
    return config.get("cloud", "stage", "WISEN_CLOUD_STAGE", "a").lower() == "b"


# The moves the laptop is the authority for (cloud-architecture §6.1).
GIT_STATES = ("replaying", "applied", "failed", "merged", "abandoned", "measuring", "kept", "revert_proposed")


# ── local bookkeeping ─────────────────────────────────────────────────────────

def _get(store: SqliteStore, key: str) -> str | None:
    with closing(store._connect()) as conn:
        row = conn.execute("SELECT value FROM cloud_state WHERE user_id = ? AND key = ?", (store.user_id, key)).fetchone()
    return row["value"] if row else None


def _set(store: SqliteStore, key: str, value: str) -> None:
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO cloud_state (user_id, key, value, at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_id, key) DO UPDATE SET value = excluded.value, at = excluded.at",
            (store.user_id, key, value, ts(datetime.now(UTC))),
        )


# ── 1. sync up ────────────────────────────────────────────────────────────────

async def _upload(client: CloudClient, store: SqliteStore, key: str, build) -> bool:
    try:
        packet = build()
        if await asyncio.to_thread(_get, store, key) == packet["packet_id"]:
            return False
        await client.send_packet(packet)
    except (EgressRejected, Refused) as e:
        # Never the packet's text: the error names fields only.
        print(f"[worker] not sent ({key}): {e}", file=sys.stderr)
        return False
    await asyncio.to_thread(_set, store, key, packet["packet_id"])
    return True


def _unsent(store: SqliteStore) -> list[tuple[Proposal, dict | None]]:
    """Proposals not uploaded yet, oldest first, leaving out those kept local,
    each with its decision or expiry if it has one (made while unpaired)."""
    with closing(store._connect()) as conn:
        return [(_proposal(r), {"request_id": r["request_id"], "state": r["to_state"], "at": r["at"],
                                "note": r["note"]} if r["to_state"] else None) for r in conn.execute(
            "SELECT p.*, e.request_id, e.to_state, e.at, e.note FROM proposals p "
            "LEFT JOIN proposal_events e ON e.user_id = p.user_id AND e.proposal_id = p.id "
            "AND e.from_state = 'proposed' WHERE p.user_id = ? AND NOT EXISTS (SELECT 1 FROM cloud_state c "
            "WHERE c.user_id = p.user_id AND c.key IN ('sent:proposal:' || p.id, 'local:proposal:' || p.id)) "
            "ORDER BY p.created_at", (store.user_id,))]


def _updates(store: SqliteStore) -> list[dict]:
    """Every git-state move of an uploaded proposal, oldest first, as update
    content."""
    with closing(store._connect()) as conn:
        rows = conn.execute(
            f"SELECT e.proposal_id, e.request_id, e.from_state, e.to_state, e.note, e.at, g.branch, "
            f"g.merged_at, m.result, r.report "
            f"FROM proposal_events e LEFT JOIN proposal_git g ON g.proposal_id = e.proposal_id "
            f"LEFT JOIN proposal_measures m ON m.proposal_id = e.proposal_id "
            f"LEFT JOIN proposal_replays r ON r.proposal_id = e.proposal_id AND e.from_state = 'replaying' "
            f"WHERE e.user_id = ? AND e.to_state IN ({', '.join('?' * len(GIT_STATES))}) "
            f"AND NOT EXISTS (SELECT 1 FROM cloud_state c "
            f"WHERE c.user_id = e.user_id AND c.key = 'local:proposal:' || e.proposal_id) ORDER BY e.id",
            (store.user_id, *GIT_STATES),
        ).fetchall()
    updates = []
    for r in rows:
        measure = None
        if r["to_state"] in ("kept", "revert_proposed") and r["result"]:
            result = json.loads(r["result"])
            measure = {k: result[k] for k in ("verdict", "before", "after")}
        updates.append({"proposal_id": r["proposal_id"], "request_id": r["request_id"],
                        "from_state": r["from_state"], "to_state": r["to_state"],
                        "at": (r["merged_at"] or r["at"]) if r["to_state"] == "merged" else r["at"],
                        "branch": r["branch"] if r["to_state"] in ("replaying", "applied", "merged") else None,
                        "note": r["note"] if r["to_state"] in ("failed", "kept", "revert_proposed") else None,
                        "measure": measure,
                        "replay": replay_card(json.loads(r["report"])) if r["report"] else None})
    return updates


def _cards(store: SqliteStore) -> dict:
    """The status of each merged rule whose proposal was uploaded: it is read from the nightly data every time,
    and a card that did not change is not sent again (its packet id is the same). In stage B the server runs checks
    1 and 2 for a rule it drafted, so the laptop sends only check 3 for it."""
    from wisen.gardener import after_merge

    with closing(store._connect()) as conn:
        local = {r["key"].removeprefix("local:proposal:") for r in conn.execute(
            "SELECT key FROM cloud_state WHERE user_id = ? AND key LIKE 'local:proposal:%'", (store.user_id,))}
    return {pid: st for pid, st in after_merge.statuses(store, server_checks=stage_b()).items() if pid not in local}


def _card_packet(pid: str, st, who: dict) -> dict:
    from wisen.gardener import after_merge

    server_checks = ({"merged_on": st.merged_on, "watched": st.watched, "right": st.right, "wrong": st.wrong,
                      "alarm": st.alarm} if st.chain_checks_on == "server" else None)
    return after_merge_packet(pid, after_merge.card(st), server_checks=server_checks, **who)


def _metrics(store: SqliteStore) -> list[dict]:
    with closing(store._connect()) as conn:
        return [json.loads(r["doc"]) for r in conn.execute(
            "SELECT doc FROM daily_metrics WHERE user_id = ? ORDER BY date", (store.user_id,))]


async def sync_up(client: CloudClient, store: SqliteStore) -> int:
    """Upload everything that changed since its last upload; the server
    ignores a packet it already holds anyway. Proposals go first, so a day's
    batch is in the inbox before that day's reflection announces it."""
    creds, sent = client.creds, 0
    who = {"user": creds.user_id, "device_id": creds.device_id}
    for p, decided in await asyncio.to_thread(_unsent, store):
        try:
            await client.send_packet(proposal_packet(p.id, p.target, p.payload, p.expires_at, decided=decided,
                                                     **who))
        except EgressRejected as e:
            # It stays local, and so do its moves: recorded once, never retried.
            await asyncio.to_thread(_set, store, f"local:proposal:{p.id}", str(e))
            print(f"[worker] proposal {p.id} stays local: {e}", file=sys.stderr)
            continue
        except Refused as e:
            print(f"[worker] not sent (proposal {p.id}): {e}", file=sys.stderr)
            continue
        await asyncio.to_thread(_set, store, f"sent:proposal:{p.id}", ts(datetime.now(UTC)))
        sent += 1
    stuck: set[str] = set()  # a refused move holds back the later moves of its proposal
    for u in await asyncio.to_thread(_updates, store):
        if u["proposal_id"] in stuck:
            continue
        key = f"sent:update:{u['request_id']}"
        sent += await _upload(client, store, key, lambda u=u: proposal_update_packet(u, **who))
        if await asyncio.to_thread(_get, store, key) is None:
            stuck.add(u["proposal_id"])
    for proposal_id, st in (await asyncio.to_thread(_cards, store)).items():
        sent += await _upload(client, store, f"sent:after_merge:{proposal_id}",
                              lambda proposal_id=proposal_id, st=st: _card_packet(proposal_id, st, who))
    for doc in await asyncio.to_thread(_metrics, store):
        sent += await _upload(client, store, f"sent:metrics:{doc['date']}", lambda doc=doc: metrics_packet(
            doc, **who))
    if stage_b():
        return sent   # the server makes the reflections
    for doc in await store.list_reflections():
        if date := doc.get("date"):
            sent += await _upload(client, store, f"sent:result:{date}", lambda doc=doc: result_packet(doc, **who))
    return sent


# ── 1b. stage B: what the server reflects on ──────────────────────────────────

def local_snapshot() -> list[tuple[str, str | None, str]]:
    """Every file wisen may change, as (target, blob, text). A file whose
    redacted text is over the snapshot cap is left out: the server never
    drafts against a cut-short file."""
    from wisen.gardener.git import GitError
    from wisen.gardener.targets import (
        Refused,
        base_blob,
        editable_files,
        project_repos,
        resolve,
    )
    from wisen.redact import redact

    repos, files, over = project_repos(), [], []
    for name in editable_files(repos):
        try:
            t = resolve(name, repos)
            text = t.current()
            if text is None:
                continue
            if len(redact(text)) > MAX_SNAPSHOT:
                over.append(name)
                continue
            files.append((name, base_blob(t, text), text))
        except (Refused, GitError, UnicodeDecodeError, OSError):
            continue   # not readable as text (a binary skill asset, say)
    if over:
        print(f"[worker] {len(over)} files over {MAX_SNAPSHOT:,} characters left out of the snapshot", file=sys.stderr)
    return files


def _sent_snapshots(store: SqliteStore) -> list[str]:
    with closing(store._connect()) as conn:
        return [r["key"].removeprefix("sent:config:") for r in conn.execute(
            "SELECT key FROM cloud_state WHERE user_id = ? AND key LIKE 'sent:config:%'", (store.user_id,))]


async def snapshot_up(client: CloudClient, store: SqliteStore) -> int:
    """Upload each editable file that changed since its last upload, and say
    once of each that is gone."""
    who, sent = {"user": client.creds.user_id, "device_id": client.creds.device_id}, 0
    files = await asyncio.to_thread(local_snapshot)
    for target, blob, text in files:
        sent += await _upload(client, store, f"sent:config:{target}",
                              lambda t=target, b=blob, x=text: config_snapshot_packet(t, b, x, **who))
    current = {target for target, _, _ in files}
    for target in await asyncio.to_thread(_sent_snapshots, store):
        if target not in current:
            sent += await _upload(client, store, f"sent:config:{target}",
                                  lambda t=target: config_snapshot_packet(t, None, None, **who))
    return sent


def _last_good(store: SqliteStore, source: str, reading: dict | None,
               collected_at: str) -> tuple[dict | None, str | None]:
    """A source's reading this pass, or its last good one kept locally, so a
    source that failed this pass does not blank its rows. Returns the reading
    and when it was collected."""
    key = f"usage:{source}"
    if reading is not None:
        _set(store, key, json.dumps({"collected_at": collected_at, **reading}))
        return reading, collected_at
    raw = _get(store, key)
    if raw is None:
        return None, None
    last = json.loads(raw)
    return {k: v for k, v in last.items() if k != "collected_at"}, last["collected_at"]


def _claude_reading(store: SqliteStore, now: datetime) -> dict | None:
    """Claude usage, fetched at most once per CLAUDE_INTERVAL (longer after a
    429), with the window persisted so restarts respect it."""
    raw = _get(store, "usage:claude:next_at")
    next_at = None
    if raw:
        try:
            next_at = datetime.fromisoformat(raw)
        except ValueError:
            pass
    if next_at is not None and now < next_at:
        return None
    next_at = now + CLAUDE_INTERVAL
    try:
        return claude_usage()
    except ClaudeThrottled as e:
        next_at = now + timedelta(seconds=max(CLAUDE_INTERVAL.total_seconds(), e.retry_after))
        return None
    except Exception:  # noqa: BLE001 - any unexpected error still records the window and fails to None
        return None
    finally:
        _set(store, "usage:claude:next_at", next_at.isoformat())


def _merged_usage(store: SqliteStore) -> dict | None:
    now = datetime.now(UTC)
    collected_at = now.isoformat()
    claude_fresh = _claude_reading(store, now)
    codex_fresh = codex_usage()
    if claude_fresh is None and codex_fresh is None:
        return None
    claude, claude_at = _last_good(store, "claude", claude_fresh, collected_at)
    codex, codex_at = _last_good(store, "codex", codex_fresh, collected_at)
    times = [t for t in (claude_at, codex_at) if t is not None]
    return {
        "collected_at": min(times),
        "claude": claude,
        "codex": codex,
    }


async def usage_up(client: CloudClient, store: SqliteStore) -> None:
    """Upload the subscription usage the dashboard's panel shows (percentages
    and reset times only). When neither Claude nor Codex yields a reading, send
    nothing, so a failed collection never replaces the last good one."""
    try:
        usage = await asyncio.to_thread(_merged_usage, store)
    except Exception as e:  # noqa: BLE001 - a failed collection is retried on the next pass
        print(f"[worker] usage collection failed: {type(e).__name__}: {e}", file=sys.stderr)
        return
    if usage is None:
        return
    try:
        await client.send_packet(usage_packet(usage, user=client.creds.user_id, device_id=client.creds.device_id))
    except (EgressRejected, Refused) as e:
        print(f"[worker] usage not sent: {e}", file=sys.stderr)


async def observe_day(client: CloudClient, store: SqliteStore, day: str, force: bool = False) -> str | None:
    """Run the Observer on `day` and upload its notes, unless no session that
    day is newer than the notes already sent (then return why not). The raw
    sessions stay here; only the notes leave, through the egress gate."""
    from wisen.gardener import after_merge
    from wisen.gardener.loop import record_metrics
    from wisen.ingestion.pipeline import ingest_all, ingest_sessions
    from wisen.llm import get_model
    from wisen.synthesis import agent

    sessions = (await ingest_sessions(day)).day_sessions(day)
    if not sessions:
        return "no new sessions"
    newest = max(s.ended_at.astimezone(UTC) for s in sessions)
    done = await asyncio.to_thread(_get, store, f"observed:{day}")
    if not force and done and datetime.fromisoformat(done) >= newest:
        return "already observed, no session since"
    # When it was last tried, sent or not: `dream_up` waits OBSERVE_EVERY
    # before trying a day again, so a server that refuses or cannot be reached
    # does not cost a model call every pass.
    await asyncio.to_thread(_set, store, f"observed_at:{day}", ts(datetime.now(UTC)))
    yesterday = await agent.load_yesterday(day)
    # The merged rules to watch come from this laptop's own store: it applied, replayed and merged them, so it holds
    # their locked checks. The pass answers stay here: the Observer sees only the question.
    watched = await asyncio.to_thread(after_merge.watched_rules, store, day)
    model = get_model()
    observation = await agent.observe(await ingest_all(day), day, yesterday, model, watched)
    # The watched situations stay on this laptop (the observation packet has no field for them). Code counts them
    # into the card of each merged rule (`_cards`), and only that text goes up.
    mode = config.observer_mode()
    observer_model, prompt_hash = agent.observer_identity(mode, model)
    await store.upsert_observation(day, observation.model_dump(mode="json"), mode=mode, model=observer_model,
                                   prompt_hash=prompt_hash, chunks=1)
    # The verification numbers read transcripts, so they are counted here too.
    await asyncio.to_thread(record_metrics, store, day)
    await client.send_packet(observation_packet(observation, day, user=client.creds.user_id,
                                                device_id=client.creds.device_id))
    await asyncio.to_thread(_set, store, f"observed:{day}", newest.isoformat())
    return None


async def dream_up(client: CloudClient, store: SqliteStore) -> None:
    """Keep the server supplied so it can reflect while this laptop sleeps:
    the editable files, and notes on yesterday and today, each day tried at
    most every OBSERVE_EVERY, since each try is a model call."""
    now = datetime.now(UTC)
    last = await asyncio.to_thread(_get, store, "snapshot_at")
    if last is None or now - datetime.fromisoformat(last) >= SNAPSHOT_EVERY:
        await snapshot_up(client, store)
        await asyncio.to_thread(_set, store, "snapshot_at", ts(now))
    for day in ((now - timedelta(days=1)).date().isoformat(), now.date().isoformat()):
        tried = await asyncio.to_thread(_get, store, f"observed_at:{day}")
        if tried and now - datetime.fromisoformat(tried) < OBSERVE_EVERY:
            continue
        try:
            await observe_day(client, store, day)
        except (Revoked, Unavailable):
            raise
        except Exception as e:  # noqa: BLE001 - a model or network failure is retried on the next pass
            print(f"[worker] observing {day} failed: {type(e).__name__}: {e}", file=sys.stderr)


# ── 3. decisions ──────────────────────────────────────────────────────────────

def _record_drafted(store: SqliteStore, proposal_id: str, proposal: dict) -> None:
    """Keep a copy of a proposal the server's Synthesizer drafted from this
    laptop's files, so the applier can make its branch. It is marked sent, so
    it is never uploaded back."""
    with store.transaction() as conn:
        if conn.execute("SELECT 1 FROM proposals WHERE user_id = ? AND id = ?", (store.user_id, proposal_id)).fetchone():
            return
        payload = {k: proposal[k] for k in ("diff", "rationale", "evidence", "batch", "base_blob", "chain_id")
                   if k in proposal}
        Proposals(store).create_in(conn, proposal["target"], {**payload, "origin": "server"}, f"server:{proposal_id}",
                                   "server", None, proposal_id, expiry_timer=False)
        conn.execute("INSERT INTO cloud_state (user_id, key, value, at) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT (user_id, key) DO NOTHING",
                     (store.user_id, f"sent:proposal:{proposal_id}", "drafted on the server", ts(datetime.now(UTC))))


async def apply_decisions(store: SqliteStore, decisions: list[dict], device_id: str | None = None) -> None:
    """Record the server's decisions locally. Each carries the server's request
    id, so a decision seen twice (a replayed feed) changes nothing. A proposal
    the server drafted comes with its content: the laptop whose files it
    changes records it when it is approved, and every other decision on it
    (another laptop's, or not approved) is the server's alone."""
    from wisen.gardener.loop import on_decided

    proposals = Proposals(store)
    for d in decisions:
        if drafted := d.get("proposal"):
            if d["state"] != "approved" or drafted.get("device_id") != device_id:
                continue
            await asyncio.to_thread(_record_drafted, store, d["proposal_id"], drafted)
        try:
            if d["state"] in DECISIONS:
                await proposals.decide(d["proposal_id"], d["state"], request_id=d["request_id"],
                                       actor=d["actor"], note=d["note"])
            else:
                await proposals.transition(d["proposal_id"], "proposed", d["state"], request_id=d["request_id"],
                                           actor=d["actor"], note=d["note"])
        except (IllegalTransition, ValueError) as e:
            print(f"[worker] decision on {d['proposal_id']} not recorded: {e}", file=sys.stderr)
        # A job parked on this proposal (ctx.wait) resumes with the decision.
        await get_engine().signal(f"proposal:{d['proposal_id']}", {"state": d["state"], "note": d["note"]})
        # An approval queues the applier; a run with nothing left undecided resumes.
        await on_decided(store, get_engine(), d["proposal_id"])


# ── 4. device jobs ────────────────────────────────────────────────────────────

async def _synthesize(client: CloudClient, store: SqliteStore, args: dict) -> dict | None:
    from wisen.synthesis.job import Skipped, synthesize_day

    # The day's one local job (request id daily-synthesis:<date>): a run the
    # laptop already started resumes from its last checkpoint. A day with
    # nothing new is left alone, and the job status says so, unless the owner
    # asked for the day from the dashboard (`force`).
    job = await synthesize_day(args["date"], force=args.get("force", False))
    if isinstance(job, Skipped):
        print(f"[worker] synthesize {job.date} skipped: {job.reason}")
        await sync_up(client, store)
        return {"skipped": job.reason}
    if job.state != "succeeded":
        raise SynthesisFailed(job.error)
    # The job recorded the day's proposals before it saved the reflection, so
    # they arrive with the morning reflection.
    await sync_up(client, store)
    return None


async def _publish(client: CloudClient, store: SqliteStore, args: dict) -> dict:
    """The owner's "Push & create PR": push the applied branch and open its
    pull request here, where the repo and the gh login are. The link goes
    back in the job status."""
    from wisen.gardener.publisher import publish

    return {"pr_url": await asyncio.to_thread(publish, store, args["proposal_id"])}


async def _observe(client: CloudClient, store: SqliteStore, args: dict) -> dict | None:
    """Stage B: the server wants fresh notes on a day before it synthesizes
    it. Its latest reflection before that day is the Observer's baseline, and
    is kept here too, so later notes compare against it."""
    if not stage_b():
        raise StageBOff('set [cloud].stage = "b" (WISEN_CLOUD_STAGE=b) to send the Observer\'s notes')
    if previous := (args.get("context") or {}).get("previous"):
        await store.upsert_reflection(previous)
    reason = await observe_day(client, store, args["date"], force=args.get("force", False))
    if reason:
        print(f"[worker] observe {args['date']} skipped: {reason}")
    await sync_up(client, store)
    return {"skipped": reason} if reason else None


async def _answer(client: CloudClient, store: SqliteStore, args: dict) -> None:
    """A question from Telegram: the chat agent answers it here, from
    reflections, or also from the raw history for /search (kind `search`).
    Only the written answer leaves, as an answer packet."""
    from wisen.chat import agent as chat

    text = await chat.answer(args["question"], raw_search=args["kind"] == "search")
    await client.send_packet(answer_packet(args["job_id"], text, user=client.creds.user_id,
                                           device_id=client.creds.device_id))


HANDLERS = {"synthesize": _synthesize, "publish": _publish, "observe": _observe,
            "ask": _answer, "search": _answer}


async def _heartbeat(client: CloudClient, job_id: str) -> None:
    while True:
        await asyncio.sleep(LEASE.total_seconds() / 3)
        try:
            await client.heartbeat(job_id)
        except Refused:
            return  # the lease moved on; finishing will be refused too
        except Unavailable:
            continue  # keep working; the lease may still hold when the server is back


async def run_device_job(client: CloudClient, store: SqliteStore, job: dict) -> str:
    """Run one leased device job and report how it ended. Returns the state."""
    started = datetime.now(UTC)
    beat = asyncio.create_task(_heartbeat(client, job["id"]))
    error, outcome = None, None
    try:
        handler = HANDLERS.get(job["kind"])
        if handler is None:
            raise UnknownJobKind(job["kind"])
        args = {**job["args"], **({"context": job["context"]} if job.get("context") else {})}
        if job["kind"] in ("ask", "search"):
            args |= {"job_id": job["id"], "kind": job["kind"]}  # the answer packet names its job
        outcome = await handler(client, store, args)   # extra job status fields, if any
    except Revoked:
        raise
    except Exception as e:  # noqa: BLE001 - every failure is reported; the server retries
        error = type(e).__name__
        print(f"[worker] {job['kind']} job failed: {error}: {e}", file=sys.stderr)
    finally:
        beat.cancel()
        with suppress(asyncio.CancelledError):
            await beat
    state = "failed" if error else "succeeded"
    status = job_status_packet({
        "job_id": job["id"], "kind": job["kind"], "state": state, "error_class": error,
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        **(outcome or {}),
    }, user=client.creds.user_id, device_id=client.creds.device_id)
    try:
        await client.finish(job["id"], status)
    except Refused as e:
        print(f"[worker] {job['kind']} job result not accepted: {e}", file=sys.stderr)
    return state


# ── the loop ──────────────────────────────────────────────────────────────────

async def tend(store: SqliteStore, engine: JobEngine) -> None:
    """Check applied proposal branches for a merge (which sets the measure timer)."""
    from wisen.gardener.applier import detect_merges

    moved = await asyncio.to_thread(detect_merges, store, Proposals(store, engine.clock))
    if moved:
        engine.wake()


async def drain(engine: JobEngine) -> None:
    """Run every local job that is due now."""
    while await engine.run_once():
        pass


async def run_local(store: SqliteStore) -> None:
    """Local-only mode: the laptop's job engine (proposal timers included)
    and merge checks, with no server."""
    engine = get_engine()
    local = asyncio.create_task(engine.run_forever())
    try:
        while True:
            await tend(store, engine)
            await asyncio.sleep(SYNC_EVERY)
    finally:
        local.cancel()


async def run(creds: Credentials, store: SqliteStore, *, http=None, once: bool = False) -> None:
    """Poll forever (or one pass with `once`, which does not wait). Returns
    when the server revokes this device's token."""
    engine = get_engine()
    local = None if once else asyncio.create_task(engine.run_forever())
    try:
        await _poll_loop(creds, store, engine, http, once)
    finally:
        if local:
            local.cancel()


async def _poll_loop(creds: Credentials, store: SqliteStore, engine: JobEngine, http, once: bool) -> None:
    cursor = int(await asyncio.to_thread(_get, store, "decisions_cursor") or 0)
    last_sync, backoff = float("-inf"), 1.0
    async with CloudClient(creds, http) as client:
        while True:
            try:
                if once or time.monotonic() - last_sync >= SYNC_EVERY:
                    await tend(store, engine)
                    await sync_up(client, store)
                    await usage_up(client, store)
                    if stage_b():
                        await dream_up(client, store)
                    last_sync = time.monotonic()
                reply = await client.poll(cursor, wait=0 if once else POLL_WAIT)
                if reply["decisions"]:
                    await apply_decisions(store, reply["decisions"], creds.device_id)
                    cursor = reply["cursor"]
                    await asyncio.to_thread(_set, store, "decisions_cursor", str(cursor))
                if once:
                    await drain(engine)
                if reply["job"]:
                    await run_device_job(client, store, reply["job"])
                backoff = 1.0
            except Revoked as e:
                print(f"[worker] {e}", file=sys.stderr)
                return
            except (Unavailable, Refused) as e:
                if once:
                    raise
                print(f"[worker] {e}; retrying in {backoff:.0f}s", file=sys.stderr)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_CAP)
            if once:
                return
