"""
After a rule merges (plan step 13): the three deterministic checks, the card text, the "came back after rule X" line
in the past-proposals list, and a faked nightly run that links a day-2 friction to day 1 and records one watched
situation. No model call: the Observer and the Synthesizer are faked, git runs with an empty global config, and
nothing outside the temp dir is read or written. Run from the repo root:
  python3 -m tests.test_after_merge
"""
import asyncio
import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="wisen-after-merge-"))
HOME = _TMP / "home"
DEV = _TMP / "dev"
(_TMP / "gitconfig").write_text("")
ENV = {
    "WISEN_ROOT_DIR": str(HOME), "GIT_SCAN_DIRS": str(DEV), "WISEN_GARDENER_HOME_REPO": str(_TMP / "home.git"),
    "WISEN_GARDENER_REPLAY_CASES": "0",           # no replay of a draft: it would run coding agents
    "WISEN_REPLAY": "off",                        # an approved proposal never starts a replay agent
    "WISEN_DB_PATH": str(_TMP / "job.db"), "WISEN_USER_ID": "local", "WISEN_EGRESS_LOG": str(_TMP / "egress.log"),
    "GIT_CONFIG_GLOBAL": str(_TMP / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
}

from wisen import jobs as jobs_mod
from wisen import store as store_mod
from wisen.gardener import after_merge
from wisen.gardener.drafts import describe
from wisen.gardener.targets import LocalFiles
from wisen.ingestion.normalizer import NormalizedSession, SessionMetadata, Turn
from wisen.ingestion.pipeline import IngestResult
from wisen.jobs import JobEngine
from wisen.proposals import Proposals
from wisen.store import SqliteStore
from wisen.synthesis import agent, history_tools, search_observer
from wisen.synthesis import job as synthesis_job
from wisen.synthesis.harness_tools import HarnessTools
from wisen.synthesis.schema import DayObservation, ReflectionDraft


@contextmanager
def _sandbox():
    """The environment, the module switches and the stores of the nightly run, put back afterwards: pytest runs
    every test file in one process, and no other file may see the fakes."""
    env = dict(os.environ)
    swaps = [(agent, "_generate"), (agent, "_run_synthesizer"), (synthesis_job, "ingest_all"),
             (synthesis_job, "ingest_sessions"), (synthesis_job, "get_model"), (store_mod, "_store"),
             (jobs_mod, "_engine"), (history_tools, "TRACE_DIR"), (search_observer, "TRACE_DIR")]
    saved = [(o, n, getattr(o, n)) for o, n in swaps]
    os.environ.update(ENV)
    history_tools.TRACE_DIR, search_observer.TRACE_DIR = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
    store_mod._store = jobs_mod._engine = None
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(env)
        for o, n, v in saved:
            setattr(o, n, v)

DAY1, DAY2 = "2026-12-10", "2026-12-11"
MERGED = "2026-12-10T12:00:00+00:00"            # noon UTC: the same local date in every time zone but the far east
PID = "a1b2c3d4" + "0" * 24
CHAIN = "2026-12-09-f1"
CHECK = {"question": "Did the agent offer narrower options before it planned?", "pass_answer": "yes"}
MOOD = {"label": "iterating", "summary": "small loops", "quote": "which test command", "evidence_turn_id": "t1"}


def run(coro):
    return asyncio.run(coro)


def _store() -> SqliteStore:
    return SqliteStore(Path(tempfile.mkdtemp()) / "wisen.db", "local")


def _add_rule(store: SqliteStore, pid=PID, chain=CHAIN, targeted=True, merged_at=MERGED, created=MERGED) -> None:
    report = {"verdict": "better", "cases": [{"case_id": "c1", "cohort": "targeted" if targeted else "clean",
                                              "check": CHECK if targeted else None}]}
    payload = {"diff": "+Offer narrower options.\n", "rationale": "The agent planned first."}
    if chain:
        payload["chain_id"] = chain
    with store.transaction() as conn:
        conn.execute("INSERT INTO proposals (id, user_id, target, state, payload, expires_at, created_at, updated_at) "
                     "VALUES (?, 'local', 'demo:CLAUDE.md', 'merged', ?, NULL, ?, ?)",
                     (pid, json.dumps(payload), created, created))
        conn.execute("INSERT INTO proposal_git (proposal_id, user_id, git_dir, work_tree, path, branch, base_commit, "
                     "commit_sha, applied_at, merged_at) VALUES (?, 'local', '', '/w', 'CLAUDE.md', 'b', 'x', 'y', ?, ?)",
                     (pid, created, merged_at))
        conn.execute("INSERT INTO proposal_replays (proposal_id, user_id, verdict, report, at) VALUES (?, 'local', 'better', ?, ?)",
                     (pid, json.dumps(report), created))


def _reflection(store: SqliteStore, day: str, *chains: str) -> None:
    mood = {"label": "iterating", "summary": "s", "quote": "q", "evidence_turn_id": "t1"}
    frictions = [{"kind": "unclear-prompt", "title": "t", "detail": "d", "quote": "q", "evidence_turn_id": "t1",
                  "status": "recurring", "recurring_days": [], "continues_friction_id": "", "continues_friction_quote": "",
                  "friction_id": f"{day}-f{i}", "chain_id": c} for i, c in enumerate(chains, 1)]
    run(store.upsert_reflection({
        "date": day, "aha": None, "frictions": frictions, "core_questions": [], "yesterday_changes": [],
        "user_mood": mood, "agent_mood": mood, "topics": [], "alignment_score": 0.5, "alignment_label": "friction",
        "harness_proposals": []}))


def _observed(store: SqliteStore, day: str, *answers: tuple[str, str]) -> None:
    """A saved observation whose Observer recorded these (watch id, answer) situations."""
    items = [{"watch_id": w, "turn_id": f"t{i}", "quote": "q", "answer": a} for i, (w, a) in enumerate(answers)]
    obs = {"mood_signals_user": "u", "mood_signals_agent": "a", "topics_raw": [], "key_moments": [], "commit_drift": "c",
           "friction_observed": [], "yesterday_recs_followed": [], "yesterday_recs_ignored": [], "day_summary": "s",
           "turn_corrections": [], "watched_situations": items}
    run(store.upsert_observation(day, obs, mode="full", model="m", prompt_hash="h", chunks=1))


def _status(store: SqliteStore, pid=PID) -> after_merge.Status:
    (row,) = [r for r in after_merge.merged_proposals(store) if r["id"] == pid]
    return after_merge.status(store, row)


# ── the three checks ──

def test_check_1_a_friction_of_the_chain_after_the_merge_means_the_rule_failed():
    store = _store()
    _add_rule(store)
    _reflection(store, "2026-12-09", CHAIN)                      # before the merge: the friction the rule is for
    _reflection(store, DAY1, CHAIN)                              # the day of the merge: not counted
    assert _status(store).chain_days == []
    _reflection(store, DAY2, "other-chain", CHAIN)               # another chain on the same day does not matter
    _reflection(store, "2026-12-12", "other-chain")
    st = _status(store)
    assert st.chain_days == [DAY2] and st.chain_id == CHAIN
    assert "came back on 1 day(s) after the merge, the last on 2026-12-11. The rule failed at least once." in after_merge.card(st)
    print("✓ check 1: the days after the merge with a friction of the rule's chain, no other day, no other chain")


def test_a_resolved_friction_did_not_come_back():
    store = _store()
    _add_rule(store)
    _reflection(store, DAY2, CHAIN)
    doc = run(store.get_reflection(DAY2))
    doc["frictions"][0]["status"] = "resolved"                  # the problem is gone that day: the link is kept, not counted
    run(store.upsert_reflection(doc))
    assert _status(store).chain_days == []
    assert "No friction of its chain has come back" in after_merge.card(_status(store))
    print("✓ check 1: a resolved friction of the chain is not a friction that came back")


def test_check_2_a_later_proposal_for_the_same_chain_means_the_loop_reacted():
    store = _store()
    _add_rule(store)
    _add_rule(store, "bbbbbbbb" + "0" * 24, created="2026-12-12T09:00:00+00:00", merged_at="2026-12-13T09:00:00+00:00")
    _add_rule(store, "cccccccc" + "0" * 24, chain="another", created="2026-12-12T10:00:00+00:00")
    _add_rule(store, "dddddddd" + "0" * 24, created="2026-12-01T10:00:00+00:00")        # before the merge
    st = _status(store)
    assert st.later_proposals == ["bbbbbbbb" + "0" * 24]
    assert "1 later proposal(s) were made for the same friction chain." in after_merge.card(st)
    print("✓ check 2: a proposal made after the merge for the same chain; not before, not another chain, not itself")


def test_check_3_counts_right_and_wrong_from_the_locked_pass_answer():
    store = _store()
    _add_rule(store)
    _observed(store, DAY1, (f"{PID[:8]}-c1", "no"))                                  # the day of the merge: not counted
    _observed(store, DAY2, (f"{PID[:8]}-c1", "yes"), (f"{PID[:8]}-c1", "no"), ("ffffffff-c1", "no"), (f"{PID[:8]}-c9", "no"))
    _observed(store, "2026-12-12", (f"{PID[:8]}-c1", "yes"))
    st = _status(store)
    assert (st.right, st.wrong, st.watched) == (2, 1, True)                          # yes is the pass answer; other rules ignored
    print("✓ check 3: right and wrong follow pass_answer; the merge day, other rules and unknown cases are not counted")


# ── the card ──

def test_card_text_not_enough_data_until_five_then_right_and_wrong():
    store = _store()
    _add_rule(store)
    for n in range(1, 5):
        _observed(store, f"2026-12-{10 + n}", (f"{PID[:8]}-c1", "yes"))
    text = after_merge.card(_status(store))
    assert text.startswith("Not enough data yet: the situation came up 4 of 5 times since the merge.")
    assert "No friction of its chain has come back since the merge. That does not show that the rule works" in text
    _observed(store, "2026-12-15", (f"{PID[:8]}-c1", "no"))
    text = after_merge.card(_status(store))
    assert text.startswith("Came up 5 times since the merge: right 4, wrong 1.") and "not enough data" not in text.lower()
    assert text.endswith("No friction of its chain has come back since the merge. Checks 1 and 2 ran on this machine, on the days it holds.")
    print("✓ card: not enough data yet until the situation came up 5 times, then right A, wrong B")


def test_card_says_so_when_a_rule_is_not_watched_and_never_says_fixed():
    store = _store()
    _add_rule(store, targeted=False)                                                 # the replay locked no targeted check
    text = after_merge.card(_status(store))
    assert text.startswith("Not watched: its replay locked no behavior check")
    assert "That does not show that the rule works" in text and "fixed" not in text.lower()
    old = _store()
    _add_rule(old, chain=None)                                                       # made before chains existed
    assert "No friction chain was recorded for this rule." in after_merge.card(_status(old))
    print("✓ card: a rule with no replay check says it is not watched; no linked friction is never 'fixed'")


def test_alarm_when_corrections_clearly_rise_and_only_then():
    store = _store()
    _add_rule(store)

    def metrics(day: str, value):
        with store.transaction() as conn:
            conn.execute("INSERT INTO daily_metrics (user_id, date, doc) VALUES ('local', ?, ?) ON CONFLICT (user_id, date) "
                         "DO UPDATE SET doc = excluded.doc", (day, json.dumps({"corrections_per_100_turns": value})))

    for d in range(3, 10):
        metrics(f"2026-12-{d:02d}", 4.0)                                             # the 7 days before the merge
    for d in range(14, 21):
        metrics(f"2026-12-{d:02d}", 4.5)                                             # +12%: not clearly
    assert _status(store).alarm is None
    for d in range(14, 21):
        metrics(f"2026-12-{d:02d}", 6.0)                                             # +50%
    st = _status(store)
    assert st.alarm == "Alarm: corrections per 100 turns rose from 4 to 6 since the merge."
    assert st.alarm in after_merge.card(st) and "revert" not in after_merge.card(st).lower()
    for d in range(14, 21):
        metrics(f"2026-12-{d:02d}", 3.0)
    assert _status(store).alarm is None
    for d in range(14, 21):
        metrics(f"2026-12-{d:02d}", 6.0)
    old = _store()
    _add_rule(old, merged_at="2026-10-01T12:00:00+00:00", created="2026-10-01T12:00:00+00:00")
    with old.transaction() as conn:                                                  # a rule merged months ago: no alarm for it
        for d in range(3, 10):
            conn.execute("INSERT INTO daily_metrics (user_id, date, doc) VALUES ('local', ?, ?)",
                         (f"2026-09-{d:02d}", json.dumps({"corrections_per_100_turns": 4.0})))
        for d in range(14, 21):
            conn.execute("INSERT INTO daily_metrics (user_id, date, doc) VALUES ('local', ?, ?)",
                         (f"2026-12-{d:02d}", json.dumps({"corrections_per_100_turns": 6.0})))
    assert _status(old).alarm is None
    print("✓ alarm: a clear rise of the 7-day median of corrections only; it is a line on the card, never a verdict")


# ── if it fails ──

def test_the_past_proposals_list_says_a_friction_came_back_after_a_rule():
    store = _store()
    _add_rule(store)
    _reflection(store, DAY2, CHAIN)
    _reflection(store, "2026-12-13", CHAIN)
    tools = HarnessTools(LocalFiles(), store, None, set())
    text = run(tools.list_past_file_proposals(10))
    assert "merged 2026-12-10; the friction came back after this rule, on 2026-12-11, 2026-12-13" in text, text
    quiet = _store()
    _add_rule(quiet)
    assert "came back" not in run(HarnessTools(LocalFiles(), quiet, None, set()).list_past_file_proposals(10))
    assert "came back" not in describe({"state": "merged", "decision": None, "merged_at": MERGED, "target": "t",
                                        "created_at": MERGED, "payload": {}, "came_back": []})
    print("✓ list_past_file_proposals: 'came back after this rule' with the days, only when a chain friction came back")


# ── the card reaches the dashboard ──

def test_the_card_goes_up_as_a_packet_and_the_server_shows_the_latest():
    from wisen.cloud.mailbox import Mailbox
    from wisen.cloud.worker import _cards
    from wisen.packets import after_merge_packet, receive

    store = _store()
    _add_rule(store)
    assert {pid: after_merge.card(st) for pid, st in _cards(store).items()} == {PID: after_merge.card(_status(store))}
    with store.transaction() as conn:                                                # a proposal kept local never goes up
        conn.execute("INSERT INTO cloud_state (user_id, key, value, at) VALUES ('local', ?, 'x', ?)",
                     (f"local:proposal:{PID}", MERGED))
    assert _cards(store) == {}
    mailbox = Mailbox(_TMP / "server.db", sender=None)
    for card in ("Not enough data yet: the situation came up 1 of 5 times since the merge.",
                 "Came up 5 times since the merge: right 5, wrong 0."):
        packet = after_merge_packet(PID, card, user="vela", device_id="dev1")
        assert mailbox._store_packet("vela", "dev1", receive(packet, mailbox.accepted))
    assert mailbox.inbox_details("vela")[PID]["after_merge"] == "Came up 5 times since the merge: right 5, wrong 0."
    print("✓ cloud: a card goes up for an uploaded proposal; the server keeps the latest one for the card")


# ── the faked nightly run ──

def _repo() -> Path:
    repo = DEV / "demo"
    repo.mkdir(parents=True)
    (repo / "CLAUDE.md").write_text("# Demo\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "d", "GIT_AUTHOR_EMAIL": "d@example.invalid",
           "GIT_COMMITTER_NAME": "d", "GIT_COMMITTER_EMAIL": "d@example.invalid"}
    for cmd in (["init", "-q", "-b", "main"], ["add", "CLAUDE.md"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), *cmd], env=env, check=True, capture_output=True)
    (HOME / ".claude").mkdir(parents=True, exist_ok=True)
    (HOME / ".claude" / "CLAUDE.md").write_text("- Be brief.\n")
    return repo


