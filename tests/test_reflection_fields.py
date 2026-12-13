"""
The Reflection fields (plan step 7): the score bands, the evidence check on every
evidence field, the one-time conversion of stored Reflections, the server's
result packets, and the shape of the Synthesizer's model-facing text. No model
call: the Synthesizer is faked. Run from the repo root:
  python3 -m tests.test_reflection_fields
"""
import asyncio
import json
import re
import sqlite3
import tempfile
from collections import Counter
from pathlib import Path

from wisen.cloud.mailbox import MIGRATIONS as CLOUD_MIGRATIONS
from wisen.cloud.mailbox import Mailbox
from wisen.gardener.targets import SnapshotFiles
from wisen.packets import content_id
from wisen.store import MIGRATIONS, SqliteStore, migrate
from wisen.synthesis import agent, evidence, facts, history_tools
from wisen.synthesis.legacy import REMOVED, convert
from wisen.synthesis.prompt import OBSERVER_PROMPT, SYNTHESIZER_PROMPT
from wisen.synthesis.schema import (
    BANDS,
    CloudReflection,
    DayObservation,
    Reflection,
    ReflectionDraft,
    label_for_score,
)

DATE = "2026-12-11"
MOMENT = "why does the hook fire twice? I set it in one file only"
TURN = "a1b2c3d4e5f60718"


# ── the score bands ──

def test_bands_cover_every_score_once_and_the_label_follows_the_score():
    assert [label_for_score(s) for s in (1.0, 0.85, 0.8499, 0.60, 0.5999, 0.35, 0.3499, 0.0)] == [
        "aligned", "aligned", "mild-friction", "mild-friction", "friction", "friction", "misaligned", "misaligned"]
    for i in range(1001):
        assert label_for_score(i / 1000) in {label for _, label, _ in BANDS}     # no gap
    assert [low for low, _, _ in BANDS] == sorted((low for low, _, _ in BANDS), reverse=True)  # no overlap
    assert "alignment_label" not in ReflectionDraft.model_fields
    description = ReflectionDraft.model_fields["alignment_score"].description
    assert all(label in description for _, label, _ in BANDS) and "Code sets the label" in description
    print("✓ bands: no gap, no overlap; the model gives the score only and code sets the label")


# ── the evidence check ──

def _draft(**changes) -> ReflectionDraft:
    ok = {"quote": "the hook fire twice", "evidence_turn_id": TURN}
    mood = {"label": "iterating", "summary": "s", **ok}
    friction = {"kind": "config-conflict", "title": "Two hooks", "detail": "d", "status": "new",
                "recurring_days": [], **ok}
    question = {"question": "Why twice?", "why_now": "w", "first_seen": DATE, "status": "new", **ok}
    base = {"date": DATE, "aha": {"title": "t", "detail": "d", **ok}, "frictions": [friction],
            "core_questions": [question], "user_mood": mood, "agent_mood": mood, "topics": [],
            "alignment_score": 0.7, "harness_proposals": []}
    return ReflectionDraft.model_validate({**base, **changes})


def _moments() -> list:
    return DayObservation.model_validate({
        "mood_signals_user": "u", "mood_signals_agent": "a", "topics_raw": [], "commit_drift": "c",
        "friction_observed": [], "yesterday_recs_followed": [], "yesterday_recs_ignored": [], "day_summary": "d",
        "key_moments": [{"session_source": "claude-code", "turn_id": TURN, "quote": MOMENT, "significance": "s"}],
    }).key_moments


def test_evidence_that_holds_is_kept_untouched():
    draft = _draft()
    counts = evidence.keep_verified_reflection(draft, _moments())
    assert counts == {"frictions_dropped": 0, "core_questions_dropped": 0, "evidence_removed": [],
                      "resolved_frictions_kept_without_evidence": 0, "core_questions_over_cap": 0, "frictions_kept": 1, "core_questions_kept": 1}
    assert draft.aha.quote == "the hook fire twice" and draft.user_mood.evidence_turn_id == TURN
    print("✓ evidence: a quote that is in its key moment, with that moment's id, is kept")


