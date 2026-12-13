"""
The Synthesizer proposes the harness changes (plan step 9): the three harness tools, the check of each
`harness_proposals` item, the Observer's view of yesterday's changes, and the synthesis job's proposal
steps. No model call: the Synthesizer and the Observer are faked, git runs with an empty global config,
and nothing outside the temp dir is read or written.
Run from the repo root:  python3 -m tests.test_harness_proposals
"""
import asyncio
import json
import os
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="wisen-harness-"))
HOME = _TMP / "home"
DEV = _TMP / "dev"
(_TMP / "gitconfig").write_text("")
os.environ.update({
    "WISEN_ROOT_DIR": str(HOME), "GIT_SCAN_DIRS": str(DEV), "WISEN_GARDENER_HOME_REPO": str(_TMP / "home.git"),
    "WISEN_GARDENER_REPLAY_CASES": "0",           # no replay: it would run coding agents
    "WISEN_DB_PATH": str(_TMP / "job.db"), "WISEN_USER_ID": "local", "WISEN_EGRESS_LOG": str(_TMP / "egress.log"),
    "GIT_CONFIG_GLOBAL": str(_TMP / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
})

from tests.test_reflection_fields import _sentences
from wisen import jobs as jobs_mod
from wisen import store as store_mod
from wisen.gardener.targets import LocalFiles, SnapshotFiles
from wisen.ingestion.normalizer import NormalizedSession, SessionMetadata, Turn
from wisen.ingestion.pipeline import IngestResult
from wisen.jobs import JobEngine, PermanentFailure
from wisen.proposals import Proposals
from wisen.store import SqliteStore
from wisen.synthesis import agent, harness, history_tools, search_observer
from wisen.synthesis import job as synthesis_job
from wisen.synthesis.harness_tools import HarnessTools, tool_specs
from wisen.synthesis.schema import (
    DayObservation,
    HarnessProposal,
    KeyMoment,
    ReflectionDraft,
)

search_observer.TRACE_DIR = Path(tempfile.mkdtemp())    # never the developer's ~/.wisen
history_tools.TRACE_DIR = Path(tempfile.mkdtemp())

DAY = "2026-12-10"
BEFORE = "2026-12-09"
QUOTE = "how do I run the tests?"
MOOD = {"label": "iterating", "summary": "small loops", "quote": QUOTE, "evidence_turn_id": "t1"}
MOMENTS = [KeyMoment(session_source="claude-code", turn_id="t1", quote="which test command, again?", significance="s")]


def snapshot(*targets: str) -> SnapshotFiles:
    return SnapshotFiles({t: {"text": f"text of {t}\n", "base_blob": None, "device_id": "d1"} for t in targets})


def run(coro):
    return asyncio.run(coro)


def _store(*docs) -> SqliteStore:
    store = SqliteStore(Path(tempfile.mkdtemp()) / "wisen.db", "local")
    for d in docs:
        run(store.upsert_reflection(d))
    return store


def past(day: str = BEFORE) -> dict:
    return {"date": day, "frictions": [{"quote": QUOTE}], "aha": None}


def item(**kw) -> dict:
    base = {"about": "Test command guessed", "needs_change": True, "reason": "It shows on two days.",
            "target": "file", "target_file": "demo:CLAUDE.md", "scope_reason": "Every task runs tests.",
            "old_text": "text of demo:CLAUDE.md\n", "new_text": "text of demo:CLAUDE.md\nRun `make test`.\n",
            "evidence": [{"date": DAY, "quote": "which test command"}]}
    return {**base, **kw}


def friction(title: str = "Test command guessed", status: str = "new") -> dict:
    return {"kind": "unclear-prompt", "title": title, "detail": "d", "quote": "which test command", "evidence_turn_id": "t1",
            "status": status, "recurring_days": []}


def checked(items: list[dict], files=None, store=None, moments=MOMENTS, chains=None, frictions=None,
            questions=None) -> harness.Checked:
    draft = ReflectionDraft.model_validate({
        "date": DAY, "aha": None, "frictions": [friction()] if frictions is None else frictions, "core_questions": questions or [], "user_mood": MOOD, "agent_mood": MOOD,
        "topics": [], "alignment_score": 0.5, "harness_proposals": items})
    return run(harness.check(draft, moments, store or _store(past()), files or snapshot("demo:CLAUDE.md"), DAY,
                             {} if chains is None else chains))


# ── the tools ──

def test_the_loaded_files_by_harness_and_project():
    files = snapshot("home:.claude/CLAUDE.md", "home:.claude/skills/tdd/SKILL.md", "home:.claude/skills/idle/SKILL.md",
                     "demo:CLAUDE.md", "demo:docs/CLAUDE.md", "demo:.claude/skills/ship/SKILL.md", "demo:AGENTS.md",
                     "home:.codex/AGENTS.md", "other:CLAUDE.md")
    tools = HarnessTools(files, None, [("claude-code", "demo"), ("codex", "demo"), ("pi", "demo"),
                                       ("claude-code", "demo")], {"tdd"})
    out = run(tools.list_instruction_files_loaded())
    assert out.startswith("Harnesses that ran today and the files that each reads. "
                          "No file that wisen may change is known for: pi (projects: demo).")
    claude, codex = out.split("\ncodex\n")
    assert claude.count("project demo:") == 1 and "other" not in out, out          # a project listed once; only today's
    assert "    home:.claude/skills/tdd/SKILL.md (skill tdd, used today)" in claude
    assert "    home:.claude/skills/idle/SKILL.md (skill idle)" in claude
    assert "    demo:CLAUDE.md" in claude and "    demo:docs/CLAUDE.md" in claude and "AGENTS.md" not in claude
    assert "demo:.claude/skills/ship/SKILL.md (skill ship)" in claude
    assert "    home:.codex/AGENTS.md" in codex and "    demo:AGENTS.md" in codex and "CLAUDE.md" not in codex
    missing = run(HarnessTools(snapshot("home:.claude/CLAUDE.md", "demo:CLAUDE.md"), None,
                               [("opencode", "demo"), ("opencode", "scratch")], set()).list_instruction_files_loaded())
    assert "missing: home:.config/opencode/AGENTS.md" in missing and "missing: demo:AGENTS.md" in missing, missing
    assert "project scratch: not a repo that wisen can change" in missing and "scratch:AGENTS.md" not in missing, missing
    nothing = run(HarnessTools(files, None, [("pi", "demo")], set()).list_instruction_files_loaded())
    assert nothing.endswith("No harness with such a file."), nothing
    print("✓ list_instruction_files_loaded: per harness, the files it reads; skills named and marked; missing ones shown")


def test_the_server_holds_no_sessions():
    out = run(HarnessTools(snapshot("home:.claude/CLAUDE.md", "demo:CLAUDE.md"), None, None, set())
              .list_instruction_files_loaded())
    assert out.startswith("The server holds no sessions") and "project demo:" in out and "codex" not in out, out
    print("✓ list_instruction_files_loaded: with no sessions known it says so and lists what was uploaded")


def _repo() -> Path:
    repo = DEV / "demo"
    if (repo / ".git").exists():
        return repo
    repo.mkdir(parents=True)
    (repo / "CLAUDE.md").write_text("# Demo\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "d", "GIT_AUTHOR_EMAIL": "d@example.invalid",
           "GIT_COMMITTER_NAME": "d", "GIT_COMMITTER_EMAIL": "d@example.invalid"}
    for cmd in (["init", "-q", "-b", "main"], ["add", "CLAUDE.md"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), *cmd], env=env, check=True, capture_output=True)
    (HOME / ".claude").mkdir(parents=True, exist_ok=True)
    (HOME / ".claude" / "CLAUDE.md").write_text("- Be brief.\n")
    return repo


