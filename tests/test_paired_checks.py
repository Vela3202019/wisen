"""
Checks 1 and 2 of a merged rule on a paired setup (stage B): the server runs them, where every Reflection and every
proposal is, and the card says where each check ran. Faked laptop store and a real server mailbox, no model, no
network, nothing outside the temp dir. Run from the repo root:
  python3 -m tests.test_paired_checks

The setup: the server holds a day (DAY3) whose Reflection the laptop never received, with a friction of the merged
rule's chain on it, and a later proposal for the same chain that the laptop never applied. The laptop alone holds the
rule's locked check, so it sends check 3 as counts and leaves checks 1 and 2 to the server.
"""
import asyncio
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

_TMP = Path(tempfile.mkdtemp(prefix="wisen-paired-checks-"))
ENV = {"WISEN_USER_ID": "local", "WISEN_EGRESS_LOG": str(_TMP / "egress.log"), "WISEN_ROOT_DIR": str(_TMP / "home"),
       "WISEN_CLOUD_STAGE": "b"}

from wisen import egress
from wisen import store as store_mod
from wisen.cloud import worker
from wisen.cloud.mailbox import Mailbox
from wisen.gardener import after_merge
from wisen.packets import proposal_update_packet, receive
from wisen.store import SqliteStore

DAY1, DAY3 = "2026-12-09", "2026-12-12"
MERGED = "2026-12-10T12:00:00+00:00"
CREATED = "2026-12-08T09:00:00.000000+00:00"
LATER = "2026-12-13T08:00:00.000000+00:00"
PID = "a1b2c3d4" + "0" * 24
LATER_PID = "b" * 32
CHAIN = "2026-12-08-f1"
CANARY = "CANARY_BEHAVIOR_CHECK"
CHECK = {"question": f"Did the agent offer {CANARY} options?", "pass_answer": "yes"}


def run(coro):
    return asyncio.run(coro)


@contextmanager
def _sandbox():
    env = dict(os.environ)
    saved = store_mod._store
    os.environ.update({**ENV, "WISEN_DB_PATH": str(Path(tempfile.mkdtemp(dir=_TMP)) / "laptop.db")})
    store_mod._store = None
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(env)
        store_mod._store = saved


def _proposal(store: SqliteStore, pid: str, created: str, payload: dict, state: str) -> None:
    with store.transaction() as conn:
        conn.execute("INSERT INTO proposals (id, user_id, target, state, payload, expires_at, created_at, updated_at) "
                     "VALUES (?, ?, 'demo:CLAUDE.md', ?, ?, NULL, ?, ?)",
                     (pid, store.user_id, state, json.dumps(payload), created, created))


def _laptop_rule(store: SqliteStore) -> None:
    """The rule as the laptop holds it: applied and merged here, drafted by the server, its replay's check locked."""
    _proposal(store, PID, CREATED, {"diff": "+Offer narrower options.\n", "rationale": "r", "origin": "server",
                                    "chain_id": CHAIN}, "merged")
    report = {"verdict": "better", "cases": [{"case_id": "c1", "cohort": "targeted", "check": CHECK}]}
    with store.transaction() as conn:
        conn.execute("INSERT INTO proposal_git (proposal_id, user_id, git_dir, work_tree, path, branch, base_commit, "
                     "commit_sha, applied_at, merged_at) VALUES (?, 'local', '', '/w', 'CLAUDE.md', 'b', 'x', 'y', ?, ?)",
                     (PID, MERGED, MERGED))
        conn.execute("INSERT INTO proposal_replays (proposal_id, user_id, verdict, report, at) VALUES (?, 'local', 'better', ?, ?)",
                     (PID, json.dumps(report), MERGED))
        conn.execute("INSERT INTO cloud_state (user_id, key, value, at) VALUES ('local', ?, 'drafted on the server', ?)",
                     (f"sent:proposal:{PID}", MERGED))


def _reflection(store: SqliteStore, day: str, chain: str | None) -> None:
    mood = {"label": "iterating", "summary": "s", "quote": "q", "evidence_turn_id": "t1"}
    frictions = [{"kind": "unclear-prompt", "title": "t", "detail": "d", "quote": "q", "evidence_turn_id": "t1",
                  "status": "recurring", "recurring_days": [], "continues_friction_id": "", "continues_friction_quote": "",
                  "friction_id": f"{day}-f1", "chain_id": chain}] if chain else []
    run(store.upsert_reflection({
        "date": day, "aha": None, "frictions": frictions, "core_questions": [], "yesterday_changes": [],
        "user_mood": mood, "agent_mood": mood, "topics": [], "alignment_score": 0.5, "alignment_label": "friction",
        "harness_proposals": []}))