def test_a_friction_or_core_question_that_fails_is_dropped():
    good = _draft().frictions[0]
    wrong_id = good.model_copy(update={"evidence_turn_id": "ffffffffffffffff"})
    wrong_quote = good.model_copy(update={"quote": "a sentence nobody wrote"})
    gap = good.model_copy(update={"quote": "why does … one file only"})      # … skips text, parts in order
    backwards = good.model_copy(update={"quote": "one file only … why does"})
    q = _draft().core_questions[0]
    draft = _draft()
    draft.frictions = [wrong_id, good, wrong_quote, gap, backwards]
    draft.core_questions = [q.model_copy(update={"quote": "invented"}), q]
    counts = evidence.keep_verified_reflection(draft, _moments())
    assert draft.frictions == [good, gap] and counts["frictions_dropped"] == 3
    assert draft.core_questions == [q] and counts["core_questions_dropped"] == 1
    print("✓ evidence: a friction or core question with a wrong id or quote is dropped; … matches in order")


def test_a_resolved_friction_is_kept_without_a_today_quote():
    good = _draft().frictions[0]
    resolved = good.model_copy(update={"status": "resolved", "recurring_days": ["2026-12-09"]})
    empty = resolved.model_copy(update={"title": "empty", "quote": "", "evidence_turn_id": ""})
    unmatched = resolved.model_copy(update={"title": "unmatched", "quote": "nobody wrote this"})
    still_there = good.model_copy(update={"status": "recurring", "quote": "nobody wrote this"})
    draft = _draft()
    draft.frictions = [good, resolved, empty, unmatched, still_there]
    counts = evidence.keep_verified_reflection(draft, _moments())
    assert [f.title for f in draft.frictions] == [good.title, good.title, "empty", "unmatched"]
    assert draft.frictions[1].quote == good.quote                   # a matching quote is kept as it is
    assert [(f.quote, f.evidence_turn_id) for f in draft.frictions[2:]] == [("", "")] * 2
    assert counts["resolved_frictions_kept_without_evidence"] == 2
    assert counts["frictions_dropped"] == 1 and counts["frictions_kept"] == 4   # only the recurring one fails
    print("✓ evidence: a resolved friction with no or an unmatched quote is kept without evidence and counted")


def test_aha_and_moods_keep_their_text_and_lose_the_evidence():
    draft = _draft()
    draft.aha.evidence_turn_id = "ffffffffffffffff"
    draft.user_mood.quote = "never said"
    counts = evidence.keep_verified_reflection(draft, _moments())
    assert counts["evidence_removed"] == ["aha", "user_mood"]
    assert (draft.aha.title, draft.aha.detail) == ("t", "d") and draft.aha.quote == draft.aha.evidence_turn_id == ""
    assert draft.user_mood.summary == "s" and draft.user_mood.quote == "" and draft.user_mood.evidence_turn_id == ""
    assert draft.agent_mood.quote                      # the third one held
    no_aha = _draft(aha=None)
    assert evidence.keep_verified_reflection(no_aha, _moments())["evidence_removed"] == [] and no_aha.aha is None
    print("✓ evidence: aha and moods keep their text and lose the evidence; no aha stays none")


def test_a_day_with_no_key_moments_drops_every_friction_and_question():
    draft = _draft()
    counts = evidence.keep_verified_reflection(draft, [])
    assert draft.frictions == [] and draft.core_questions == []
    assert counts["evidence_removed"] == ["aha", "user_mood", "agent_mood"]
    print("✓ evidence: with no key moment nothing can be checked, so frictions and questions drop")


def test_core_questions_stop_at_two():
    q = _draft().core_questions[0]
    draft = _draft()
    draft.core_questions = [q, q.model_copy(update={"question": "b"}), q.model_copy(update={"question": "c"})]
    counts = evidence.keep_verified_reflection(draft, _moments())
    assert [x.question for x in draft.core_questions] == ["Why twice?", "b"] and counts["core_questions_over_cap"] == 1
    print("✓ evidence: core questions are cut to two, the count in the trace")