def test_read_a_file_and_the_past_proposals_on_a_laptop():
    repo = _repo()
    store = _store()
    tools = HarnessTools(LocalFiles({"demo": repo}), store, [("claude-code", "demo")], set())
    listed = run(tools.list_instruction_files_loaded())
    assert "    home:.claude/CLAUDE.md" in listed and "    demo:CLAUDE.md" in listed, listed
    assert run(tools.read_instruction_file("demo:CLAUDE.md")) == "# Demo\n"
    assert run(tools.read_instruction_file("demo:docs/CLAUDE.md")) == "demo:docs/CLAUDE.md does not exist yet."
    for bad in ("demo:src/app.py", "nope:CLAUDE.md", "CLAUDE.md"):
        try:
            run(tools.read_instruction_file(bad))
            raise AssertionError(bad)
        except Exception as e:  # noqa: BLE001 - the tool's own error, read by the model
            assert type(e).__name__ in ("ToolError",), (bad, e)
    assert run(tools.list_past_file_proposals(5)) == "No past file proposals."
    run(Proposals(store).create("demo:CLAUDE.md", {"diff": "+++ b/x\n+a rule\n", "rationale": "why", "evidence": []},
                                request_id="r1", actor="synthesizer"))
    assert "- demo:CLAUDE.md" in run(tools.list_past_file_proposals(5))
    assert tools.files_read == {"demo:CLAUDE.md", "demo:docs/CLAUDE.md"}
    print("✓ read_instruction_file and list_past_file_proposals: text from the repo, fate from the proposal tables")