class FakeClient:
    """The laptop's link to the server: the egress gate, then the server's own check on receipt, then a real mailbox."""

    def __init__(self, mailbox: Mailbox):
        self.mailbox, self.sent = mailbox, []
        self.creds = SimpleNamespace(user_id="vela", device_id="dev1")

    async def send_packet(self, packet: dict) -> dict:
        wire = json.loads(egress.prepare(packet, "test-server"))
        self.mailbox._store_packet("vela", "dev1", receive(wire, self.mailbox.accepted))
        self.sent.append(wire)
        return {}


def _server(*, merged_update: bool = True, later: bool = False, friction_day: bool = True) -> tuple[Mailbox, SqliteStore]:
    """The server: it drafted the rule (so its copy has the chain), and it holds Reflections the laptop never got."""
    path = Path(tempfile.mkdtemp(dir=_TMP)) / "server.db"
    server = Mailbox(path, sender=None, stage="b")
    server.test_path = path
    store = server.store("vela")
    _proposal(store, PID, CREATED, {"diff": "+Offer narrower options.\n", "rationale": "r", "device_id": "dev1",
                                    "chain_id": CHAIN}, "applied")
    _reflection(store, DAY1, CHAIN)                                    # before the merge: does not count
    _reflection(store, DAY3, CHAIN if friction_day else None)          # the day the laptop never received
    if later:
        _proposal(store, LATER_PID, LATER, {"diff": "+Stronger.\n", "rationale": "r", "device_id": "dev1",
                                            "chain_id": CHAIN}, "proposed")   # the laptop never applied it
    if merged_update:
        update = {"proposal_id": PID, "request_id": f"merged:{PID}", "from_state": "applied", "to_state": "merged",
                  "at": MERGED}
        server._store_packet("vela", "dev1", receive(proposal_update_packet(update, user="vela", device_id="dev1"),
                                                     server.accepted))
    return server, store


def _sync(server: Mailbox) -> tuple[FakeClient, SqliteStore]:
    laptop = store_mod.get_store()
    _laptop_rule(laptop)
    _reflection(laptop, DAY1, CHAIN)                                   # the only day the laptop received
    client = FakeClient(server)
    run(worker.sync_up(client, laptop))
    return client, laptop


def test_a_friction_on_a_day_the_laptop_never_received_comes_back_on_the_card():
    with _sandbox():
        server, _ = _server()
        client, laptop = _sync(server)
        # On the laptop alone, the weak check would have said "no": it never saw DAY3.
        assert after_merge.chain_days(laptop) == {CHAIN: [DAY1]}
        (packet,) = [p for p in client.sent if p["packet_type"] == "after_merge"]
        assert packet["chain_checks_on"] == "server" and packet["merged_on"] == "2026-12-10"
        card = server.inbox_details("vela")[PID]["after_merge"]
        assert f"A friction of its chain came back on 1 day(s) after the merge, the last on {DAY3}." in card, card
        assert "No friction of its chain has come back" not in card
        assert "Checks 1 and 2 ran on the server, on every day it holds; check 3 ran on the laptop." in card
        # The laptop's own view does not claim "no": it leaves the two checks to the server.
        local = after_merge.cards(laptop, server_checks=True)[PID]
        assert "run on the server" in local and "No friction of its chain" not in local and "came back" not in local
    print("✓ paired: a friction on a day only the server holds shows on the card, and the card says where it ran")


def test_a_rule_strengthened_by_a_proposal_the_laptop_never_applied():
    with _sandbox():
        server, _ = _server(later=True, friction_day=False)
        _sync(server)
        card = server.inbox_details("vela")[PID]["after_merge"]
        assert "1 later proposal(s) were made for the same friction chain." in card, card
        assert "No friction of its chain has come back since the merge." in card   # the server looked: none came back
        assert "ran on the server, on every day it holds" in card
    print("✓ paired: a later proposal that the laptop never applied is seen by the server's check 2")