# ── the Synthesizer step with a faked model ──

def test_reflect_checks_the_draft_sets_the_code_fields_and_counts_in_the_trace():
    obs = DayObservation.model_validate({
        "mood_signals_user": "u", "mood_signals_agent": "a", "topics_raw": ["hooks"], "commit_drift": "c",
        "friction_observed": [], "day_summary": "d", "key_moments": [
            {"session_source": "claude-code", "turn_id": TURN, "quote": MOMENT, "significance": "s"}],
        "yesterday_recs_followed": ["Name the test command."], "yesterday_recs_ignored": ["Pin Python."]})
    good = _draft().frictions[0]
    bad = good.model_copy(update={"quote": "nobody said this"})
    draft = _draft(alignment_score=0.84)
    draft.frictions = [good, bad]

    async def fake(tools, ctx, model):
        return draft, {"runner": "fake", "usage": {}}

    saved = agent._run_synthesizer, history_tools.TRACE_DIR
    tmp = Path(tempfile.mkdtemp())
    agent._run_synthesizer, history_tools.TRACE_DIR = fake, tmp
    try:
        store = SqliteStore(tmp / "wisen.db", "local")
        facts_ = facts.DayFacts(date=DATE, sessions=[], repos=[], tools={}, skills={}, models_by_agent={}, config_changes=[],
                                configs_without_history=0)
        reflection = asyncio.run(agent.reflect(obs, facts_, DATE, "m", store, SnapshotFiles({}))).reflection
    finally:
        agent._run_synthesizer, history_tools.TRACE_DIR = saved
    assert reflection.alignment_label == "mild-friction"        # 0.84 is under the 0.85 band
    assert [f.title for f in reflection.frictions] == ["Two hooks"]
    assert [(c.change, c.happened) for c in reflection.yesterday_changes] == [
        ("Name the test command.", True), ("Pin Python.", False)]
    (path,) = tmp.glob(f"{DATE}-*.json")
    trace = json.loads(path.read_text())["evidence"]
    assert trace["frictions_dropped"] == 1 and trace["frictions_kept"] == 1 and trace["evidence_removed"] == []
    shape = json.loads(path.read_text())["text_shape"]
    assert shape["sentences_over_25_words"] == shape["paragraphs_over_60_words"] == shape["semicolons"] == 0
    assert shape["fields"]["frictions[0].title"] == {
        "longest_sentence_words": 2, "longest_paragraph_words": 2, "semicolons": 0}
    assert "nobody said this" not in path.read_text()            # counts only, no Reflection text
    Reflection.model_validate(reflection.model_dump())
    CloudReflection.model_validate(reflection.model_dump())
    print("✓ reflect: evidence checked, label set from the score, changes copied, counts in the trace")


def test_text_shape_measures_long_sentences_paragraphs_and_semicolons_without_changing_the_text():
    from wisen.synthesis import text_shape

    long_sentence = " ".join(["word"] * 26) + "."
    draft = _draft()
    draft.aha.detail = f"{long_sentence} Short one; and a semicolon."
    draft.user_mood.summary = "\n\n".join(["a " * 30, "b " * 70])
    shape = text_shape.measure(draft)
    assert shape["fields"]["aha.detail"] == {"longest_sentence_words": 26, "longest_paragraph_words": 31, "semicolons": 1}
    assert shape["fields"]["user_mood.summary"]["longest_paragraph_words"] == 70
    assert (shape["sentences_over_25_words"], shape["paragraphs_over_60_words"], shape["semicolons"]) == (2, 1, 1)   # the mood text has no full stop: one 100-word sentence
    assert draft.aha.detail.startswith(long_sentence)                         # measured, never cut
    print("✓ text shape: sentence and paragraph length and semicolons are measured per field, nothing is cut")


