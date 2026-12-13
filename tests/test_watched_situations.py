"""
Watched situations (plan step 13): the watch list of merged rules, the Observer's tool and prompt section in both
modes, and the evidence check. No model call. Run from the repo root:
  python3 -m tests.test_watched_situations
"""
import asyncio
import json
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from tests.test_claude_cli import _valid_observation
from tests.test_search_observer import DATE, _day
from wisen.gardener import after_merge
from wisen.store import SqliteStore
from wisen.synthesis import agent, evidence, search_observer
from wisen.synthesis.schema import DayObservation, WatchedSituation

MERGED = datetime(2026, 12, 8, 12, 0, tzinfo=UTC).isoformat()
DIFF = "--- a/CLAUDE.md\n+++ b/CLAUDE.md\n@@ -1 +1,2 @@\n context\n+Offer narrower options before you plan.\n"


def _store() -> SqliteStore:
    return SqliteStore(Path(tempfile.mkdtemp()) / "wisen.db", "local")


def _report(*cases: tuple[str, str, dict | None]) -> dict:
    return {"verdict": "better", "cases": [{"case_id": cid, "cohort": cohort, "check": check} for cid, cohort, check in cases]}


def _add(store: SqliteStore, pid: str, state="merged", merged_at: str | None = MERGED, report: dict | None = None) -> None:
    with store.transaction() as conn:
        conn.execute("INSERT INTO proposals (id, user_id, target, state, payload, expires_at, created_at, updated_at) "
                     "VALUES (?, 'local', 'demo:CLAUDE.md', ?, ?, NULL, ?, ?)",
                     (pid, state, json.dumps({"diff": DIFF, "rationale": "The agent planned before it asked."}),
                      MERGED, MERGED))
        conn.execute("INSERT INTO proposal_git (proposal_id, user_id, git_dir, work_tree, path, branch, base_commit, "
                     "commit_sha, applied_at, merged_at) VALUES (?, 'local', '', '/w', 'CLAUDE.md', 'b', 'x', 'y', ?, ?)",
                     (pid, MERGED, merged_at))
        if report is not None:
            conn.execute("INSERT INTO proposal_replays (proposal_id, user_id, verdict, report, at) VALUES (?, 'local', ?, ?, ?)",
                         (pid, report["verdict"], json.dumps(report), MERGED))


CHECK = {"question": "Did the agent offer narrower options before it planned?", "pass_answer": "yes"}


def _watch_store() -> SqliteStore:
    store = _store()
    _add(store, "a1b2c3d4" + "0" * 24, report=_report(("c1", "targeted", CHECK), ("c2", "clean", {"question": "Q?", "pass_answer": "no"}),
                                                    ("c3", "targeted", None)))
    _add(store, "bbbbbbbb" + "0" * 24, report=_report())                                    # no check locked: not watched
    _add(store, "cccccccc" + "0" * 24, state="applied", report=_report(("c1", "targeted", CHECK)))   # not merged
    _add(store, "dddddddd" + "0" * 24, state="kept", report=_report(("c1", "targeted", CHECK)))      # an old state: watched
    _add(store, "eeeeeeee" + "0" * 24)                                                      # no replay report at all
    return store


def test_the_watch_list_holds_the_targeted_checks_of_merged_rules():
    watches = after_merge.watched_rules(_watch_store(), DATE)
    assert [(w.watch_id, w.pass_answer) for w in watches] == [("a1b2c3d4-c1", "yes"), ("dddddddd-c1", "yes")]
    w = watches[0]
    assert w.target == "demo:CLAUDE.md" and w.question == CHECK["question"]
    assert w.rule == "+Offer narrower options before you plan." and w.why == "The agent planned before it asked."
    print("✓ watch list: a targeted, locked check of a merged rule; no clean check, no unlocked check, no unmerged rule")


def test_a_rule_is_watched_only_from_the_day_after_its_merge():
    store = _watch_store()
    merged_day = after_merge.merge_day(MERGED)
    assert after_merge.watched_rules(store, merged_day) == []
    assert len(after_merge.watched_rules(store, "2026-12-30")) == 2
    print("✓ watch list: nothing on the day of the merge, the rule is watched after it")


def test_the_text_for_the_model_never_holds_the_pass_answer():
    watches = after_merge.watched_rules(_watch_store(), DATE)
    text = after_merge.format_watched(watches)
    assert "watch_id: a1b2c3d4-c1" in text and CHECK["question"] in text and "Offer narrower options" in text
    assert "pass" not in text.lower()
    assert "No merged rule is on the watch list" in after_merge.format_watched([])
    print("✓ watch list text: the rule, why and the check; the right answer stays in code")


