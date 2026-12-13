"""
Friction chains (plan step 13): every friction has a stable id, the Synthesizer may say that a friction
continues an earlier one, and code checks the link. No model call. Run from the repo root:
  python3 -m tests.test_friction_chains
"""
import asyncio
import io
import json
import re
import sqlite3
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

from wisen.store import MIGRATIONS, SqliteStore, migrate
from wisen.synthesis import evidence
from wisen.synthesis.legacy import convert
from wisen.synthesis.schema import CloudReflection, Friction, Reflection

DAY1, DAY2, DAY3 = "2026-12-07", "2026-12-08", "2026-12-09"
QUOTE1 = "I said no flags, why is there another flag?"


def friction(title="Flag added again", detail="The agent put the fix behind a switch.", quote="another flag", **kw) -> Friction:
    return Friction(kind="unclear-prompt", title=title, detail=detail, quote=quote, evidence_turn_id="t1",
                    status=kw.pop("status", "new"), recurring_days=kw.pop("recurring_days", []), **kw)


def _store() -> SqliteStore:
    return SqliteStore(Path(tempfile.mkdtemp()) / "wisen.db", "local")


def _doc(day: str, frictions: list[dict]) -> dict:
    mood = {"label": "iterating", "summary": "s", "quote": "q", "evidence_turn_id": "t1"}
    return {"date": day, "aha": None, "frictions": frictions, "core_questions": [], "yesterday_changes": [],
            "user_mood": mood, "agent_mood": mood, "topics": [], "alignment_score": 0.5,
            "alignment_label": "friction", "harness_proposals": []}


def _save_day(store: SqliteStore, day: str, drafts: list[Friction]) -> list:
    stored, _ = asyncio.run(evidence.chain_frictions(drafts, store, day))
    asyncio.run(store.upsert_reflection(_doc(day, [f.model_dump() for f in stored])))
    return stored


def test_every_friction_gets_an_id_and_starts_its_own_chain():
    store = _store()
    stored, counts = asyncio.run(evidence.chain_frictions([friction(), friction(title="Second")], store, DAY1))
    assert [f.friction_id for f in stored] == [f"{DAY1}-f1", f"{DAY1}-f2"]
    assert [f.chain_id for f in stored] == [f"{DAY1}-f1", f"{DAY1}-f2"]
    assert counts == {"links_kept": 0, "links_removed": 0, "chains_started": 2}
    print("✓ chain: ids are <date>-f<position>; a friction with no link starts its own chain")


def test_a_valid_link_joins_the_chain_and_makes_a_new_friction_recurring():
    store = _store()
    (first,) = _save_day(store, DAY1, [friction(quote=QUOTE1)])
    link = friction(title="Switch again", detail="Same problem in other words", status="new",
                    continues_friction_id=first.friction_id, continues_friction_quote="WHY is there  another flag")
    (second,), counts = asyncio.run(evidence.chain_frictions([link], store, DAY2))
    assert second.friction_id == f"{DAY2}-f1" and second.chain_id == first.chain_id == f"{DAY1}-f1"
    assert second.continues_friction_id == first.friction_id and second.status == "recurring"
    assert counts == {"links_kept": 1, "links_removed": 0, "chains_started": 0}
    resolved = link.model_copy(update={"status": "resolved"})
    (kept,), _ = asyncio.run(evidence.chain_frictions([resolved], store, DAY2))
    assert kept.status == "resolved" and kept.chain_id == first.chain_id    # a resolved link keeps its status
    print("✓ chain: a link to an existing id with a real quote joins the chain; new becomes recurring")


def test_the_chain_follows_links_across_three_days():
    store = _store()
    (a,) = _save_day(store, DAY1, [friction(quote=QUOTE1)])
    (b,) = _save_day(store, DAY2, [friction(continues_friction_id=a.friction_id, continues_friction_quote="another flag")])
    (c,), _ = asyncio.run(evidence.chain_frictions(
        [friction(continues_friction_id=b.friction_id, continues_friction_quote="another flag")], store, DAY3))
    assert c.chain_id == a.friction_id == f"{DAY1}-f1"       # the first friction names the chain, not the last link
    print("✓ chain: day 3 continues day 2 and joins the chain of day 1")