# ── the stored Reflections ──

OLD = {
    "date": "2026-07-04",
    "mind_map_nodes": [{"topic": "billing API", "weight": 0.9, "is_new": False}],
    "your_mood": {"label": "iterating", "summary": "Small loops.", "evidence": "q1"},
    "your_question": {"question": "Why twice?", "evidence": "q2"},
    "agent_mood": {"label": "confident", "summary": "Fast.", "evidence": "q3"},
    "insight": "One hook ran from two settings files and the rest of the story is long enough to be cut.",
    "tldr": ["one"], "alignment_score": 0.7, "alignment_label": "friction",
    "friction_points": [
        {"type": "config-conflict", "description": "Two hooks.", "evidence": "q4"},
        {"type": "wrong-domain", "description": "Answered another question.", "evidence": "q5"}],
    "recommendations": [{"target": "claude-md", "action": "Remove one hook.", "reason": "Duplicate."}],
    "friction_deltas": [
        {"description": "two hooks.", "status": "persisting", "days_persisting": 3},
        {"description": "Something that is gone.", "status": "resolved", "days_persisting": 2}],
    "acted_on_recommendations": ["Name the test command."], "ignored_recommendations": ["Pin Python."],
    "synthesis_context": "A briefing.",
    "mind_map_edges": [["a", "b"]], "agent_question": {"question": "x", "evidence": "y"},
    "config_diffs": [], "model_usage": [], "seven_day_pattern": [],
    "synthesized_at": "2026-07-05T07:30:00+00:00",
}


def test_conversion_maps_what_maps_and_invents_nothing():
    stats = Counter()
    new = convert(OLD, stats)
    Reflection.model_validate({k: v for k, v in new.items() if k != "synthesized_at"})
    assert not set(REMOVED) & set(new) and new["synthesized_at"] == OLD["synthesized_at"]
    assert "recommendations" not in new and new["date"] == "2026-07-04"
    assert new["harness_proposals"] == [{"about": "", "needs_change": True, "reason": "Duplicate.",
                                         "target": "owner", "change": "Remove one hook.", "evidence": []}]
    assert stats["recommendation_claude-md"] == 1 and stats["harness_proposals"] == 1
    assert new["aha"]["title"] == "One hook ran from two settings files and…"
    assert new["aha"]["detail"] == OLD["insight"]
    first, second = new["frictions"]
    assert (first["kind"], first["detail"], first["quote"], first["status"]) == (
        "config-conflict", "Two hooks.", "q4", "recurring")                # status from the delta, persisting → recurring
    assert second["status"] == "new" and second["recurring_days"] == []     # no delta: no source, so new
    assert new["core_questions"] == [{"question": "Why twice?", "why_now": "", "first_seen": "2026-07-04",
                                      "status": "new", "quote": "q2", "evidence_turn_id": ""}]
    assert new["yesterday_changes"] == [{"change": "Name the test command.", "happened": True},
                                        {"change": "Pin Python.", "happened": False}]
    assert new["user_mood"]["quote"] == "q1" and new["agent_mood"]["label"] == "confident"
    assert new["topics"] == OLD["mind_map_nodes"]
    assert new["alignment_label"] == "mild-friction"                        # from the bands, not the old label
    ids = [new["aha"]["evidence_turn_id"], new["user_mood"]["evidence_turn_id"],
           *(x["evidence_turn_id"] for x in new["frictions"] + new["core_questions"])]
    assert ids == [""] * len(ids)                                           # never an invented id
    assert stats["deltas_left_out"] == 1 and stats["status_from_delta"] == 1 and stats["status_new_no_delta"] == 1
    assert convert(new) is new                                              # a new document is left alone
    bare = convert({"date": "2026-07-01", "alignment_score": 0.2, "insight": "", "friction_points": [],
                    "your_question": {"question": "", "evidence": ""}})
    assert bare["aha"] is None and bare["core_questions"] == [] and bare["alignment_label"] == "misaligned"
    print("✓ conversion: mapped from the sources, empty where there is none, no evidence id invented")


