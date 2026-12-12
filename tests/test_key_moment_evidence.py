"""
The evidence check on key moments (no model call: observations are fixtures). Run from the repo root:
  python3 -m tests.test_key_moment_evidence
"""
import asyncio
import json
import tempfile
from pathlib import Path

from tests.test_claude_cli import _valid_observation
from tests.test_search_observer import DATE, _day, _tools
from wisen.synthesis import agent, evidence, search_observer
from wisen.synthesis.schema import DayObservation, KeyMoment


def _obs(*moments: tuple[str, str]) -> DayObservation:
    return DayObservation.model_validate({**_valid_observation(), "key_moments": [
        {"session_source": "claude-code", "turn_id": tid, "quote": q, "significance": "x"} for tid, q in moments]})


def test_quote_in_text():
    text = "No, that’s   not what I meant.\nPlease  revert the Change to the parser and run the tests again."
    q = evidence.quote_in_text
    assert q("that's not what I meant", text)                         # curly quote and spaces evened out
    assert q("REVERT THE CHANGE", text)                               # case
    assert q("No, that's not … run the tests", text)                  # … skips text, parts in order
    assert q("… revert the change", text) and q("run the tests again. …", text)   # a leading or trailing …
    assert not q("run the tests … revert the change", text)           # parts out of order
    assert not q("revert the change … revert the change", text)       # a part is not matched twice
    assert not q("deploy to production", text)                        # not in the turn
    assert not q("", text) and not q("…", text) and not q(" … … ", text)   # nothing to match
    print("✓ quote_in_text: whitespace, curly quotes, case; … parts in order; empty and wrong quotes fail")


def test_keep_verified_drops_unshown_ids_and_wrong_quotes():
    result = _day()
    s = next(x for x in result.sessions if x.session_id == "a")
    ids = [agent.turn_id(s, i) for i in range(len(s.turns))]
    texts = evidence.turn_texts(result, DATE)
    assert ids[2] in texts and "wrong file" in texts[ids[2]]
    good = (ids[2], "No, WRONG   file")
    unshown = (ids[6], "try again with the grep approach")            # a real turn the Observer was not shown
    made_up = ("0123456789abcdef", "wrong file")                      # an id that is no turn
    wrong_quote = (ids[2], "please revert everything")                # a shown turn, a quote not in it
    other_turn = (ids[0], "wrong file")                               # the quote is in another turn
    obs = _obs(good, unshown, made_up, wrong_quote, other_turn)
    dropped = evidence.keep_verified(obs, texts, {ids[0], ids[2]})
    assert dropped == 4 and [(m.turn_id, m.quote) for m in obs.key_moments] == [good]
    print("✓ keep_verified: unshown id, unknown id, quote not in its turn, quote from another turn: all dropped")


def test_git_commit_turns_have_no_address():
    git = next(x for x in _day().sessions if x.source == "git")
    assert agent.turn_id(git, 0) not in evidence.turn_texts(_day(), DATE)
    print("✓ turn_texts: only the day's agent sessions, never commits")


def test_shown_ids_reads_the_prompt():
    result = _day()
    s = next(x for x in result.sessions if x.session_id == "a")
    prompt = agent._observer_prompt(DATE, agent._build_observer_context(result, DATE, None))
    shown = evidence.shown_ids(prompt)
    assert agent.turn_id(s, 2) in shown and agent.turn_id(s, 6) in shown
    assert agent.turn_id(s, 1) not in shown                            # an agent turn carries no id in full mode
    print("✓ shown_ids: the [user-turn-id …] markers of the full-mode prompt")


def test_search_mode_counts_only_opened_turns():
    t = _tools()
    s = t.ids["s1"]
    t.read_session_turns("s1", 2, 2)
    seen_id, unseen_id = agent.turn_id(s, 2), agent.turn_id(s, 6)
    obs = _obs((seen_id, "no, wrong file"), (unseen_id, "grep approach"), (seen_id, "not in the turn"))
    assert t.keep_verified(obs) == 2
    assert [m.turn_id for m in obs.key_moments] == [seen_id]
    t.search_turns("grep approach")                                    # a search hit opens the turn too
    assert t.keep_verified(_obs((unseen_id, "the GREP approach"))) == 0
    print("✓ search mode: a key moment needs a turn a tool returned and a quote in it")


