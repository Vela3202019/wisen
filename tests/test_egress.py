"""
Canary egress test: a reflection document carrying marker strings in fields that
are not on the CloudReflection allow-list is exported, and no marker may appear
in the JSON that leaves the machine. Allow-listed fields (evidence quotes too)
must round-trip. Also covers the egress gate: redaction, rejection of anything
off the packet schema, length caps and the content-free egress log.
No store needed.
Run: python3 -m tests.test_egress
"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

_TMP = tempfile.mkdtemp()
os.environ["WISEN_EGRESS_LOG"] = str(Path(_TMP) / "egress.log")  # never the real log

from wisen import egress
from wisen.export import export_reflections
from wisen.packets import PACKETS, observation_packet, result_packet, usage_packet
from wisen.redact import redact
from wisen.synthesis.schema import CloudReflection, DayObservation, Reflection

ENVELOPE = {"packet_type", "schema_version", "user_id", "device_id", "packet_id", "created_at"}
FAKE_KEY = "sk-ant-api03-Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmNb"
ABS_PATH = "/Users/alice/clients/acme/secret_plan.py"
EMAIL = "alice@acme-corp.com"

QUOTE = "why does the hook fire twice?"

MARKERS = [
    "CANARY_TOP_LEVEL_EXTRA",
    "CANARY_LEGACY_KEY",
    "CANARY_KEY_MOMENT_QUOTE",
    "CANARY_DAY_SUMMARY",
    "CANARY_RAW_METADATA",
    "CANARY_NESTED_EXTRA",
    "CANARY_REMOVED_FIELD",
]


def _reflection() -> dict:
    mood = {"label": "iterating", "summary": "small loops", "quote": QUOTE, "evidence_turn_id": "t1"}
    return {
        "date": "2026-10-17",
        "aha": {"title": "One hook, two files", "detail": "One hook ran from two settings files.",
                "quote": QUOTE, "evidence_turn_id": "t1"},
        "frictions": [{"kind": "config-conflict", "title": "Two hooks", "detail": "The hook ran twice.",
                       "quote": QUOTE, "evidence_turn_id": "t1", "status": "recurring",
                       "recurring_days": ["2026-10-15", "2026-10-16"],
                       "friction_id": "2026-10-17-f1", "chain_id": "2026-10-15-f1",
                       "continues_friction_id": "2026-10-16-f1", "continues_friction_quote": QUOTE}],
        "core_questions": [{"question": "Is the hook registered twice?", "why_now": "It ran twice again.",
                            "first_seen": "2026-10-15", "status": "continuing",
                            "quote": QUOTE, "evidence_turn_id": "t1"}],
        "yesterday_changes": [{"change": "Remove one hook.", "happened": False}],
        "user_mood": mood,
        "agent_mood": {**mood, "label": "confident"},
        "topics": [{"topic": "hooks", "weight": 0.8, "is_new": True}],
        "alignment_score": 0.7,
        "alignment_label": "mild-friction",
        "harness_proposals": [
            {"about": "Two hooks", "needs_change": True, "reason": "It ran twice on three days.",
             "target": "file", "target_file": "demo:CLAUDE.md", "scope_reason": "Every task here registers hooks.",
             "change": None, "evidence": [{"date": "2026-10-17", "quote": QUOTE}]},
            {"about": "Two hooks", "needs_change": True, "reason": "You start the agent before you read the log.",
             "target": "owner", "target_file": None, "scope_reason": None, "change": "Read the hook log first.",
             "evidence": [{"date": "2026-10-16", "quote": QUOTE}]},
            {"about": "A slow build", "needs_change": False, "reason": "One-off.",
             "target": None, "target_file": None, "scope_reason": None, "change": None, "evidence": []},
        ],
    }


def _poisoned_doc() -> dict:
    doc = _reflection()
    doc["_id"] = "CANARY_RAW_METADATA"
    doc["synthesized_at"] = datetime.now(UTC)
    doc["notes"] = "CANARY_TOP_LEVEL_EXTRA"
    doc["raw_transcript"] = "CANARY_LEGACY_KEY"
    doc["observation"] = {
        "key_moments": [{"session_source": "claude-code", "turn_id": "t1", "quote": "CANARY_KEY_MOMENT_QUOTE", "significance": "x"}],
        "day_summary": "CANARY_DAY_SUMMARY",
    }
    doc["key_moments"] = [{"session_source": "codex", "turn_id": "t1", "quote": "CANARY_KEY_MOMENT_QUOTE", "significance": "x"}]
    doc["user_mood"]["raw_prompt"] = "CANARY_NESTED_EXTRA"
    # The exact edit of a file proposal lives in the proposal packet, never in the Reflection's packet.
    doc["harness_proposals"][0]["old_text"] = "CANARY_REMOVED_FIELD"
    doc["harness_proposals"][0]["new_text"] = "CANARY_REMOVED_FIELD"
    doc["frictions"][0]["raw_turn"] = "CANARY_NESTED_EXTRA"
    # An old stored Reflection still holds the fields the Synthesizer no longer writes.
    doc["tldr"] = ["CANARY_REMOVED_FIELD"]
    doc["synthesis_context"] = "CANARY_REMOVED_FIELD"
    doc["insight"] = "CANARY_REMOVED_FIELD"
    doc["your_question"] = {"question": "CANARY_REMOVED_FIELD", "evidence": "x"}
    doc["your_mood"] = {"label": "iterating", "summary": "CANARY_REMOVED_FIELD", "evidence": "x"}
    doc["friction_points"] = [{"type": "config-conflict", "description": "CANARY_REMOVED_FIELD", "evidence": "x"}]
    doc["friction_deltas"] = [{"description": "CANARY_REMOVED_FIELD", "status": "new", "days_persisting": 0}]
    doc["mind_map_nodes"] = [{"topic": "CANARY_REMOVED_FIELD", "weight": 0.5, "is_new": True}]
    doc["acted_on_recommendations"] = ["CANARY_REMOVED_FIELD"]
    doc["ignored_recommendations"] = ["CANARY_REMOVED_FIELD"]
    doc["recommendations"] = [{"target": "claude-md", "action": "CANARY_REMOVED_FIELD", "reason": "x"}]
    doc["mind_map_edges"] = [["CANARY_REMOVED_FIELD", "x"]]
    doc["agent_question"] = {"question": "CANARY_REMOVED_FIELD", "evidence": "x"}
    doc["config_diffs"] = [{"file": "CANARY_REMOVED_FIELD", "change_type": "modified", "summary": "x"}]
    doc["model_usage"] = [{"source": "CANARY_REMOVED_FIELD", "model": "x", "session_count": 1}]
    doc["seven_day_pattern"] = [{"date": "CANARY_REMOVED_FIELD", "alignment_score": 0.5, "alignment_label": "friction"}]
    return doc


class _FakeStore:
    def __init__(self, docs):
        self._docs = docs

    async def list_reflections(self):
        return self._docs


def _export(docs) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        count = asyncio.run(export_reflections(_FakeStore(docs), Path(tmp)))
        assert count == len(docs)
        return "\n".join(p.read_text() for p in sorted(Path(tmp).glob("*.json")))


def test_no_marker_leaves():
    out = _export([_poisoned_doc()])
    leaked = [m for m in MARKERS if m in out]
    assert not leaked, f"leaked: {leaked}"
    assert "synthesized_at" not in out
    print("✓ egress: no canary marker in exported JSON")


def test_allow_listed_fields_round_trip():
    out = json.loads(_export([_poisoned_doc()]))
    assert {k: v for k, v in out.items() if k not in ENVELOPE} == _reflection()
    assert out["packet_type"] == "result" and out["schema_version"] == 1 and out["user_id"]
    assert out["frictions"][0]["quote"] == QUOTE and out["aha"]["evidence_turn_id"] == "t1"
    print("✓ egress: allow-listed fields (incl. evidence quotes) round-trip")


def test_allow_list_is_reflection_fields():
    # Fails when Reflection gains a field: decide whether it may leave the machine,
    # then update CloudReflection (or this test, to keep it local).
    assert set(CloudReflection.model_fields) == set(Reflection.model_fields)
    print("✓ egress: CloudReflection lists exactly the Reflection result fields")


def _sensitive_doc() -> dict:
    doc = _reflection()
    doc["aha"]["detail"] = f"Set ANTHROPIC_API_KEY={FAKE_KEY} before running {ABS_PATH}; ask {EMAIL}."
    doc["frictions"][0]["quote"] = f"why is {FAKE_KEY} rejected?"
    doc["core_questions"][0]["why_now"] = f"Mail {EMAIL} about {ABS_PATH}."
    doc["harness_proposals"][1]["change"] = "Edit /Users/alice/.claude/settings.json"
    doc["harness_proposals"][0]["evidence"][0]["quote"] = f"mail {EMAIL}"
    doc["harness_proposals"][2]["about"] = f"you said: use {FAKE_KEY} and mail {EMAIL}"   # a key-moment quote
    return doc


def test_sensitive_values_never_leave():
    out = _export([_sensitive_doc()])
    for value in (FAKE_KEY, "alice", "/Users/", EMAIL, "acme-corp"):
        assert value not in out, f"leaked: {value}"
    data = json.loads(out)
    assert "<secret>" in data["aha"]["detail"] and "<email>" in data["aha"]["detail"]
    assert "~/clients/acme/secret_plan.py" in data["aha"]["detail"]
    assert "<secret>" in data["frictions"][0]["quote"] and "<email>" in data["core_questions"][0]["why_now"]
    assert data["harness_proposals"][1]["change"] == "Edit ~/.claude/settings.json"
    assert "<email>" in data["harness_proposals"][0]["evidence"][0]["quote"]
    assert "<secret>" in data["harness_proposals"][2]["about"] and "<email>" in data["harness_proposals"][2]["about"]
    print("✓ egress: fake API key, absolute paths and email are scrubbed")


def test_redact_patterns():
    cases = {
        f"key {FAKE_KEY} done": "key <secret> done",
        "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz1234": "OPENAI_API_KEY=<secret>",
        "token ghp_" + "a" * 36: "token <secret>",
        "AKIAIOSFODNN7EXAMPLE in env": "<secret> in env",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY----- after": "<secret> after",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNz": "<secret>",
        "Authorization: Bearer abcdefghijklmnopqrstuv.xyz": "Authorization: Bearer <secret>",
        'password: "hunter2hunter2"': 'password: "<secret>"',
        "postgres://u:pw123456@db.host/x": "postgres://<secret>@db.host/x",
        "https://u:pw123456@example.com/home/page/x": "https://<secret>@example.com~/x",
        f"mail {EMAIL} now": "mail <email> now",
        f"edit {ABS_PATH}": "edit ~/clients/acme/secret_plan.py",
        "on /srv/acme/app/main.py": "on …/main.py",
        "Add /opt/homebrew/bin to PATH; 2>/dev/null": "Add /opt/homebrew/bin to PATH; 2>/dev/null",
        "https://github.com/Vela3202019/wisen/pull/4": "https://github.com/Vela3202019/wisen/pull/4",
        "see https://example.com/home/page/x": "see https://example.com~/x",
        "open file:///Users/alice/notes": "open file://~/notes",
        "/System/Volumes/Data/Users/alice/secret.py": "/System/Volumes/Data~/secret.py",
        "/var/home/alice/proj/x.py": "/var~/proj/x.py",
        "/private/var/root/x": "/private/var~/x",
        "/usr/home/bob/a": "/usr~/a",
        "open vscode://file/Users/alice/proj/x.py:12": "open vscode://file~/proj/x.py:12",
        "cursor://file/Users/alice/a.py": "cursor://file~/a.py",
        "file:///Users/alice/x": "file://~/x",
        "find the /root-cause first": "find the /root-cause first",
        "cd /root/app": "cd ~/app",
        r"C:\Users\alice\proj": r"~\proj",
        "max_tokens=40000000 and tokens: 12345678 used": "max_tokens=40000000 and tokens: 12345678 used",
        "token: 12345678abc": "token: <secret>",
        "the bearer of bad news, and/or 1/2/3": "the bearer of bad news, and/or 1/2/3",
    }
    for text, expected in cases.items():
        assert redact(text) == expected, (text, redact(text))
        assert redact(expected) == expected, f"not idempotent: {expected}"
    print("✓ egress: redaction masks secrets, emails and paths, leaves prose alone")


def test_off_schema_is_rejected():
    packet = result_packet(_reflection())
    rejected = [
        {**packet, "raw_transcript": "CANARY_REJECTED"},                             # top-level field
        {**packet, "user_mood": {**packet["user_mood"], "raw": "CANARY_REJECTED"}},  # nested field
        {**packet, "packet_type": "transcript"},                        # unknown packet
        {**packet, "date": "../../etc/passwd"},                         # not a date
    ]
    for bad in rejected:
        try:
            egress.check(bad)
        except egress.EgressRejected as e:
            assert "CANARY_REJECTED" not in str(e) and "../../" not in str(e)
            continue
        raise AssertionError(f"accepted: {set(bad) - set(packet) or bad['packet_type']}")
    egress.check(packet)
    print("✓ egress: non-allow-listed fields and unknown packets are rejected")


def test_text_is_capped():
    packet = result_packet(_reflection())
    packet["aha"]["detail"] = "a" * 10_000
    out = egress.check(packet)
    assert len(out.aha.detail) == 1000 and out.aha.detail.endswith("…")
    try:  # the receiving end rejects instead of truncating
        type(out).model_validate(packet)
    except ValueError:
        pass
    else:
        raise AssertionError("over-long text accepted without the egress context")
    print("✓ egress: text is truncated on the way out, rejected on the way in")


def test_every_text_field_has_a_max_length():
    def walk(node, where):
        if isinstance(node, dict):
            if node.get("type") == "string" and "enum" not in node and "const" not in node:
                assert "maxLength" in node, f"uncapped text field: {where}"
            for k, v in node.items():
                walk(v, f"{where}.{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{where}[{i}]")

    for name, model in PACKETS.items():
        walk(model.model_json_schema(), name)
    print("✓ egress: every text field in every packet has a max length")


def test_observation_and_usage_packets():
    obs = DayObservation(
        mood_signals_user=f"terse; pasted {FAKE_KEY}", mood_signals_agent="careful",
        topics_raw=["hooks"], key_moments=[{"session_source": "claude-code", "turn_id": "t1", "quote": QUOTE, "significance": "x"}],
        commit_drift="none", friction_observed=[ABS_PATH],
        yesterday_recs_followed=[], yesterday_recs_ignored=[],
        day_summary=f"Mailed {EMAIL}.",
    )
    out = egress.check(observation_packet(obs, "2026-10-17")).model_dump_json()
    for value in (FAKE_KEY, ABS_PATH, EMAIL):
        assert value not in out, f"leaked: {value}"
    assert QUOTE in out
    usage = {"collected_at": "2026-10-18T00:00:00+00:00", "claude": {"five_hour_pct": 12.0}, "codex": None}
    egress.check(usage_packet(usage))
    print("✓ egress: observation and usage packets pass the gate, scrubbed")


def test_an_observation_with_watched_situations_leaves_without_them():
    """The watched situations of merged rules stay on the laptop: they carry the owner's quote and an answer that
    code compares with a locked pass answer. Only the card text made from them leaves."""
    obs = DayObservation(
        mood_signals_user="terse", mood_signals_agent="careful", topics_raw=["hooks"], key_moments=[], commit_drift="none",
        friction_observed=[], yesterday_recs_followed=[], yesterday_recs_ignored=[], day_summary="s",
        watched_situations=[{"watch_id": "a1b2c3d4-c1", "turn_id": "t1", "quote": "CANARY_WATCHED_QUOTE", "answer": "yes"}])
    packet = observation_packet(obs, "2026-10-17", user="vela", device_id="dev1")
    out = egress.check(packet).model_dump_json()
    assert "watched" not in json.dumps(packet) and "CANARY_WATCHED_QUOTE" not in out and "a1b2c3d4-c1" not in out
    try:
        egress.check({**packet, "watched_situations": [{"watch_id": "a1b2c3d4-c1", "answer": "yes"}]})
    except egress.EgressRejected:
        pass
    else:
        raise AssertionError("a watched situation left the machine in an observation packet")
    print("✓ egress: an observation's watched situations stay on the laptop")


def test_packet_id_is_stable_content_hash():
    first, again = result_packet(_reflection()), result_packet(_reflection())
    assert len(first["packet_id"]) == 64 and first["packet_id"] == again["packet_id"]
    datetime.fromisoformat(first["created_at"])
    changed = _reflection()
    changed["aha"]["detail"] = "Something else."
    assert result_packet(changed)["packet_id"] != first["packet_id"]
    obs = DayObservation(
        mood_signals_user="terse", mood_signals_agent="careful", topics_raw=[], key_moments=[],
        commit_drift="none", friction_observed=[],
        yesterday_recs_followed=[], yesterday_recs_ignored=[], day_summary="ok",
    )
    usage = {"collected_at": "2026-10-18T00:00:00+00:00", "claude": None, "codex": None}
    ids = {first["packet_id"], observation_packet(obs, "2026-10-17")["packet_id"], usage_packet(usage)["packet_id"]}
    assert len(ids) == 3
    # the id hashes the redacted content, so it reveals nothing the packet does not
    secret = _reflection()
    secret["aha"]["detail"] = f"key {FAKE_KEY}"
    masked = _reflection()
    masked["aha"]["detail"] = "key <secret>"
    assert result_packet(secret)["packet_id"] == result_packet(masked)["packet_id"]
    for packet in (first, observation_packet(obs, "2026-10-17"), usage_packet(usage)):
        for field in ("packet_id", "created_at"):
            try:
                egress.check({k: v for k, v in packet.items() if k != field})
            except egress.EgressRejected:
                continue
            raise AssertionError(f"{packet['packet_type']} accepted without {field}")
    print("✓ egress: every packet carries a stable content-hash packet_id and created_at")


def test_replay_verdict_leaves_as_counts():
    """The replay agent's verdict goes up with the move that ends the replay. It is counts and a verdict; the
    behavior check, the case turn, the agent's notes and the reason's detail stay on the laptop; the reason is a code."""
    from wisen.packets import proposal_update_packet
    card = {"verdict": "could not test", "reason": "no_targeted_case",
            "cases": [{"cohort": "targeted", "a": [1, 5], "b": [4, 5], "dropped": 0}], "not_built": 1, "runs_used": 10}
    update = {"proposal_id": "a" * 32, "request_id": "replayed:" + "b" * 32, "from_state": "replaying",
              "to_state": "applied", "at": "2026-12-12T10:00:00+00:00", "branch": None, "note": None, "measure": None,
              "replay": card}
    packet = proposal_update_packet(update, user="local")
    assert packet["replay"]["reason"] == "no_targeted_case" and packet["replay"]["cases"][0]["b"] == [4, 5]
    egress.check(packet)
    for free_text in (f"no case could be built; mail {EMAIL}", f"path {ABS_PATH} key {FAKE_KEY}"):
        try:
            proposal_update_packet({**update, "replay": {**card, "reason": free_text}}, user="local")
        except egress.EgressRejected as e:
            assert EMAIL not in str(e) and FAKE_KEY not in str(e)
            continue
        raise AssertionError("a free-text reason left the machine")
    for field, value in (("check", "CANARY_REPLAY_CHECK"), ("notes", "CANARY_REPLAY_NOTES"), ("turn_id", "CANARY_TURN")):
        for bad in ({**card, field: value}, {**card, "cases": [{**card["cases"][0], field: value}]}):
            try:
                proposal_update_packet({**update, "replay": bad}, user="local")
            except egress.EgressRejected as e:
                assert value not in str(e)
                continue
            raise AssertionError(f"a replay with an off-schema {field} left the machine")
    print("✓ egress: the replay verdict leaves as counts and a reason code; free text and any other field are rejected")


def test_rejected_doc_is_skipped_without_its_text():
    bad = _reflection()
    bad["date"] = "2026-10-16"
    bad["frictions"] = [{**bad["frictions"][0], "title": f"CANARY_REJECTED {i}"} for i in range(51)]
    err = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(err):
        count = asyncio.run(export_reflections(_FakeStore([bad, _reflection()]), Path(tmp)))
        written = sorted(p.name for p in Path(tmp).glob("*.json"))
    assert count == 1 and written == ["2026-10-17.json"], (count, written)
    report = err.getvalue()
    assert "2026-10-16" in report and "frictions" in report and "CANARY_REJECTED" not in report, report
    print("✓ egress: a rejected reflection is skipped and reported without its text")


def test_log_records_sends_without_content():
    log = egress.log_path()
    log.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        db = _FakeStore([_sensitive_doc()])
        asyncio.run(export_reflections(db, Path(tmp)))
        body = (Path(tmp) / "2026-10-17.json").read_bytes()
        asyncio.run(export_reflections(db, Path(tmp)))  # unchanged: no second send
        assert (Path(tmp) / "2026-10-17.json").read_bytes() == body
        later = {**result_packet(_sensitive_doc()), "created_at": "2999-01-01T00:00:00+00:00"}
        assert not egress.write_file(later, Path(tmp) / "2026-10-17.json")  # only created_at differs
    lines = log.read_text().splitlines()
    assert len(lines) == 1, lines
    entry = json.loads(lines[0])
    assert entry["packet_type"] == "result" and entry["destination"].startswith("outbox:")
    assert entry["bytes"] == len(body) and entry["sha256"] == hashlib.sha256(body).hexdigest()
    assert set(entry["fields"]) == set(CloudReflection.model_fields) | ENVELOPE
    for content in (QUOTE, "One hook ran", "<secret>", "small loops"):
        assert content not in lines[0], f"content in log: {content}"
    today = datetime.now().astimezone().date()
    assert egress.report(today).startswith("1 packets, ")
    print("✓ egress: log records each send (hash, size, fields) without content")


def test_the_after_merge_card_leaves_as_code_made_text_and_nothing_else():
    """The card of a merged rule: counts and dates in a line of text. Redaction and the cap apply, and a field
    beyond the proposal id and the card is rejected."""
    from wisen.packets import after_merge_packet
    card = "Came up 6 times since the merge: right 4, wrong 2. No friction of its chain has come back since the merge."
    packet = after_merge_packet("a" * 32, card, user="local")
    assert packet["packet_type"] == "after_merge" and packet["card"] == card
    egress.check(packet)
    assert after_merge_packet("a" * 32, card, user="local")["packet_id"] == packet["packet_id"]   # stable, so it is not re-sent
    leaked = after_merge_packet("a" * 32, f"mail {EMAIL} key {FAKE_KEY}", user="local")
    assert EMAIL not in leaked["card"] and FAKE_KEY not in leaked["card"]
    try:
        egress.check({**packet, "question": "CANARY_BEHAVIOR_CHECK"})
    except egress.EgressRejected as e:
        assert "CANARY_BEHAVIOR_CHECK" not in str(e)
    else:
        raise AssertionError("an off-schema field left the machine")
    print("✓ egress: the after-merge card is redacted, capped and has no other field")


def test_the_after_merge_card_for_server_checks_adds_only_a_day_and_counts():
    """In stage B the laptop sends check 3 as counts and the merge day, so the server can write the card from its
    own data. A text value in a count, or a field beyond these, is rejected."""
    from wisen.packets import after_merge_packet
    checks = {"merged_on": "2026-12-10", "watched": True, "right": 3, "wrong": 2, "alarm": None}
    packet = after_merge_packet("a" * 32, "Came up 5 times.", server_checks=checks, user="local")
    egress.check(packet)
    assert packet["chain_checks_on"] == "server" and packet["right"] == 3
    for bad in ({**checks, "right": "CANARY_BEHAVIOR_CHECK"}, {**checks, "merged_on": "CANARY_BEHAVIOR_CHECK"},
                {**checks, "question": "CANARY_BEHAVIOR_CHECK"}, {**checks, "right": -1}):
        try:
            egress.check(after_merge_packet("a" * 32, "x", server_checks=bad, user="local"))
        except egress.EgressRejected as e:
            assert "CANARY_BEHAVIOR_CHECK" not in str(e)
        else:
            raise AssertionError(f"left the machine: {bad}")
    print("✓ egress: the server-checks card adds a day and counts, nothing else")


if __name__ == "__main__":
    test_no_marker_leaves()
    test_allow_listed_fields_round_trip()
    test_allow_list_is_reflection_fields()
    test_sensitive_values_never_leave()
    test_redact_patterns()
    test_off_schema_is_rejected()
    test_text_is_capped()
    test_every_text_field_has_a_max_length()
    test_observation_and_usage_packets()
    test_an_observation_with_watched_situations_leaves_without_them()
    test_packet_id_is_stable_content_hash()
    test_replay_verdict_leaves_as_counts()
    test_the_after_merge_card_leaves_as_code_made_text_and_nothing_else()
    test_the_after_merge_card_for_server_checks_adds_only_a_day_and_counts()
    test_rejected_doc_is_skipped_without_its_text()
    test_log_records_sends_without_content()
    print("\nall egress tests passed")