def _old_store(docs: list[dict], version: int = 6) -> Path:
    """A store file at schema `version` (by default 6: before both conversions, which are migrations 7 and 8),
    holding the given Reflections."""
    path = Path(tempfile.mkdtemp()) / "wisen.db"
    conn = sqlite3.connect(path)
    migrate(conn, "core", MIGRATIONS[:version])
    for user, doc in docs:
        conn.execute("INSERT INTO reflections (user_id, date, doc) VALUES (?, ?, ?)", (user, doc["date"], json.dumps(doc)))
    conn.commit()
    conn.close()
    return path


def test_opening_a_store_converts_every_reflection_once():
    newer = convert({**OLD, "date": "2026-07-06"})
    path = _old_store([("local", OLD), ("other", {**OLD, "date": "2026-07-05"}), ("local", newer)])
    store = SqliteStore(path, "local")
    docs = asyncio.run(store.list_reflections())
    assert [d["date"] for d in docs] == ["2026-07-06", "2026-07-04"]
    for d in docs:
        Reflection.model_validate({k: v for k, v in d.items() if k != "synthesized_at"})
        assert not set(REMOVED) & set(d)
    other = asyncio.run(SqliteStore(path, "other").list_reflections())
    assert len(other) == 1 and "frictions" in other[0]                      # every user's rows, not one
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT version FROM schema_version WHERE component = 'core'").fetchone()[0] == len(MIGRATIONS)
    again = asyncio.run(SqliteStore(path, "local").list_reflections())
    assert again == docs                                                    # opening again changes nothing
    print("✓ store: opening an old file converts the Reflections of every user, once")


def test_a_file_at_the_version_before_the_rename_gets_about_after_a_backup():
    import io
    from contextlib import redirect_stdout
    doc = {**convert(OLD), "harness_proposals": [{"friction": "Two hooks", "needs_change": False, "reason": "r"}]}
    path = _old_store([("local", doc)], version=len(MIGRATIONS) - 1)
    out = io.StringIO()
    with redirect_stdout(out):
        (stored,) = asyncio.run(SqliteStore(path, "local").list_reflections())
    assert stored["harness_proposals"] == [{"about": "Two hooks", "needs_change": False, "reason": "r"}]
    assert "the database before the change is saved as" in out.getvalue()
    assert len(list(path.parent.glob("wisen.db.bak-core*"))) == 1
    Reflection.model_validate({k: v for k, v in stored.items() if k != "synthesized_at"})
    print("✓ store: the field friction of a harness proposal becomes about, once, after a backup")


def test_the_database_is_copied_before_the_conversion_and_only_when_there_is_something_to_convert():
    import io
    from contextlib import redirect_stdout
    path = _old_store([("local", OLD), ("other", {**OLD, "date": "2026-07-05"})])
    before = sqlite3.connect(path).execute("SELECT doc FROM reflections ORDER BY user_id, date").fetchall()
    out = io.StringIO()
    with redirect_stdout(out):
        SqliteStore(path, "local")
    (bak,) = path.parent.glob("wisen.db.bak-*")
    assert re.fullmatch(r"wisen\.db\.bak-core6-\d{8}T\d{6}Z", bak.name), bak.name
    assert oct(bak.stat().st_mode & 0o777) == "0o600"
    assert str(bak) in out.getvalue()                                       # the log line says where it is
    saved = sqlite3.connect(bak)
    assert saved.execute("SELECT doc FROM reflections ORDER BY user_id, date").fetchall() == before   # the old shape
    assert saved.execute("SELECT version FROM schema_version WHERE component = 'core'").fetchone()[0] == 6
    saved.close()
    out = io.StringIO()
    with redirect_stdout(out):
        SqliteStore(path, "local")                                          # already converted: nothing to do
    assert len(list(path.parent.glob("wisen.db.bak-*"))) == 1 and out.getvalue() == ""
    new_path = _old_store([("local", convert(OLD))])                         # old file, but already in the new shape
    SqliteStore(new_path, "local")
    assert not list(new_path.parent.glob("wisen.db.bak-*"))
    fresh = Path(tempfile.mkdtemp()) / "wisen.db"
    SqliteStore(fresh, "local")                                             # a new file has nothing to convert
    assert not list(fresh.parent.glob("wisen.db.bak-*"))
    print("✓ store: a backup before the conversion, once, only when a Reflection needs converting")