def _session(day: str, text: str) -> NormalizedSession:
    at = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    turns = [Turn(role="user", content=text, timestamp=at),
             Turn(role="assistant", content="npm test", timestamp=at + timedelta(minutes=1))]
    return NormalizedSession(session_id=f"s-{day}", source="claude-code", project_path=str(DEV / "demo"),
                             project_name="demo", date=day, started_at=at, ended_at=at + timedelta(minutes=1),
                             turns=turns, metadata=SessionMetadata(total_turns=2, user_turns=1, assistant_turns=1,
                                                                    session_length_minutes=1), raw_source_path="x")


def test_a_faked_nightly_run_links_a_day_2_friction_to_day_1_and_records_one_watched_situation():
    with _sandbox():
        _nightly_run()


def _nightly_run() -> None:
    _repo()
    sessions = {DAY1: _session(DAY1, "which test command, again?"), DAY2: _session(DAY2, "which test command, once more?")}
    prompts, tool_replies, current = [], [], [DAY1]

    async def generate(system_prompt, user_prompt, output_type, model):
        day, s = current[0], sessions[current[0]]
        prompts.append(user_prompt)
        item = []
        if day == DAY2:                                  # the Observer reads the watch list from its prompt (full mode)
            (watch_id,) = re.findall(r"watch_id: (\S+)", user_prompt)
            item = [{"watch_id": watch_id, "turn_id": agent.turn_id(s, 0), "quote": "which test command", "answer": "no"}]
        return DayObservation.model_validate({
            "mood_signals_user": "u", "mood_signals_agent": "a", "topics_raw": ["tests"], "commit_drift": "none",
            "friction_observed": [], "yesterday_recs_followed": [], "yesterday_recs_ignored": [], "day_summary": "s",
            "key_moments": [{"session_source": "claude-code", "turn_id": agent.turn_id(s, 0),
                             "quote": s.turns[0].content, "significance": "asked"}],
            "watched_situations": item})

    async def synthesize(tools, context, model):
        day, s = current[0], sessions[current[0]]
        friction = {"kind": "unclear-prompt", "title": "Test command guessed", "detail": "The agent never knew the command.",
                    "quote": "which test command", "evidence_turn_id": agent.turn_id(s, 0), "status": "new",
                    "recurring_days": []}
        harness = []
        if day == DAY1:
            harness = [{"about": "Test command guessed", "needs_change": True, "reason": "It blocked a day.",
                        "target": "file", "target_file": "demo:CLAUDE.md", "scope_reason": "Every task runs tests.",
                        "old_text": "# Demo\n", "new_text": "# Demo\n\nRun `make test`.\n",
                        "evidence": [{"date": DAY1, "quote": "which test command"}]}]
        else:                                            # the model searches the past and links by meaning
            listed = await tools.call("list_past_reflections", {"before_date": DAY2, "limit": 5})
            tool_replies.append(listed)
            (earlier,) = re.findall(r"\((?:new|recurring|resolved), (\d{4}-\d{2}-\d{2}-f\d+)\)", listed)
            friction.update(title="Agent asks for the test command again", status="new",
                            continues_friction_id=earlier, continues_friction_quote="never knew the command")
        return ReflectionDraft.model_validate({
            "date": day, "aha": None, "frictions": [friction], "core_questions": [], "user_mood": MOOD, "agent_mood": MOOD,
            "topics": [], "alignment_score": 0.5, "harness_proposals": harness}), {}

    async def ingest(date):
        return IngestResult(sessions=[sessions[date]])

    agent._generate, agent._run_synthesizer = generate, synthesize
    synthesis_job.ingest_all = synthesis_job.ingest_sessions = ingest
    synthesis_job.get_model = lambda: "test:model"
    store = store_mod.get_store()
    jobs_mod._engine = JobEngine(store, {"synthesize": synthesis_job.run_synthesis_job})
    try:
        job = run(synthesis_job.synthesize_day(DAY1))
        assert job.state == "succeeded", job.error
        (proposal,) = run(Proposals(store).list(states=("proposed",)))
        assert proposal.payload["chain_id"] == f"{DAY1}-f1"              # the chain is recorded when the proposal is made
        assert "Merged rules to watch" not in prompts[0]                 # nothing merged yet: no watch list
        # The owner approves and merges it; its replay locked one targeted check (written by the replay job; set here).
        with store.transaction() as conn:
            conn.execute("UPDATE proposals SET state = 'merged' WHERE id = ?", (proposal.id,))
            conn.execute("INSERT INTO proposal_git (proposal_id, user_id, git_dir, work_tree, path, branch, base_commit, "
                         "commit_sha, applied_at, merged_at) VALUES (?, 'local', '', '/w', 'CLAUDE.md', 'b', 'x', 'y', ?, ?)",
                         (proposal.id, MERGED, MERGED))
            conn.execute("INSERT INTO proposal_replays (proposal_id, user_id, verdict, report, at) VALUES (?, 'local', 'better', ?, ?)",
                         (proposal.id, json.dumps({"verdict": "better", "cases": [
                             {"case_id": "c1", "cohort": "targeted", "check": CHECK}]}), MERGED))
        current[0] = DAY2
        job = run(synthesis_job.synthesize_day(DAY2))
        assert job.state == "succeeded", job.error
    finally:
        jobs_mod._engine = None
    # The Observer saw the list, and never the right answer.
    assert f"watch_id: {proposal.id[:8]}-c1" in prompts[1] and CHECK["question"] in prompts[1]
    assert "pass_answer" not in prompts[1] and "pass answer" not in prompts[1].lower()
    # The day-2 friction links to day 1 and joins its chain.
    day2 = run(store.get_reflection(DAY2))
    (friction,) = day2["frictions"]
    assert friction["continues_friction_id"] == f"{DAY1}-f1" and friction["chain_id"] == f"{DAY1}-f1"
    assert friction["friction_id"] == f"{DAY2}-f1" and friction["status"] == "recurring"
    assert f"({'new'}, {DAY1}-f1)" in tool_replies[0]                      # the tool showed the id the model copied
    # One watched situation was recorded, kept by the evidence check, and answered "no" against a pass answer of "yes".
    row = run(store.get_observation(DAY2))
    (situation,) = row["observation"]["watched_situations"]
    assert situation["answer"] == "no" and situation["watch_id"] == f"{proposal.id[:8]}-c1"
    assert run(store.get_observation(DAY1))["observation"]["watched_situations"] == []
    # The three checks and the card read exactly that.
    (merged,) = after_merge.merged_proposals(store)
    st = after_merge.status(store, merged)
    assert st.chain_days == [DAY2] and st.later_proposals == [] and (st.right, st.wrong) == (0, 1)
    card = after_merge.card(st)
    assert card.startswith("Not enough data yet: the situation came up 1 of 5 times since the merge.")
    assert "The rule failed at least once." in card
    # The next night, the Synthesizer's tool says the friction came back after the rule.
    tools = HarnessTools(LocalFiles(), store, None, set())
    assert f"the friction came back after this rule, on {DAY2}" in run(tools.list_past_file_proposals(10))
    print("✓ nightly run (faked): the day-2 friction joins day 1's chain, one watched situation is recorded, the card follows")