def test_search_trace_counts_dropped_moments():
    async def fake_run_sdk(tools):
        tools.call("read_session_turns", {"session": "s1", "from": 2, "to": 2})
        tid = agent.turn_id(tools.ids["s1"], 2)
        return _obs((tid, "wrong file"), (tid, "something nobody said"), ("lost", "wrong file")), {"runner": "fake"}

    saved = search_observer._run_sdk, search_observer.TRACE_DIR, search_observer.subscription_refused
    tmp = Path(tempfile.mkdtemp())
    search_observer._run_sdk, search_observer.TRACE_DIR = fake_run_sdk, tmp
    search_observer.subscription_refused = lambda models: None
    from tests.test_claude_cli import _env, _no_config
    try:
        with _no_config(), _env(WISEN_SYNTH_MODEL=None):
            obs = asyncio.run(search_observer.observe(_day(), DATE, None, "openai:x"))
    finally:
        search_observer._run_sdk, search_observer.TRACE_DIR, search_observer.subscription_refused = saved
    (path,) = tmp.glob(f"{DATE}-*.json")
    trace = json.loads(path.read_text())
    assert len(obs.key_moments) == 1 and trace["key_moments_dropped"] == 2 and trace["key_moments_kept"] == 1
    print("✓ search trace: key_moments_dropped and key_moments_kept")


def test_full_mode_checks_and_traces():
    result = _day()
    s = next(x for x in result.sessions if x.session_id == "a")
    tid = agent.turn_id(s, 2)

    async def generate(_system, _prompt, _schema, _model):
        return _obs((tid, "No, wrong file"), (tid, "never written"), (agent.turn_id(s, 1), "I will add it"))

    saved = agent._generate, search_observer.TRACE_DIR
    tmp = Path(tempfile.mkdtemp())
    agent._generate, search_observer.TRACE_DIR = generate, tmp
    try:
        obs = asyncio.run(agent.observe(result, DATE, None, "m"))
    finally:
        agent._generate, search_observer.TRACE_DIR = saved
    # the third quote is real, but an agent turn has no id in the prompt, so it was never shown
    assert [m.quote for m in obs.key_moments] == ["No, wrong file"]
    (path,) = tmp.glob(f"{DATE}-*.json")
    trace = json.loads(path.read_text())
    assert trace == {"date": DATE, "observer_mode": "full", "key_moments_dropped": 2, "key_moments_kept": 1}
    assert "wrong file" not in path.read_text().replace("key_moments", "")   # the trace holds no session text
    print("✓ full mode: checked against the ids in the prompt, count saved in a trace")


def test_chunk_part_checks_and_traces_each_part():
    result = _day()
    s = next(x for x in result.sessions if x.session_id == "a")
    tid = agent.turn_id(s, 2)

    async def generate(_system, _prompt, _schema, _model):
        return _obs((tid, "wrong file"), (tid, "never written"))

    prompt = agent._observer_prompt(DATE, agent._build_observer_context(result, DATE, None))
    saved = agent._generate, search_observer.TRACE_DIR
    tmp = Path(tempfile.mkdtemp())
    agent._generate, search_observer.TRACE_DIR = generate, tmp
    try:
        obs = asyncio.run(agent.observe_part(prompt, "m", result, DATE, 2))
    finally:
        agent._generate, search_observer.TRACE_DIR = saved
    assert len(obs.key_moments) == 1
    (path,) = tmp.glob(f"{DATE}-*-p2.json")
    assert json.loads(path.read_text())["key_moments_dropped"] == 1
    print("✓ chunk part: checked, and its count saved in the part's own trace")


def test_key_moment_needs_a_turn_id():
    try:
        KeyMoment.model_validate({"session_source": "pi", "quote": "q", "significance": "s"})
    except ValueError:
        pass
    else:
        raise AssertionError("a key moment without a turn_id was accepted")
    props = DayObservation.model_json_schema()["$defs"]["KeyMoment"]["properties"]
    assert "turn" in props["turn_id"]["description"] and "…" in props["quote"]["description"]
    print("✓ KeyMoment: turn_id is required, and the schema describes it")


def test_the_synthesizer_gets_the_two_removed_fields_from_the_facts():
    from wisen.synthesis import facts
    seen = {}

    async def generate(_system, prompt, _schema, _model):
        seen["prompt"] = prompt
        raise StopIteration

    saved = agent._generate
    agent._generate = generate
    try:
        for day_facts in (None, facts.day_facts(_day(), DATE)):
            try:
                asyncio.run(agent.reflect(_obs(), None, [], DATE, "m", day_facts))
            except (StopIteration, RuntimeError):
                pass
            assert ("## Observed by code" in seen["prompt"]) == (day_facts is not None)
    finally:
        agent._generate = saved
    assert "config_changes_observed:\nno config file was committed that day" in seen["prompt"]
    assert "model_usage_observed: no connector records the model" in seen["prompt"]
    assert "config_changes_observed" not in DayObservation.model_fields
    assert "model_usage_observed" not in DayObservation.model_fields
    print("✓ reflect: config changes come from DayFacts; model usage is stated as not recorded")


def test_tools_have_one_name_each_everywhere():
    names = {"list_sessions", "search_turns", "read_session_turns", "read_day_context"}
    assert set(search_observer.TOOL_SPECS) == names
    text = search_observer.SYSTEM_PROMPT + json.dumps(search_observer.TOOL_SPECS)
    for old in ("read_turns", "read_context", "`search(", "search(query"):
        assert old not in text, old
    print("✓ tools: the four readable names, no old name left in the prompt or the tool descriptions")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