def test_dispatch_errors_come_back_as_text_and_the_trace_names_the_files():
    t = history_tools.HistoryTools(_store(past()), DAY, snapshot("demo:CLAUDE.md"), None, set())
    assert run(t.call("read_instruction_file", {"target": "demo:src/app.py"})).startswith("error: ")
    assert run(t.call("list_past_file_proposals", {"limit": 0})).startswith("error: limit")
    assert run(t.call("read_instruction_file", {"target": "demo:CLAUDE.md"})) == "text of demo:CLAUDE.md\n"
    assert t.summary()["files_read"] == ["demo:CLAUDE.md"] and t.summary()["tool_calls"] == 3
    print("✓ tools: a bad call is answered as text; the trace lists the files read, no text")


def test_tool_text_is_in_simple_english():
    for name, (description, schema) in tool_specs().items():
        words = [s for s in _sentences(description)]
        assert all(len(s.split()) <= 25 for s in words) and ";" not in description, (name, words)
        assert name.split("_")[0] in ("list", "read"), name           # named like an API endpoint: verb, then thing
    print("✓ tools: three names, each a verb and what it returns; descriptions in short sentences")


# ── the check ──

def test_each_kind_is_kept_or_dropped_by_its_own_checks():
    owner = item(target="owner", target_file=None, scope_reason=None, old_text=None, new_text=None,
                 change="Give the test command in your first message.")
    model = item(target="model", target_file=None, scope_reason=None, old_text=None, new_text=None,
                 change="Use a stronger model for long refactors.")
    no = item(needs_change=False, reason="One-off.", target="file", change="stray", evidence=[])
    result = checked([item(), owner, model, no])
    assert [h.target for h in result.kept] == ["file", "owner", "model", None]
    file_item, _, _, no_change = result.kept
    assert file_item.old_text is None and file_item.new_text is None and file_item.change is None   # the edit is in the diff
    assert no_change.needs_change is False and no_change.change is None and no_change.target_file is None
    (draft,) = result.drafts
    assert draft.target == "demo:CLAUDE.md" and "+Run `make test`." in draft.diff
    assert draft.evidence == [f"{DAY}: which test command"] and draft.rationale.endswith("Every task runs tests.")
    assert result.counts == {"considered": 4, "no_change": 1, "kept": {"file": 1, "owner": 1, "model": 1},
                             "dropped": 0, "dropped_by_reason": {}, "file_items_without_chain": 1,
                             "frictions_without_item": 0, "core_questions_without_item": 0}
    print("✓ check: a file edit becomes a draft, owner and model items stay, a no is kept as an answer")