def test_recommendations_become_harness_proposals_in_a_store_at_the_previous_version():
    """A file already converted by the first step (new fields, `recommendations` still there)."""
    import io
    from contextlib import redirect_stdout
    step7 = {k: v for k, v in convert(OLD).items() if k != "harness_proposals"}
    step7["recommendations"] = [{"target": "claude-md", "action": "Remove one hook.", "reason": "Duplicate."},
                                {"target": "workflow", "action": "Review in the morning.", "reason": "Fewer redos."},
                                {"target": "mcp-config", "action": "  ", "reason": "No action to keep."}]
    path = _old_store([("local", step7), ("other", {**step7, "date": "2026-07-05"})], version=7)
    out = io.StringIO()
    with redirect_stdout(out):
        store = SqliteStore(path, "local")
    (bak,) = path.parent.glob("wisen.db.bak-*")
    assert re.fullmatch(r"wisen\.db\.bak-core7-\d{8}T\d{6}Z", bak.name), bak.name
    kept = sqlite3.connect(bak).execute("SELECT doc FROM reflections WHERE user_id = 'local'").fetchone()[0]
    assert "recommendations" in json.loads(kept)                            # the copy is the shape before
    (doc,) = asyncio.run(store.list_reflections())
    assert "recommendations" not in doc
    assert doc["harness_proposals"] == [
        {"about": "", "needs_change": True, "reason": "Duplicate.", "target": "owner",
         "change": "Remove one hook.", "evidence": []},
        {"about": "", "needs_change": True, "reason": "Fewer redos.", "target": "owner",
         "change": "Review in the morning.", "evidence": []}]               # the one with no action is left out
    Reflection.model_validate({k: v for k, v in doc.items() if k != "synthesized_at"})
    CloudReflection.model_validate(doc)
    assert len(asyncio.run(SqliteStore(path, "other").list_reflections())) == 1
    print("✓ store: a file at the previous version gets its recommendations converted, after a backup")


def test_server_result_packets_and_mirrored_rows_are_converted():
    path = Path(tempfile.mkdtemp()) / "wisen.db"
    Mailbox(path, sender=None)
    old_body = {"packet_type": "result", "schema_version": 1, "user_id": "vela", "device_id": "d1",
                **{k: v for k, v in OLD.items() if k != "synthesized_at"}}
    old_body["packet_id"] = content_id(old_body)
    old_body["created_at"] = "2026-07-05T07:30:00+00:00"
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE schema_version SET version = 3 WHERE component = 'cloud'")
        conn.execute("INSERT INTO packets (user_id, packet_type, key, packet_id, device_id, body, received_at) "
                     "VALUES ('vela', 'result', ?, ?, 'd1', ?, '2026-07-05T07:30:00+00:00')",
                     (OLD["date"], old_body["packet_id"], json.dumps(old_body)))
        conn.execute("INSERT INTO reflections (user_id, date, doc) VALUES ('vela', ?, ?)",
                     (OLD["date"], json.dumps(old_body)))
    Mailbox(path, sender=None)                                              # reopening runs the new step
    with sqlite3.connect(path) as conn:
        pid, body = conn.execute("SELECT packet_id, body FROM packets WHERE packet_type = 'result'").fetchone()
        (doc,) = conn.execute("SELECT doc FROM reflections WHERE user_id = 'vela'").fetchone()
    packet = json.loads(body)
    assert "frictions" in packet and not set(REMOVED) & set(packet) and packet["device_id"] == "d1"
    assert pid == packet["packet_id"] == content_id(packet) != old_body["packet_id"]
    assert "frictions" in json.loads(doc) and CLOUD_MIGRATIONS[-1] is not None
    CloudReflection.model_validate(packet)
    print("✓ server: stored result packets and mirrored rows are converted, the packet_id follows the body")