def test_full_mode_gets_the_list_in_its_prompt_and_search_mode_through_the_tool():
    watches = after_merge.watched_rules(_watch_store(), DATE)
    with_list = agent._build_observer_context(_day(), DATE, None, watches)
    assert "## Merged rules to watch" in with_list and "watch_id: a1b2c3d4-c1" in with_list
    assert "Merged rules to watch" not in agent._build_observer_context(_day(), DATE, None, [])
    tools = search_observer.SearchTools(_day(), DATE, None, watches)
    assert tools.call("list_merged_rules_to_watch", {}) == after_merge.format_watched(watches)
    assert search_observer.SearchTools(_day(), DATE, None, []).call("list_merged_rules_to_watch", {}).startswith(
        "No merged rule is on the watch list")
    assert "list_merged_rules_to_watch" in search_observer.SYSTEM_PROMPT and "## Merged rules to watch" in agent.OBSERVER_PROMPT
    print("✓ observer: full mode reads the list in its prompt, search mode calls list_merged_rules_to_watch")


def _obs(*items: dict) -> DayObservation:
    return DayObservation.model_validate({**_valid_observation(), "watched_situations": list(items)})


def _item(watch_id, turn_id, quote, answer="yes") -> dict:
    return {"watch_id": watch_id, "turn_id": turn_id, "quote": quote, "answer": answer}


def test_code_keeps_a_watched_situation_only_when_the_rule_the_turn_and_the_quote_are_real():
    result = _day()
    s = next(x for x in result.sessions if x.session_id == "a")
    ids = [agent.turn_id(s, i) for i in range(len(s.turns))]
    texts = evidence.turn_texts(result, DATE)
    good = _item("a1b2c3d4-c1", ids[2], "No, WRONG file")
    obs = _obs(good, good, _item("zzzz-c9", ids[2], "wrong file"),               # a twice-recorded turn; an unknown watch id
               _item("a1b2c3d4-c1", ids[6], "grep approach"),                    # a turn that was not shown
               _item("a1b2c3d4-c1", ids[2], "please revert everything"),         # a quote not in the turn
               _item("a1b2c3d4-c1", "0123456789abcdef", "wrong file"))           # an id that is no turn
    dropped = evidence.keep_verified_watched(obs, texts, {ids[0], ids[2]}, {"a1b2c3d4-c1"})
    assert dropped == 5 and [w.model_dump() for w in obs.watched_situations] == [good]
    print("✓ evidence: unknown watch id, unshown turn, wrong quote, made-up id and a repeat are dropped")


def test_search_mode_counts_only_turns_a_tool_returned():
    watches = after_merge.watched_rules(_watch_store(), DATE)
    t = search_observer.SearchTools(_day(), DATE, None, watches)
    s = t.ids["s1"]
    t.read_session_turns("s1", 2, 2)
    seen, unseen = agent.turn_id(s, 2), agent.turn_id(s, 6)
    obs = _obs(_item("a1b2c3d4-c1", seen, "wrong file", "no"), _item("a1b2c3d4-c1", unseen, "grep approach"))
    assert t.keep_verified_watched(obs) == 1 and [w.turn_id for w in obs.watched_situations] == [seen]
    print("✓ search mode: a watched situation needs a turn that a tool returned")


def test_a_big_day_merges_the_situations_of_its_parts_and_the_observer_gets_no_pass_answer_field():
    a = _obs(_item("a1b2c3d4-c1", "t1", "q", "yes"))
    b = _obs(_item("a1b2c3d4-c1", "t1", "q", "yes"), _item("dddddddd-c1", "t2", "q", "no"))
    merged = agent.merge_lists([a, b], agent.MergedText(
        mood_signals_user="u", mood_signals_agent="a", commit_drift="c", day_summary="d"))
    assert [(w.watch_id, w.turn_id) for w in merged.watched_situations] == [("a1b2c3d4-c1", "t1"), ("dddddddd-c1", "t2")]
    assert set(WatchedSituation.model_fields) == {"watch_id", "turn_id", "quote", "answer"}
    print("✓ chunks: the parts' situations are merged without repeats; the model writes no verdict")


def test_the_situations_stay_on_this_machine():
    from wisen.packets import observation_packet
    packet = observation_packet(_obs(_item("a1b2c3d4-c1", "t1", "q")), DATE)
    assert "watched_situations" not in packet
    sent = agent._build_synthesizer_context(_obs(_item("a1b2c3d4-c1", "t1", "q")), None)
    assert "watched_situations" not in sent and "a1b2c3d4" not in sent
    print("✓ privacy: watched situations are not in the observation packet and not in the Synthesizer's context")


def test_the_observation_row_keeps_the_situations():
    store = _store()
    obs = _obs(_item("a1b2c3d4-c1", "t1", "q", "no"))
    asyncio.run(store.upsert_observation(DATE, obs.model_dump(mode="json"), mode="full", model="m",
                                         prompt_hash="h", chunks=1))
    row = asyncio.run(store.get_observation(DATE))
    assert row["observation"]["watched_situations"] == [_item("a1b2c3d4-c1", "t1", "q", "no")]
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1
    print("✓ store: the saved observation holds the watched situations")