def test_a_file_item_records_the_chain_of_the_friction_it_names():
    from wisen.gardener import loop

    named = item(about="  TEST command   guessed ")        # whitespace and case do not matter
    other = item(about="which test command", target_file="demo:AGENTS.md",
                 old_text="text of demo:AGENTS.md\n", new_text="text of demo:AGENTS.md\nName the test command.\n")
    owner = item(target="owner", target_file=None, scope_reason=None, old_text=None, new_text=None,
                 change="Give the test command in your first message.")
    files = snapshot("demo:CLAUDE.md", "demo:AGENTS.md")
    result = checked([named, other, owner], files=files, chains={"Test command guessed": "2026-12-07-f1"})
    assert [d.chain_id for d in result.drafts] == ["2026-12-07-f1", None]       # about a key moment: no chain
    assert result.counts["file_items_without_chain"] == 1 and result.counts["kept"]["file"] == 2
    store = _store()
    ids = loop.record_proposals(store, Proposals(store), result.drafts, {}, DAY)
    payloads = [run(Proposals(store).get(i)).payload for i in ids]
    assert [p.get("chain_id") for p in payloads] == ["2026-12-07-f1", None]     # recorded when the proposal is made
    print("✓ check: a file proposal records the chain of its friction; no model search, no chain for a key moment")


def test_the_reason_each_item_is_dropped_is_counted():
    cases = {
        "bad_shape": [item(target=None), item(target_file=None), item(new_text=None), item(scope_reason=None),
                      item(target="owner", change=None), item(target="model", change="")],
        "no_evidence": [item(evidence=[])],
        "evidence_not_found": [item(evidence=[{"date": DAY, "quote": "never said"}]),
                               item(evidence=[{"date": BEFORE, "quote": "never said"}]),
                               item(evidence=[{"date": "2020-01-01", "quote": "which test command"}]),
                               item(evidence=[{"date": "2099-01-01", "quote": "which test command"}]),
                               item(evidence=[{"date": DAY, "quote": "which test command"},
                                              {"date": BEFORE, "quote": "never said"}])],
        "target_refused": [item(target_file="demo:src/app.py"), item(target_file="elsewhere:CLAUDE.md")],
        "old_text_not_once": [item(old_text="absent"), item(old_text="o")],
        "no_change": [item(new_text="text of demo:CLAUDE.md\n")],
        "secret_or_path": [item(new_text="text of demo:CLAUDE.md\nmail me at someone@example.com\n"),
                           item(new_text="text of demo:CLAUDE.md\nsee /Users/alice/work\n")],
    }
    for why, items in cases.items():
        for it in items:
            result = checked([it], files=snapshot("demo:CLAUDE.md", "demo:docs/CLAUDE.md"))
            assert not result.kept and not result.drafts, (why, it)
            assert result.counts["dropped_by_reason"] == {why: 1}, (why, result.counts, it)
    # An unknown target kind never gets as far: the schema refuses it.
    try:
        checked([item(target="repo")])
        raise AssertionError("an unknown target kind was accepted")
    except Exception as e:  # noqa: BLE001
        assert "target" in str(e)
    print("✓ check: shape, evidence, allow-list, old text, secrets and paths each drop the item, counted by reason")


def test_an_item_keeps_at_most_five_quotes():
    many = item(evidence=[{"date": DAY, "quote": "which test command"}] * 7)
    result = checked([many])
    assert len(result.drafts) == 1 and len(result.drafts[0].evidence) == harness.MAX_EVIDENCE
    print("✓ check: an item keeps its first five quotes, so the cloud packet's cap is never hit")