# ── the model-facing text ──

def _sentences(text: str) -> list[str]:
    for pattern in (r"`[^`]*`", r'"[^"\n]*"', r"\([^()\n]*\)"):               # one word each (STE 8.5, 8.6)
        text = re.sub(pattern, lambda m: m.group(0).replace(" ", " "), text)
    blocks, current = [], []
    for line in text.splitlines():
        line = line.strip()
        if current and (not line or re.match(r"^(?:[-*]|\d+\.|#+)\s", line)):
            blocks.append(" ".join(current))
            current = []
        if line:
            current.append(re.sub(r"^(?:[-*]|\d+\.|#+)\s*", "", line))
    if current:
        blocks.append(" ".join(current))
    return [s for b in blocks for s in re.split(r"(?<=[.!?])\s+", b) if s.strip()]


def _descriptions(node, out: list[str]) -> list[str]:
    if isinstance(node, dict):
        if isinstance(node.get("description"), str):
            out.append(node["description"])
        for v in node.values():
            _descriptions(v, out)
    elif isinstance(node, list):
        for v in node:
            _descriptions(v, out)
    return out


def test_synthesizer_text_is_short_and_free_of_the_removed_fields():
    texts = {"prompt": SYNTHESIZER_PROMPT, "fields": "\n".join(_descriptions(ReflectionDraft.model_json_schema(), []))}
    for name, text in texts.items():
        too_long = [s for s in _sentences(text) if len(s.split()) > 25]
        assert not too_long, (name, too_long)
        banned = "\n".join(line for line in text.splitlines() if "Do not use should" not in line)  # the rule names them
        assert ";" not in text and not re.search(r"\b(should|would|may|might|could)\b", banned), name
    assert "REM" not in SYNTHESIZER_PROMPT and "neuroscience" not in SYNTHESIZER_PROMPT.lower()
    for gone in ("tldr", "synthesis_context", "insight", "your_question", "friction_points", "friction_deltas",
                 "mind_map", "your_mood", "acted_on_recommendations"):
        assert gone not in SYNTHESIZER_PROMPT and gone not in texts["fields"], gone
    assert SYNTHESIZER_PROMPT.count("Writing rules") == 1                    # the writing rules appear once
    assert len(SYNTHESIZER_PROMPT.split()) < 1000   # step 9 added the scope of each file and the rules against overfit
    print("✓ text: Synthesizer prompt and field descriptions: sentences of 25 words or fewer, no removed field, no REM")


def test_observer_prompt_has_the_aha_instruction_next_to_the_signals():
    flat = " ".join(OBSERVER_PROMPT.split())
    assert "pleasantly surprised" in flat and "high signal" in flat and "A clean execution is not an aha" in flat
    assert "friction_point" not in OBSERVER_PROMPT and "persisting" not in OBSERVER_PROMPT
    assert all(len(s.split()) <= 25 for s in _sentences(OBSERVER_PROMPT))
    print("✓ text: the Observer prompt asks for aha moments in simple English")


def test_a_badly_formed_date_from_the_model_is_refused_before_it_can_block_the_cloud_packet():
    import pytest
    from pydantic import ValidationError
    good = _draft().model_dump()
    for path, bad in (("core_questions", {"first_seen": "today"}), ("frictions", {"recurring_days": ["2026-12-9"]})):
        doc = {**good, path: [{**good[path][0], **bad}]}
        with pytest.raises(ValidationError):
            ReflectionDraft.model_validate(doc)
    print("✓ dates: first_seen and recurring_days must be YYYY-MM-DD in the model's own output")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("OK")