def test_a_link_that_fails_the_check_is_removed_and_the_friction_starts_its_own_chain():
    store = _store()
    (first,) = _save_day(store, DAY1, [friction(quote=QUOTE1)])
    other = _save_day(store, DAY1.replace("07", "06"), [friction(detail="a different problem", quote="a different quote")])
    cases = {
        "an id no Reflection holds": friction(continues_friction_id="2026-01-01-f9", continues_friction_quote="another flag"),
        "a quote that is not in the earlier friction": friction(
            continues_friction_id=first.friction_id, continues_friction_quote="nobody wrote this"),
        "a quote from another friction": friction(
            continues_friction_id=first.friction_id, continues_friction_quote="a different quote"),
        "a link with no quote": friction(continues_friction_id=first.friction_id),
        "the friction of the same day": friction(continues_friction_id=f"{DAY2}-f1", continues_friction_quote="another flag"),
    }
    assert other[0].friction_id == "2026-12-06-f1"
    for why, f in cases.items():
        (out,), counts = asyncio.run(evidence.chain_frictions([f], store, DAY2))
        assert out.chain_id == out.friction_id == f"{DAY2}-f1", why
        assert out.continues_friction_id == "" and out.continues_friction_quote == "" and out.status == "new", why
        assert counts["links_removed"] == 1 and counts["links_kept"] == 0, why
    stray, _ = asyncio.run(evidence.chain_frictions([friction(continues_friction_quote="orphan words")], store, DAY2))
    assert stray[0].continues_friction_quote == ""            # a quote with no id is cleared
    print("✓ chain: unknown id, wrong quote, quote of another friction, no quote, same day: no link, own chain")


def test_the_model_never_matches_by_keyword_so_the_same_words_alone_link_nothing():
    store = _store()
    _save_day(store, DAY1, [friction(title="Flag added again", quote=QUOTE1)])
    (out,), _ = asyncio.run(evidence.chain_frictions([friction(title="Flag added again", quote=QUOTE1)], store, DAY2))
    assert out.chain_id == f"{DAY2}-f1"                       # identical text, but the model gave no link
    print("✓ chain: identical text with no link from the model stays its own chain (no keyword matching in code)")


def test_the_new_fields_reach_the_model_schema_and_the_cloud_allow_list():
    from wisen.synthesis.schema import ReflectionDraft
    props = ReflectionDraft.model_json_schema()["$defs"]["Friction"]["properties"]
    assert "continues_friction_id" in props and "continues_friction_quote" in props
    assert "friction_id" not in props and "chain_id" not in props        # the model never writes an id of its own
    assert {"friction_id", "chain_id"} <= set(Reflection.model_fields["frictions"].annotation.__args__[0].model_fields)
    cloud = CloudReflection.model_validate(
        _doc(DAY1, [{**friction().model_dump(), "friction_id": f"{DAY1}-f1", "chain_id": f"{DAY1}-f1"}]))
    assert cloud.frictions[0].chain_id == f"{DAY1}-f1"
    print("✓ schema: the model writes the link only; code sets the ids; the ids may leave the machine")


# ── the migration ──

def _backups(path: Path) -> list[Path]:
    return [p for p in path.parent.glob("wisen.db.bak-*") if re.fullmatch(r"wisen\.db\.bak-core\d+-\d{8}T\d{6}Z", p.name)]


def _old_frictions_store() -> tuple[Path, list[dict]]:
    """A store at schema version 9 holding Reflections whose frictions have no id."""
    path = Path(tempfile.mkdtemp()) / "wisen.db"
    conn = sqlite3.connect(path)
    migrate(conn, "core", MIGRATIONS[:9])
    docs = [_doc(DAY1, [friction().model_dump(), friction(title="Second").model_dump()]),
            _doc(DAY2, [friction(status="recurring", recurring_days=[DAY1]).model_dump()]),
            _doc(DAY3, [])]
    for user, doc in (("local", docs[0]), ("local", docs[1]), ("other", docs[2])):
        conn.execute("INSERT INTO reflections (user_id, date, doc) VALUES (?, ?, ?)", (user, doc["date"], json.dumps(doc)))
    conn.commit()
    conn.close()
    return path, docs