def test_the_evidence_pool_is_the_day_it_names():
    store = _store(past(BEFORE))
    in_past = item(evidence=[{"date": BEFORE, "quote": "how do … tests?"}])
    assert len(checked([in_past], store=store).drafts) == 1                   # the stored Reflection of that day, … skips text
    draft_quote = ReflectionDraft.model_validate({
        "date": DAY, "aha": None, "frictions": [friction()], "core_questions": [], "user_mood": {**MOOD, "quote": "my own words"},
        "agent_mood": MOOD, "topics": [], "alignment_score": 0.5,
        "harness_proposals": [item(evidence=[{"date": DAY, "quote": "my own words"}])]})
    result = run(harness.check(draft_quote, [], store, snapshot("demo:CLAUDE.md"), DAY, {}))
    assert len(result.drafts) == 1, result.counts                             # a quote of the day's Reflection draft
    print("✓ check: a past day's quote is in that day's Reflection; today's is a key moment or the draft's own quote")


def test_one_open_proposal_per_file_and_never_the_same_change_twice():
    store = _store(past())
    first = checked([item(), item(old_text="text of demo:CLAUDE.md\n", new_text="x\n")], store=store)
    assert len(first.drafts) == 1 and first.counts["dropped_by_reason"] == {"file_has_open_proposal": 1}
    d = first.drafts[0]
    made = run(Proposals(store).create(d.target, {"diff": d.diff, "rationale": "r", "evidence": []},
                                       request_id="p1", actor="synthesizer"))
    again = checked([item()], store=store)
    assert not again.drafts and again.counts["dropped_by_reason"] == {"file_has_open_proposal": 1}, again.counts
    run(Proposals(store).decide(made.id, "rejected", request_id="d1", actor="web", note="no"))
    again = checked([item()], store=store)       # no longer open, but the same change before
    assert again.counts["dropped_by_reason"] == {"same_change_before": 1}, again.counts
    other = checked([item(new_text="text of demo:CLAUDE.md\nA different rule.\n")], store=store)
    assert len(other.drafts) == 1
    print("✓ check: a file with an open proposal is skipped; the same change is never proposed again")


def test_a_file_that_cannot_be_read_drops_the_item_and_the_tool_answers_in_text():
    from wisen.gardener.git import GitError

    class Broken(SnapshotFiles):
        def open(self, name):
            raise GitError("bad ref")

        def list(self):
            raise OSError("disk gone")

    files = Broken({})
    result = checked([item()], files=files)
    assert not result.drafts and result.counts["dropped_by_reason"] == {"file_unreadable": 1}, result.counts
    t = history_tools.HistoryTools(_store(past()), DAY, files, None, set())
    assert "could not read demo:CLAUDE.md: bad ref" in run(t.call("read_instruction_file", {"target": "demo:CLAUDE.md"}))
    assert run(t.call("list_instruction_files_loaded", {})).startswith("error: could not list the files: disk gone")
    print("✓ check: an unreadable file drops its item, counted; the tools answer an unreadable file in text")


def test_a_server_draft_never_writes_a_placeholder():
    files = SnapshotFiles({"home:.claude/CLAUDE.md": {"text": "- Mail <email>.\n- Be brief.\n", "base_blob": "a" * 40,
                                                       "device_id": "d1"}})
    bad = item(target_file="home:.claude/CLAUDE.md", old_text="- Mail <email>.\n", new_text="- Mail <email> now.\n")
    result = checked([bad], files=files)
    assert result.counts["dropped_by_reason"] == {"placeholder": 1}, result.counts
    print("✓ check: a draft on the server's redacted text that would write a placeholder is dropped")


def test_a_day_with_no_friction_has_an_empty_list():
    result = checked([], frictions=[])
    assert result.kept == [] and result.drafts == [] and result.counts["considered"] == 0
    assert result.counts["frictions_without_item"] == 0
    print("✓ check: a day with no friction and no item is complete")


# ── coverage and the source of an item ──

def owner_item(about: str, **kw) -> dict:
    return item(about=about, target="owner", target_file=None, scope_reason=None, old_text=None, new_text=None,
                change="Give the test command in your first message.", **kw)


