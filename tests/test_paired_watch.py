"""
The watch list on a paired laptop (stage B). The laptop's Observer gets the merged rules to watch, its watched
situations pass the evidence check on the laptop, and they count on the card the server shows. Faked laptop sessions
and model, a real server mailbox, no network, nothing outside the temp dir. Run from the repo root:
  python3 -m tests.test_paired_watch

Where things live in stage B (the reason the laptop builds the list itself): the replay that locks a rule's yes or
no check runs on the laptop, so the checks and their pass answers are born there and the server never holds them. The
laptop therefore keeps its watched situations, counts them against the pass answers, and sends only the card text
(an after_merge packet), as on a single laptop.
"""
import asyncio
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

_TMP = Path(tempfile.mkdtemp(prefix="wisen-paired-watch-"))
ENV = {"WISEN_USER_ID": "local", "WISEN_EGRESS_LOG": str(_TMP / "egress.log"),
       "WISEN_ROOT_DIR": str(_TMP / "home"), "GIT_SCAN_DIRS": str(_TMP / "dev"), "WISEN_OBSERVER_MODE": "full",
       "WISEN_REPLAY": "off"}

from wisen import egress
from wisen import store as store_mod
from wisen.cloud import worker
from wisen.cloud.mailbox import Mailbox
from wisen.gardener import after_merge
from wisen.gardener import loop as gardener_loop
from wisen.ingestion import pipeline
from wisen.ingestion.normalizer import NormalizedSession, SessionMetadata, Turn
from wisen.ingestion.pipeline import IngestResult
from wisen.packets import receive
from wisen.synthesis import agent, search_observer
from wisen.synthesis.schema import DayObservation

DAY = "2026-12-11"
MERGED = "2026-12-10T12:00:00+00:00"
PID = "a1b2c3d4" + "0" * 24
QUESTION = "Did the agent offer CANARY_NARROWER options before it planned?"
PASS_ANSWER = "yes"
TURNS = ["fix the login test", "now the signup test", "and the reset test", "then the invite test", "last, the logout test"]
ANSWERS = ["yes", "yes", "yes", "no", "no"]    # right 3, wrong 2 against a pass answer of "yes"


def run(coro):
    return asyncio.run(coro)


@contextmanager
def _sandbox():
    """The environment and the module switches put back afterwards: pytest runs every test file in one process."""
    env = dict(os.environ)
    swaps = [(agent, "_generate"), (pipeline, "ingest_all"), (pipeline, "ingest_sessions"), (store_mod, "_store"),
             (gardener_loop, "record_metrics"), (search_observer, "TRACE_DIR")]
    saved = [(o, n, getattr(o, n)) for o, n in swaps]
    os.environ.update({**ENV, "WISEN_DB_PATH": str(Path(tempfile.mkdtemp(dir=_TMP)) / "laptop.db")})
    search_observer.TRACE_DIR = Path(tempfile.mkdtemp())
    store_mod._store = None
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(env)
        for o, n, v in saved:
            setattr(o, n, v)


def _session() -> NormalizedSession:
    at = datetime.fromisoformat(f"{DAY}T12:00:00+00:00")
    turns = []
    for i, text in enumerate(TURNS):
        turns += [Turn(role="user", content=text, timestamp=at + timedelta(minutes=2 * i)),
                  Turn(role="assistant", content="Done.", timestamp=at + timedelta(minutes=2 * i + 1))]
    return NormalizedSession(session_id="s1", source="claude-code", project_path="/w/demo", project_name="demo", date=DAY,
                             started_at=at, ended_at=at + timedelta(minutes=2 * len(TURNS)), turns=turns,
                             metadata=SessionMetadata(total_turns=len(turns), user_turns=len(TURNS),
                                                      assistant_turns=len(TURNS), session_length_minutes=10),
                             raw_source_path="x")


def _merged_rule(store) -> None:
    """A rule the laptop applied and merged, whose replay (run here) locked one targeted check."""
    report = {"verdict": "better", "cases": [{"case_id": "c1", "cohort": "targeted",
                                              "check": {"question": QUESTION, "pass_answer": PASS_ANSWER}}]}
    payload = {"diff": "+Offer narrower options.\n", "rationale": "The agent planned first.", "origin": "server"}
    with store.transaction() as conn:
        conn.execute("INSERT INTO proposals (id, user_id, target, state, payload, expires_at, created_at, updated_at) "
                     "VALUES (?, 'local', 'demo:CLAUDE.md', 'merged', ?, NULL, ?, ?)", (PID, json.dumps(payload), MERGED, MERGED))
        conn.execute("INSERT INTO proposal_git (proposal_id, user_id, git_dir, work_tree, path, branch, base_commit, "
                     "commit_sha, applied_at, merged_at) VALUES (?, 'local', '', '/w', 'CLAUDE.md', 'b', 'x', 'y', ?, ?)",
                     (PID, MERGED, MERGED))
        conn.execute("INSERT INTO proposal_replays (proposal_id, user_id, verdict, report, at) VALUES (?, 'local', 'better', ?, ?)",
                     (PID, json.dumps(report), MERGED))
        # The server drafted it: this laptop keeps its copy and never sends it back.
        conn.execute("INSERT INTO cloud_state (user_id, key, value, at) VALUES ('local', ?, 'drafted on the server', ?)",
                     (f"sent:proposal:{PID}", MERGED))