def test_the_migration_gives_old_frictions_an_id_and_their_own_chain_after_a_backup():
    path, _ = _old_frictions_store()
    before = sqlite3.connect(path).execute("SELECT doc FROM reflections ORDER BY user_id, date").fetchall()
    out = io.StringIO()
    with redirect_stdout(out):
        store = SqliteStore(path, "local")
    (bak,) = _backups(path)
    assert re.fullmatch(r"wisen\.db\.bak-core9-\d{8}T\d{6}Z", bak.name), bak.name
    assert oct(bak.stat().st_mode & 0o777) == "0o600" and str(bak) in out.getvalue()
    assert sqlite3.connect(bak).execute("SELECT doc FROM reflections ORDER BY user_id, date").fetchall() == before
    stored = asyncio.run(store.list_reflections())                           # newest first
    assert [d["date"] for d in stored] == [DAY2, DAY1]
    ids = [(f["friction_id"], f["chain_id"], f["continues_friction_id"]) for d in reversed(stored) for f in d["frictions"]]
    assert ids == [(f"{DAY1}-f1", f"{DAY1}-f1", ""), (f"{DAY1}-f2", f"{DAY1}-f2", ""), (f"{DAY2}-f1", f"{DAY2}-f1", "")]
    assert stored[0]["frictions"][0]["recurring_days"] == [DAY1] and stored[0]["frictions"][0]["status"] == "recurring"
    for d in stored:                                                         # no link is invented, even for a recurring one
        Reflection.model_validate({k: v for k, v in d.items() if k != "synthesized_at"})
    assert asyncio.run(SqliteStore(path, "other").list_reflections())[0]["frictions"] == []   # every user's rows
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT version FROM schema_version WHERE component = 'core'").fetchone()[0] == len(MIGRATIONS)
    again = io.StringIO()
    with redirect_stdout(again):
        assert asyncio.run(SqliteStore(path, "local").list_reflections()) == stored    # opening again changes nothing
    assert again.getvalue() == "" and len(_backups(path)) == 1
    print("✓ migration: old frictions get <date>-f<n> and their own chain; a backup first; no link invented; once")


def test_a_store_with_no_friction_to_convert_gets_no_backup():
    path = Path(tempfile.mkdtemp()) / "wisen.db"
    conn = sqlite3.connect(path)
    migrate(conn, "core", MIGRATIONS[:9])
    conn.execute("INSERT INTO reflections (user_id, date, doc) VALUES ('local', ?, ?)", (DAY1, json.dumps(_doc(DAY1, []))))
    conn.commit()
    conn.close()
    SqliteStore(path, "local")
    assert not _backups(path)
    already = convert(_doc(DAY1, [{**friction().model_dump(), "friction_id": "x", "chain_id": "x"}]))
    assert already["frictions"][0]["chain_id"] == "x"                         # a friction that has an id is left alone
    print("✓ migration: nothing to convert, no backup; an existing id is never replaced")


def test_a_measure_job_still_waiting_ends_as_skipped_in_the_migration():
    path = Path(tempfile.mkdtemp()) / "wisen.db"
    conn = sqlite3.connect(path)
    migrate(conn, "core", MIGRATIONS[:10])
    for rid, kind, state in (("1", "measure-proposal", "queued"), ("2", "measure-proposal", "waiting"),
                             ("3", "measure-proposal", "succeeded"), ("4", "expire-proposal", "queued")):
        conn.execute("INSERT INTO jobs (id, user_id, kind, args, state, attempts, max_attempts, request_id, created_at, updated_at) "
                     "VALUES (?, 'local', ?, '{}', ?, 0, 3, ?, 'x', 'x')", (rid, kind, state, rid))
    conn.commit()
    conn.close()
    SqliteStore(path, "local")
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT id, state FROM jobs ORDER BY id").fetchall() == [
            ("1", "succeeded"), ("2", "succeeded"), ("3", "succeeded"), ("4", "queued")]
    print("✓ migration: a waiting measure job ends as skipped; other jobs are untouched")