def test_a_friction_with_no_item_is_counted_and_the_reflection_saves():
    two = [friction(), friction("Merge gate blocks PRs"), friction("Old slow build", status="resolved")]
    result = checked([owner_item("Test command guessed")], frictions=two)
    assert len(result.kept) == 1 and result.counts["frictions_without_item"] == 1       # resolved needs no item
    result = checked([owner_item("Test command guessed"), owner_item("merge gate  BLOCKS PRs")], frictions=two)
    assert result.counts["frictions_without_item"] == 0 and len(result.kept) == 2       # whitespace and case do not matter
    result = checked([], frictions=two)
    assert result.counts["frictions_without_item"] == 2 and result.kept == []
    print("✓ check: a friction with no item is counted, a resolved one is not asked for, nothing fails")


def test_an_item_about_a_title_nobody_wrote_is_dropped_and_counted():
    result = checked([owner_item("A friction nobody wrote"), item(about="Another", needs_change=False, reason="r",
                                                                  target=None, evidence=[])])
    assert result.kept == [] and result.counts["dropped_by_reason"] == {"about_not_found": 2}, result.counts
    assert result.counts["frictions_without_item"] == 1          # the friction of the day got no item
    print("✓ check: an item about a title that is no friction of the day is dropped, a no-change item too")


def test_an_item_can_be_about_a_key_moment():
    real = owner_item("which test command")                              # inside the quote of the key moment
    cut = owner_item("which … again")                                    # … skips text, as in the evidence check
    fake = owner_item("a rule the owner never said")
    result = checked([owner_item("Test command guessed"), real, cut, fake])
    assert [h.about for h in result.kept] == ["Test command guessed", "which test command", "which … again"]
    assert result.counts["dropped_by_reason"] == {"about_not_found": 1}, result.counts
    result = checked([item(about="which test command")], frictions=[])
    (draft,) = result.drafts
    assert draft.chain_id is None and result.counts["file_items_without_chain"] == 1   # a moment has no chain
    print("✓ check: a key-moment source is kept for a real quote and dropped for a fake one")


def core_question(text: str = "Why does the build need two commands?") -> dict:
    return {"question": text, "why_now": "It came up again.", "first_seen": DAY, "status": "new",
            "quote": "which test command", "evidence_turn_id": "t1"}


def test_an_item_can_be_about_a_core_question():
    asked = [core_question(), core_question("Who owns the release gate?")]
    real = owner_item("why does the build  NEED two commands?")      # whitespace and case do not matter
    fake = owner_item("Why does the build need three commands?")
    result = checked([owner_item("Test command guessed"), real, fake], questions=asked)
    assert [h.about for h in result.kept] == ["Test command guessed", "why does the build  NEED two commands?"]
    assert result.counts["dropped_by_reason"] == {"about_not_found": 1}, result.counts
    assert result.counts["core_questions_without_item"] == 1          # "Who owns the release gate?" got no item
    result = checked([item(about="Why does the build need two commands?")], questions=asked, frictions=[])
    (draft,) = result.drafts
    assert draft.chain_id is None and result.counts["file_items_without_chain"] == 1   # a question has no chain
    print("✓ check: a core-question source is kept for a real question and dropped for a fake one")


def test_a_core_question_with_no_item_is_counted_and_the_reflection_saves():
    asked = [core_question(), core_question("Who owns the release gate?")]
    result = checked([owner_item("Test command guessed")], questions=asked)
    assert len(result.kept) == 1 and result.counts["core_questions_without_item"] == 2
    assert result.counts["frictions_without_item"] == 0
    result = checked([owner_item("Test command guessed"), item(about="Who owns the release gate?", needs_change=False,
                                                              reason="No cost.", target=None, evidence=[])], questions=asked)
    assert result.counts["core_questions_without_item"] == 1 and len(result.kept) == 2   # a "no" answers it
    bad_shape = item(about="Who owns the release gate?", target="owner", change=None)       # a later check drops it
    result = checked([bad_shape], questions=asked[1:], frictions=[])
    assert result.kept == [] and result.counts["dropped_by_reason"] == {"bad_shape": 1}
    assert result.counts["core_questions_without_item"] == 0          # it still answered the question
    result = checked([], questions=None)
    assert result.counts["core_questions_without_item"] == 0
    print("✓ check: a core question with no item is counted, a no-change item answers it, nothing fails")