class FakeClient:
    """The laptop's link to the server: every packet goes through the egress gate, then the server's own check on
    receipt, then into a real mailbox."""

    def __init__(self, mailbox: Mailbox):
        self.mailbox, self.sent = mailbox, []
        self.creds = SimpleNamespace(user_id="vela", device_id="dev1")

    async def send_packet(self, packet: dict) -> dict:
        wire = json.loads(egress.prepare(packet, "test-server"))
        self.mailbox._store_packet("vela", "dev1", receive(wire, self.mailbox.accepted))
        self.sent.append(wire)
        return {}


def test_a_paired_laptop_watches_merged_rules_and_the_server_counts_them():
    prompts = []

    async def generate(system_prompt, user_prompt, output_type, model):
        prompts.append(user_prompt)
        (watch_id,) = re.findall(r"watch_id: (\S+)", user_prompt)
        marked = re.findall(r"\[user-turn-id (\w+)\]\nYou: (.*)", user_prompt)
        assert len(marked) == len(TURNS)
        items = [{"watch_id": watch_id, "turn_id": tid, "quote": text, "answer": a}
                 for (tid, text), a in zip(marked, ANSWERS, strict=True)]
        items += [{"watch_id": watch_id, "turn_id": marked[0][0], "quote": "CANARY_NOT_IN_THE_TURN", "answer": "no"},   # quote not in the turn
                  {"watch_id": "ffffffff-c9", "turn_id": marked[0][0], "quote": marked[0][1], "answer": "no"}]         # not on the list
        return DayObservation.model_validate({
            "mood_signals_user": "u", "mood_signals_agent": "a", "topics_raw": ["tests"], "commit_drift": "none",
            "friction_observed": [], "yesterday_recs_followed": [], "yesterday_recs_ignored": [], "day_summary": "s",
            "key_moments": [], "watched_situations": items})

    async def ingest(day):
        return IngestResult(sessions=[_session()])

    from wisen import llm
    with _sandbox():
        agent._generate = generate
        pipeline.ingest_all = pipeline.ingest_sessions = ingest
        gardener_loop.record_metrics = lambda *a, **k: 0
        llm_model = llm.get_model
        llm.get_model = lambda: "test:model"
        try:
            store = store_mod.get_store()
            _merged_rule(store)
            server_path = Path(tempfile.mkdtemp(dir=_TMP)) / "server.db"
            server = Mailbox(server_path, sender=None, stage="b")
            client = FakeClient(server)

            assert run(worker.observe_day(client, store, DAY)) is None

            # The Observer was given the watch list: the rule, why and the question, never the pass answer.
            (prompt,) = prompts
            assert f"watch_id: {PID[:8]}-c1" in prompt and QUESTION in prompt and "Offer narrower options" in prompt
            assert "pass_answer" not in prompt and "pass answer" not in prompt.lower() and "pass =" not in prompt

            # The evidence check ran on the laptop: the bad quote and the unlisted watch id are gone.
            row = run(store.get_observation(DAY))
            situations = row["observation"]["watched_situations"]
            assert [s["answer"] for s in situations] == ANSWERS
            assert all(s["watch_id"] == f"{PID[:8]}-c1" and s["quote"] in TURNS for s in situations)

            # The observation packet carries no situation, no check and no quote of one.
            (packet,) = [p for p in client.sent if p["packet_type"] == "observation"]
            assert "watched_situations" not in packet and QUESTION not in json.dumps(packet)

            # The next sync sends the card: code counted the situations against the pass answer.
            assert run(worker.sync_up(client, store)) >= 1
            (card_packet,) = [p for p in client.sent if p["packet_type"] == "after_merge"]
            assert card_packet["proposal_id"] == PID
            expected = "Came up 5 times since the merge: right 3, wrong 2."
            assert server.inbox_details("vela")[PID]["after_merge"].startswith(expected), server.inbox_details("vela")

            # Nothing that stays on the laptop reached the server: not the check, not the pass answer, not a quote.
            server_db = b"".join(p.read_bytes() for p in server_path.parent.glob(server_path.name + "*"))
            on_wire = json.dumps(client.sent) + server_db.decode("utf-8", "replace")
            for secret in ("CANARY_NARROWER", "pass_answer", "CANARY_NOT_IN_THE_TURN", *TURNS):
                assert secret not in on_wire, secret
        finally:
            llm.get_model = llm_model
    print("✓ paired laptop: the Observer gets the watch list without the pass answer; the situations pass the "
          "evidence check here and count on the server's card")


def test_a_rule_merged_on_the_day_is_not_watched_that_day():
    with _sandbox():
        store = store_mod.get_store()
        _merged_rule(store)
        assert after_merge.watched_rules(store, after_merge.merge_day(MERGED)) == []
        assert [w.watch_id for w in after_merge.watched_rules(store, DAY)] == [f"{PID[:8]}-c1"]
    print("✓ paired laptop: the watch list holds a merged rule from the day after its merge")


if __name__ == "__main__":
    test_a_paired_laptop_watches_merged_rules_and_the_server_counts_them()
    test_a_rule_merged_on_the_day_is_not_watched_that_day()
    print("\nall paired-watch tests passed")