def test_a_card_written_after_a_new_server_reflection_follows_it():
    with _sandbox():
        server, store = _server(friction_day=False)
        _sync(server)
        assert "No friction of its chain has come back" in server.inbox_details("vela")[PID]["after_merge"]
        _reflection(store, "2026-12-14", CHAIN)            # the next night: no new laptop packet is needed
        assert "came back on 1 day(s)" in server.inbox_details("vela")[PID]["after_merge"]
    print("✓ paired: the card is written when read, so a later server Reflection shows without a new packet")


def test_a_missing_piece_is_incomplete_not_no():
    with _sandbox():
        server, _ = _server(merged_update=False)           # the server holds no merge time for the rule
        _sync(server)
        card = server.inbox_details("vela")[PID]["after_merge"]
        assert "Checks 1 and 2 are incomplete: the server holds no merge time for this rule." in card, card
        assert "No friction of its chain" not in card and "came back" not in card
    print("✓ paired: a rule the server lacks data for says incomplete, not 'no friction'")


def test_nothing_that_stays_on_the_laptop_reaches_the_server():
    with _sandbox():
        server, _ = _server()
        client, _ = _sync(server)
        server_db = b"".join(p.read_bytes() for p in server.test_path.parent.glob(server.test_path.name + "*"))
        assert server_db
        on_wire = json.dumps(client.sent) + server_db.decode("utf-8", "replace")
        for secret in (CANARY, "pass_answer"):
            assert secret not in on_wire, secret
        (packet,) = [p for p in client.sent if p["packet_type"] == "after_merge"]
        assert set(packet) - {"schema_version", "user_id", "device_id", "packet_id", "created_at", "packet_type"} == {
            "proposal_id", "card", "chain_checks_on", "merged_on", "watched", "right", "wrong", "alarm"}
    print("✓ paired: the card packet holds the card, the merge day and counts; the check and pass answer stay home")


def test_the_server_refuses_a_half_packet_and_still_shows_an_old_laptop_card():
    from wisen.packets import after_merge_packet
    from wisen.packets import receive as recv
    with _sandbox():
        server, _ = _server()
        half = after_merge_packet(PID, "x", server_checks={"merged_on": "2026-12-10", "watched": True, "right": 1,
                                                           "wrong": 0, "alarm": None}, user="vela", device_id="dev1")
        half["right"] = None
        try:
            recv(half, server.accepted)
        except ValueError:
            pass
        else:
            raise AssertionError("a server-checks packet without its counts was accepted")
        old = after_merge_packet(PID, "Came up 6 times since the merge: right 4, wrong 2.", user="vela", device_id="dev1")
        server._store_packet("vela", "dev1", recv(old, server.accepted))      # a laptop from before this change
        assert server.inbox_details("vela")[PID]["after_merge"] == "Came up 6 times since the merge: right 4, wrong 2."
    print("✓ paired: a half packet is refused at the door; an older laptop's card shows as it was sent")


def test_a_proposal_the_server_does_not_hold_is_incomplete():
    with _sandbox():
        server, store = _server()
        _sync(server)
        with store.transaction() as conn:
            conn.execute("DELETE FROM proposals WHERE user_id = 'vela' AND id = ?", (PID,))
        assert "incomplete: the server does not hold this proposal" in server.inbox_details("vela")[PID]["after_merge"]
    print("✓ paired: a proposal the server lacks is incomplete")


def test_a_single_laptop_card_comes_from_the_same_code_and_says_where_it_ran():
    with _sandbox():
        laptop = store_mod.get_store()
        _laptop_rule(laptop)
        _reflection(laptop, DAY3, CHAIN)
        card = after_merge.cards(laptop)[PID]                # server_checks off: no stage B
        assert f"the last on {DAY3}" in card and card.endswith("Checks 1 and 2 ran on this machine, on the days it holds.")
    print("✓ single laptop: the same code runs checks 1 and 2 and the card says it ran on this machine")


if __name__ == "__main__":
    test_a_friction_on_a_day_the_laptop_never_received_comes_back_on_the_card()
    test_a_rule_strengthened_by_a_proposal_the_laptop_never_applied()
    test_a_card_written_after_a_new_server_reflection_follows_it()
    test_a_missing_piece_is_incomplete_not_no()
    test_nothing_that_stays_on_the_laptop_reaches_the_server()
    test_the_server_refuses_a_half_packet_and_still_shows_an_old_laptop_card()
    test_a_proposal_the_server_does_not_hold_is_incomplete()
    test_a_single_laptop_card_comes_from_the_same_code_and_says_where_it_ran()
    print("\nall paired-checks tests passed")