# ── the stored name of the field ──

def test_a_stored_item_with_the_old_field_name_still_loads():
    old = {"friction": "Test command guessed", "needs_change": False, "reason": "r"}
    assert HarnessProposal.model_validate(old).about == "Test command guessed"
    assert "friction" not in HarnessProposal.model_validate(old).model_dump()
    from wisen.synthesis.legacy import convert
    doc = {"date": DAY, "harness_proposals": [old, {"about": "x", "needs_change": False, "reason": "r"}]}
    new = convert(doc)
    assert [h["about"] for h in new["harness_proposals"]] == ["Test command guessed", "x"]
    assert convert(new) is new                                          # converted once
    print("✓ the old field name loads, and the stored document is converted to the new name")


# ── yesterday ──

def test_the_observer_sees_yesterdays_owner_and_model_changes_only():
    doc = {"date": BEFORE, "harness_proposals": [
        {"about": "x", "needs_change": True, "reason": "r", "target": "owner", "change": "Say the command first."},
        {"about": "x", "needs_change": True, "reason": "r", "target": "model", "change": "Use Opus for refactors."},
        {"about": "x", "needs_change": True, "reason": "r", "target": "file", "target_file": "demo:CLAUDE.md"},
        {"about": "y", "needs_change": False, "reason": "one-off"}]}
    text = agent._format_yesterday(doc)
    assert "→ [owner] Say the command first." in text and "→ [model] Use Opus for refactors." in text
    assert "CLAUDE.md" not in text and "one-off" not in text and "Recommendations" not in text, text
    print("✓ yesterday: the Observer reads the owner and model changes to follow up; file changes are proposals")


# ── the job ──

def _session(day: str) -> NormalizedSession:
    at = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    turns = [Turn(role="user", content="which test command, again?", timestamp=at),
             Turn(role="assistant", content="npm test", timestamp=at + timedelta(minutes=1))]
    return NormalizedSession(session_id="s1", source="claude-code", project_path=str(DEV / "demo"), project_name="demo",
                             date=day, started_at=at, ended_at=at + timedelta(minutes=1), turns=turns,
                             metadata=SessionMetadata(total_turns=2, user_turns=1, assistant_turns=1,
                                                      session_length_minutes=1), raw_source_path="x")


def _fake_models(session: NormalizedSession, seen: list, fail_save_once: list) -> None:
    async def generate(system_prompt, user_prompt, output_type, model):
        return DayObservation.model_validate({
            "mood_signals_user": "u", "mood_signals_agent": "a", "topics_raw": ["tests"], "commit_drift": "none",
            "friction_observed": [], "yesterday_recs_followed": [], "yesterday_recs_ignored": [], "day_summary": "s",
            "key_moments": [{"session_source": "claude-code", "turn_id": agent.turn_id(session, 0),
                             "quote": "which test command, again?", "significance": "asked"}]})

    async def synthesize(tools, context, model):
        seen.append(await tools.call("list_instruction_files_loaded", {}))
        seen.append(await tools.call("read_instruction_file", {"target": "demo:CLAUDE.md"}))
        frictions = [{"kind": "unclear-prompt", "title": title, "detail": "d", "quote": "which test command, again?",
                      "evidence_turn_id": agent.turn_id(session, 0), "status": "new", "recurring_days": []}
                     for title in ("Test command guessed", "Prompts are vague")]
        draft = {"date": DAY, "aha": None, "frictions": frictions, "core_questions": [], "user_mood": MOOD,
                 "agent_mood": MOOD, "topics": [], "alignment_score": 0.5, "harness_proposals": [
                     {"about": "Test command guessed", "needs_change": True, "reason": "It blocked a day.",
                      "target": "file", "target_file": "demo:CLAUDE.md", "scope_reason": "Every task runs tests.",
                      "old_text": "# Demo\n", "new_text": "# Demo\n\nRun `make test`.\n",
                      "evidence": [{"date": DAY, "quote": "which test command"}]},
                    {"about": "Prompts are vague", "needs_change": True, "reason": "It shows on three days.",
                     "target": "owner", "change": "Give the command in the first message.",
                     "evidence": [{"date": DAY, "quote": "which test command"}]}]}
        return ReflectionDraft.model_validate(draft), {}

    async def ingest(date):
        return IngestResult(sessions=[session])

    save = agent.save_reflection

    async def flaky_save(reflection):
        if fail_save_once:
            fail_save_once.pop()
            raise PermanentFailure("the disk is full")
        await save(reflection)

    agent._generate, agent._run_synthesizer, agent.save_reflection = generate, synthesize, flaky_save
    synthesis_job.ingest_all = synthesis_job.ingest_sessions = ingest
    synthesis_job.get_model = lambda: "test:model"


def test_the_job_checks_records_proposals_and_saves_the_day_last():
    _repo()
    session = _session(DAY)
    seen: list = []
    fail = [True]
    _fake_models(session, seen, fail)
    store_mod._store = None
    store = store_mod.get_store()
    jobs_mod._engine = JobEngine(store, {"synthesize": synthesis_job.run_synthesis_job})
    try:
        # The first run dies in the last step: the proposals exist, the reflection does not.
        job = run(synthesis_job.synthesize_day(DAY))
        assert job.state == "failed" and "disk is full" in job.error, job
        assert run(store.get_reflection(DAY)) is None
        (proposal,) = run(Proposals(store).list(states=("proposed",)))
        assert proposal.target == "demo:CLAUDE.md" and proposal.payload["batch"] == DAY
        assert "+Run `make test`." in proposal.payload["diff"]
        assert proposal.payload["rationale"] == "It blocked a day. Every task runs tests."
        assert proposal.payload["evidence"] == [f"{DAY}: which test command"]
        # The day is not "already synthesized", so a rerun resumes the failed step only.
        assert run(synthesis_job.skip_reason(DAY)) is None
        job = run(synthesis_job.synthesize_day(DAY))
        assert job.state == "succeeded" and job.result == {"date": DAY, "observer_mode": "full", "proposals": 1}, job
        assert len(run(Proposals(store).list(states=None))) == 1
        reflection = run(store.get_reflection(DAY))
        by_target = {h["target"]: h for h in reflection["harness_proposals"]}
        assert set(by_target) == {"file", "owner"}
        assert by_target["file"]["old_text"] is None and by_target["file"]["new_text"] is None
        assert by_target["owner"]["change"] == "Give the command in the first message."
        assert "claude-code" in seen[0] and "    demo:CLAUDE.md" in seen[0] and seen[1] == "# Demo\n", seen
        trace = json.loads(max(history_tools.TRACE_DIR.glob(f"{DAY}-*.json")).read_text())
        assert trace["harness_proposals"]["kept"] == {"file": 1, "owner": 1, "model": 0}
        assert "Run `make test`" not in json.dumps(trace) and trace["files_read"] == ["demo:CLAUDE.md"]
        steps = [r[0] for r in store._connect().execute("SELECT name FROM job_steps ORDER BY started_at")]
        assert steps[-4:] == ["metrics", "replay:demo:CLAUDE.md", "propose", "save"], steps
        # No separate Gardener run: the only other job is the proposal's own 7-day expiry timer.
        assert {r[0] for r in store._connect().execute("SELECT kind FROM jobs")} == {"synthesize", "expire-proposal"}
    finally:
        jobs_mod._engine = None
    print("✓ job: edits are checked, replayed and recorded before the reflection is saved; a rerun makes no second proposal")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("OK")
