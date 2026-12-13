"""
Observer search mode (no model call: the model is faked). Run from the repo root:
  python3 -m tests.test_search_observer
"""
import asyncio
import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import claude_agent_sdk
from claude_agent_sdk import ResultMessage

from tests.test_claude_cli import _env, _no_config, _valid_observation
from wisen import config
from wisen.ingestion.normalizer import NormalizedSession, Turn, compute_metadata
from wisen.ingestion.pipeline import IngestResult
from wisen.jobs import PermanentFailure
from wisen.synthesis import agent, search_observer
from wisen.synthesis.schema import DayObservation
from wisen.synthesis.search_observer import HIT_CAP, SearchTools

DATE = "2026-12-10"
T0 = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def _at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def _user(text="", tool="", minute=0, **kw):
    content = "\n".join(p for p in (f"[tool_result] {tool}" if tool else "", text) if p)
    return Turn(role="user", content=content, timestamp=_at(minute), user_text=text, **kw)


def _agent(text, minute=0, tools=()):
    return Turn(role="assistant", content=text, timestamp=_at(minute), tool_names=list(tools),
                has_tool_call=bool(tools))


def _session(sid, turns, source="claude-code", project="wisen"):
    return NormalizedSession(
        session_id=sid, source=source, project_path=f"/p/{project}", project_name=project,
        started_at=turns[0].timestamp, ended_at=turns[-1].timestamp, turns=turns,
        metadata=compute_metadata(turns), raw_source_path="x")


def _day():
    a = _session("a", [
        _user("please add a search tool", minute=0),
        _agent("I will add it", minute=1, tools=["Edit", "Bash"]),
        _user("no, wrong file", minute=2),                       # explicit correction
        _agent("sorry " + "x" * 2000, minute=3),
        _user("", tool="ran fine " + "o" * 500, minute=4),
        _user("[Request interrupted by user]", minute=5),
        _user("try again with the grep approach", minute=20),
    ])
    b = _session("b", [
        _user("deploy the dashboard", minute=60),
        _agent("deploying", minute=61, tools=["Bash"]),
    ], source="codex", project="dashboard")
    git = _session("g", [_user("fix: search tool", minute=90)], source="git", project="wisen")
    return IngestResult(sessions=[b, a, git], configs=[
        type("C", (), {"source": "claude-code", "path": "~/.claude/CLAUDE.md", "content": "be brief"})()])


def _tools(yesterday=None) -> SearchTools:
    return SearchTools(_day(), DATE, yesterday, [])


# ── list_sessions ──

def test_list_sessions_one_line_each_in_time_order():
    out = _tools().list_sessions()
    lines = out.splitlines()
    assert len(lines) == 2                              # git is not a session
    assert lines[0].startswith("s1 claude-code wisen 09:00–09:20 typed=")
    assert lines[1].startswith("s2 codex dashboard 10:00–10:01")
    assert "typed=4 tools=2 rej=0 int=1 corr=1 fast=0" in lines[0]
    assert '| "please add a search tool"' in lines[0]
    print("✓ list_sessions: one metadata line per session, counts from the miner detectors")


def test_list_sessions_filters_and_first_message_cap():
    t = _tools()
    assert t.list_sessions(agent="codex").startswith("s2 ") and "s1" not in t.list_sessions(agent="codex")
    assert t.list_sessions(project="WISE").startswith("s1 ") and "s2" not in t.list_sessions(project="WISE")
    assert t.list_sessions(start="09:30").startswith("s2 ")          # s1 ended 09:20
    assert t.list_sessions(end="09:30").startswith("s1 ") and "s2" not in t.list_sessions(end="09:30")
    assert t.list_sessions(agent="cursor") == "no session matches"
    long = SearchTools(IngestResult(sessions=[_session("l", [_user("w " * 400)])]), DATE, None, [])
    first = long.list_sessions().split('| "', 1)[1].rstrip('"')
    assert len(first) <= 300
    print("✓ list_sessions: agent/project/time filters, first message capped at 300 chars")


def test_list_sessions_does_not_search_or_read():
    t = _tools()
    t.list_sessions()
    assert t.seen == set() and t.opened == set()
    print("✓ list_sessions: marks nothing as seen")


# ── search_turns ──

def test_search_scopes():
    t = _tools()
    assert "no match" == t.search_turns("sorry", scope="typed")
    assert t.search_turns("sorry", scope="agent").count("\n") == 0 and "Agent:" in t.search_turns("sorry", scope="agent")
    assert "no match" == t.search_turns("ran fine", scope="agent")
    assert "ran fine" in t.search_turns("ran fine", scope="tool")
    assert "no match" == t.search_turns("ran fine")                                   # default typed+agent
    assert "ran fine" in t.search_turns("ran fine", scope="all")
    assert "wrong file" in t.search_turns("wrong file")                               # default includes typed
    try:
        t.search_turns("x", scope="everything")
    except search_observer.ToolError as e:
        assert "scope must be" in str(e)
    else:
        raise AssertionError
    print("✓ search_turns: typed / agent / tool / all, default typed+agent, bad scope refused")


def test_search_is_regex_and_falls_back_to_literal():
    t = _tools()
    assert "grep approach" in t.search_turns(r"gr[eo]p\s+approach")
    assert t.search_turns("(unclosed") == "no match"
    print("✓ search_turns: regex, invalid regex searched literally")


def test_search_hit_shape_time_order_and_session_filter():
    t = _tools()
    out = t.search_turns("e", scope="all").splitlines()
    times = [line.split()[4] for line in out]
    assert times == sorted(times)
    first = t.search_turns("search tool", session="s1")
    s = t.ids["s1"]
    assert first.startswith(f"id {agent.turn_id(s, 0)} s1 #0 09:00 You: ")
    assert "s2" not in t.search_turns("deploy", session="s1") and t.search_turns("deploy", session="s2").startswith("id ")
    print("✓ search_turns: hit lines carry id, session, position, time, speaker; time order; session filter")


def test_search_snippet_around_match():
    long = _session("l", [_user("a" * 1000 + "NEEDLE" + "b" * 1000)])
    t = SearchTools(IngestResult(sessions=[long]), DATE, None, [])
    out = t.search_turns("NEEDLE")
    text = out.split("You: ", 1)[1]
    assert "NEEDLE" in text and 290 <= len(text.strip("…")) <= 310 and text.startswith("…") and text.endswith("…")
    print("✓ search_turns: about 300 characters around the match")


def test_search_caps_at_20_and_says_how_many_more():
    turns = [_user(f"needle {i}", minute=i) for i in range(27)]
    t = SearchTools(IngestResult(sessions=[_session("n", turns)]), DATE, None, [])
    out = t.search_turns("needle").splitlines()
    assert len(out) == HIT_CAP + 1 and out[-1] == "7 more, narrow the query"
    assert len(t.seen) == HIT_CAP                           # only the returned hits are seen
    exactly = SearchTools(IngestResult(sessions=[_session("n", turns[:20])]), DATE, None, []).search_turns("needle")
    assert "more" not in exactly
    print("✓ search_turns: 20 hits, then 'N more, narrow the query'")


# ── read_session_turns ──

def test_read_turns_capped_matches_full_mode_view():
    t = _tools()
    s = t.ids["s1"]
    capped = t.read_session_turns("s1", 0, len(s.turns) - 1)
    for i, turn in enumerate(s.turns):
        for _, text in agent._turn_parts(turn):
            assert text in capped, i
    assert "…[cut " in capped and "x" * 2000 not in capped        # the agent turn is capped like full mode
    assert f"[user-turn-id {agent.turn_id(s, 2)}]" in capped
    print("✓ read_session_turns: default view is _turn_parts, ids as full mode marks them")


def test_read_turns_full_is_uncut():
    t = _tools()
    full = t.read_session_turns("s1", 3, 3, full=True)
    assert "x" * 2000 in full and "cut" not in full
    tool_full = t.read_session_turns("s1", 4, 4, full=True)
    assert "o" * 500 in tool_full
    assert t.read_session_turns("s1", 4, 4) != tool_full                    # the capped view cuts tool output
    short = t.read_session_turns("s1", 0, 0)
    assert short.split("\n", 1)[1] == t.read_session_turns("s1", 0, 0, full=True).split("\n", 1)[1]
    print("✓ read_session_turns: full=true is uncut, short turns read the same either way")


def test_read_turns_single_turn_range_and_errors():
    t = _tools()
    one = t.read_session_turns("s1", 2, 2)
    assert one.count("You:") == 1 and "wrong file" in one and one.startswith("#2 09:02 [user-turn-id ")
    for args, needle in [(("s9", 0, 0), "unknown session"), (("s1", 3, 1), "after to"),
                         (("s1", 0, 99), "has 7 turns"), (("s1", -1, 2), "has 7 turns")]:
        try:
            t.read_session_turns(*args)
        except search_observer.ToolError as e:
            assert needle in str(e), e
        else:
            raise AssertionError(args)
    print("✓ read_session_turns: from = to is one turn; bad session or range explained")


def test_read_turns_tracks_ids_and_opened_sessions():
    t = _tools()
    t.read_session_turns("s1", 0, 2)
    s = t.ids["s1"]
    assert {agent.turn_id(s, i) for i in range(3)} <= t.seen and t.opened == {"s1"}
    print("✓ read_session_turns: records ids and the session opened")


# ── read_day_context ──

def test_read_context_kinds():
    t = _tools({"date": "2026-12-09", "alignment_score": 0.7, "alignment_label": "ok"})
    assert "be brief" in t.read_day_context("configs")
    assert "Yesterday's Reflection (2026-12-09)" in t.read_day_context("yesterday")
    assert "fix: search tool" in t.read_day_context("commits")
    assert "No baseline" in _tools().read_day_context("yesterday")
    assert "wrong file" not in t.read_day_context("commits")
    try:
        t.read_day_context("sessions")
    except search_observer.ToolError as e:
        assert "kind must be" in str(e)
    else:
        raise AssertionError
    assert t.seen == set()
    print("✓ read_day_context: configs, yesterday, commits; no session data")


def test_call_turns_errors_into_text_and_traces():
    t = _tools()
    assert t.call("read_session_turns", {"session": "s9", "from": 0, "to": 0}).startswith("error: unknown session")
    t.call("search_turns", {"query": "wrong"})
    assert [c["tool"] for c in t.trace.calls] == ["read_session_turns", "search_turns"]
    assert t.trace.calls[1]["args"] == {"query": "wrong"} and t.trace.calls[1]["reply_chars"] > 0
    print("✓ call: bad input is answered as text; every call is traced with its arguments")


# ── seen-id filter ──

def test_keep_seen_drops_unseen_turn_corrections():
    t = _tools()
    t.read_session_turns("s1", 2, 2)
    s = t.ids["s1"]
    seen_id, other_id = agent.turn_id(s, 2), agent.turn_id(s, 6)
    obs = DayObservation.model_validate({**_valid_observation(), "turn_corrections": [
        {"turn_id": seen_id, "kind": "explicit-correction"},
        {"turn_id": other_id, "kind": "interruption"},
        {"turn_id": "made-up", "kind": "tool-rejection"}]})
    assert t.keep_seen(obs) == 2
    assert [c.turn_id for c in obs.turn_corrections] == [seen_id]
    t.search_turns("grep approach")                                         # a search hit counts as seen too
    obs2 = DayObservation.model_validate({**_valid_observation(), "turn_corrections": [
        {"turn_id": other_id, "kind": "explicit-correction"}]})
    assert t.keep_seen(obs2) == 0
    print("✓ keep_seen: corrections naming an id no tool returned are dropped, and counted")


# ── runners, with the model faked ──

class _FakeQuery:
    """Stands in for claude_agent_sdk.query: runs scripted tool calls through the
    tool layer, then returns a result."""

    def __init__(self, script, structured=None, subtype="success", text=None):
        self.script, self.structured, self.subtype, self.text = script, structured, subtype, text
        self.options = None
        self.prompt = None

    def __call__(self, *, prompt, options):
        self.prompt, self.options = prompt, options

        async def play():
            for name, args in self.script:
                self.tools.call(name, args)
            yield ResultMessage(subtype=self.subtype, duration_ms=5, duration_api_ms=4,
                                is_error=self.subtype != "success", num_turns=len(self.script) + 1,
                                session_id="s", result=self.text, usage={"input_tokens": 10, "output_tokens": 3},
                                structured_output=self.structured)
        return play()


def _run_sdk(fake: _FakeQuery, tools: SearchTools):
    fake.tools = tools
    saved = claude_agent_sdk.query
    claude_agent_sdk.query = fake
    try:
        return asyncio.run(search_observer._run_sdk(tools))
    finally:
        claude_agent_sdk.query = saved


def test_sdk_run_options_and_minimal_context():
    t = _tools()
    s = t.ids["s1"]
    fake = _FakeQuery([("read_session_turns", {"session": "s1", "from": 2, "to": 2})],
                      structured={**_valid_observation(), "turn_corrections": [
                          {"turn_id": agent.turn_id(s, 2), "kind": "explicit-correction"}]})
    with _no_config(), _env(WISEN_SYNTH_MODEL=None):
        obs, run = _run_sdk(fake, t)
    o = fake.options
    assert o.tools == [] and o.strict_mcp_config and o.setting_sources == [] and o.max_turns == 300
    assert o.env == {"ANTHROPIC_API_KEY": ""} and o.model == "sonnet"
    assert o.allowed_tools == [f"mcp__wisen_observer__{n}" for n in search_observer.TOOL_SPECS]
    assert o.output_format["type"] == "json_schema"
    assert o.system_prompt.startswith(search_observer.OBSERVER_PROMPT) and "## Your tools" in o.system_prompt
    assert fake.prompt == f"Observe and analyze {DATE}.\n\nThe day has 2 sessions."   # nothing else up front
    assert "s1" not in fake.prompt and "claude-code" not in fake.prompt
    assert run["max_turns_hit"] is False and run["usage"]["input_tokens"] == 10
    assert obs.turn_corrections[0].turn_id == agent.turn_id(s, 2)
    print("✓ sdk run: our five tools only, subscription env, max_turns 300, prompt is the date and the session count")


def test_sdk_run_parses_final_json_reply_when_no_structured_output():
    fake = _FakeQuery([], text="Here it is:\n" + json.dumps(_valid_observation()))
    obs, _ = _run_sdk(fake, _tools())
    assert obs.topics_raw == ["synthesis", "cli adapter"]
    bad = _FakeQuery([], text='{"nope": 1}')
    try:
        _run_sdk(bad, _tools())
    except RuntimeError as e:
        assert "not a DayObservation" in str(e)
    else:
        raise AssertionError
    print("✓ sdk run: a final JSON reply is validated against DayObservation")


def test_sdk_run_safety_stop_is_logged_and_fails():
    import contextlib
    import io
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            _run_sdk(_FakeQuery([], subtype="error_max_turns"), _tools())
    except RuntimeError as e:
        assert "300-turn safety limit" in str(e)
    else:
        raise AssertionError
    assert "safety stop of 300 turns" in buf.getvalue()
    print("✓ sdk run: the 300-turn stop is logged and fails the step")


def test_observe_end_to_end_trace_and_filter():
    """observe() on the subscription path: fake loop reads one session, answers with
    one seen and one unseen correction; a trace file is written."""
    tools_holder = {}
    real_tools_cls = search_observer.SearchTools

    async def fake_run_sdk(tools):
        tools_holder["t"] = tools
        tools.call("list_sessions", {})
        tools.call("read_session_turns", {"session": "s1", "from": 0, "to": 2})
        s = tools.ids["s1"]
        return DayObservation.model_validate({**_valid_observation(), "turn_corrections": [
            {"turn_id": agent.turn_id(s, 2), "kind": "explicit-correction"},
            {"turn_id": "lost-after-compaction", "kind": "interruption"}]}), {"runner": "fake", "usage": {}}

    saved = search_observer._run_sdk, search_observer.TRACE_DIR, search_observer.subscription_refused
    tmp = Path(tempfile.mkdtemp())
    search_observer._run_sdk, search_observer.TRACE_DIR = fake_run_sdk, tmp
    search_observer.subscription_refused = lambda models: None
    try:
        with _no_config(), _env(WISEN_SYNTH_MODEL=None):
            obs = asyncio.run(search_observer.observe(_day(), DATE, None, "openai:x", []))
    finally:
        search_observer._run_sdk, search_observer.TRACE_DIR, search_observer.subscription_refused = saved
    assert [c.turn_id for c in obs.turn_corrections] == [agent.turn_id(tools_holder["t"].ids["s1"], 2)]
    (path,) = tmp.glob(f"{DATE}-*.json")
    trace = json.loads(path.read_text())
    assert trace["observer_mode"] == "search" and trace["turn_corrections_dropped"] == 1
    assert [c["tool"] for c in trace["calls"]] == ["list_sessions", "read_session_turns"]
    assert trace["calls"][1]["args"] == {"session": "s1", "from": 0, "to": 2}
    assert trace["sessions_in_day"] == 2 and trace["sessions_opened"] == ["s1"] and trace["coverage"] == 0.5
    assert trace["turns_read"] == 3 and "wall_s" in trace and "usage" in trace
    assert "please add a search tool" not in path.read_text()          # the trace holds no session text
    assert real_tools_cls is search_observer.SearchTools
    print("✓ observe: unseen corrections dropped, trace saved with calls, coverage, turns, wall time, no text")


def test_api_runner_has_the_same_five_tools():
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    t = _tools()
    seen_tools = []

    async def model(messages, info: AgentInfo):
        if not seen_tools:
            seen_tools.extend(sorted(x.name for x in info.function_tools))
            return ModelResponse(parts=[ToolCallPart("read_session_turns", {"session": "s1", "from": 2, "to": 2})])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, _valid_observation())])

    obs, run = asyncio.run(search_observer._run_api(t, FunctionModel(model)))
    assert seen_tools == ["list_merged_rules_to_watch", "list_sessions", "read_day_context", "read_session_turns",
                          "search_turns"]
    assert t.trace.calls[0]["args"] == {"session": "s1", "from": 2, "to": 2} and obs.topics_raw
    assert run["runner"] == "pydantic-ai"
    print("✓ api runner: pydantic-ai agent with the same five tools")


# ── the mode switch ──

def test_observer_mode_resolution():
    with _no_config(), _env(WISEN_OBSERVER_MODE=None):
        assert config.observer_mode() == "full"                       # the default
    with _no_config(), _env(WISEN_OBSERVER_MODE="search"):
        assert config.observer_mode() == "search"
    with _no_config(), _env(WISEN_OBSERVER_MODE="bogus"):
        try:
            config.observer_mode()
        except ValueError as e:
            assert "full, search" in str(e)
        else:
            raise AssertionError
    saved = config.CONFIG_PATH
    tmp = Path(tempfile.mkdtemp()) / "config.toml"
    tmp.write_text('[model]\nobserver_mode = "search"\n')
    config.CONFIG_PATH = tmp
    config._config.cache_clear()
    try:
        with _env(WISEN_OBSERVER_MODE=None):
            assert config.observer_mode() == "search"                 # from the file
        with _env(WISEN_OBSERVER_MODE="full"):
            assert config.observer_mode() == "full"                   # env wins
    finally:
        config.CONFIG_PATH = saved
        config._config.cache_clear()
    print("✓ mode: default full; [model].observer_mode; WISEN_OBSERVER_MODE overrides; junk refused")


def test_observe_switches_on_the_mode():
    calls = []
    OBS = DayObservation.model_validate(_valid_observation())

    async def fake_search(result, date, yesterday, model, watched):
        calls.append("search")
        return OBS

    async def fake_generate(system, user, output_type, model):
        calls.append("full")
        return OBS

    saved = search_observer.observe, agent._generate
    search_observer.observe, agent._generate = fake_search, fake_generate
    try:
        with _no_config():
            with _env(WISEN_OBSERVER_MODE=None):
                assert asyncio.run(agent.observe(_day(), DATE, None, "m", [])) is OBS
            with _env(WISEN_OBSERVER_MODE="search"):
                assert asyncio.run(agent.observe(_day(), DATE, None, "m", [])) is OBS
    finally:
        search_observer.observe, agent._generate = saved
    assert calls == ["full", "search"]
    print("✓ mode: agent.observe runs full mode by default and search mode when asked")


def test_job_result_records_the_mode():
    from wisen.synthesis import job

    class Ctx:
        engine = SimpleNamespace(store=SimpleNamespace(user_id="local"), clock=lambda: None)

        async def step(self, name, fn, **kw):
            return await fn()

    async def history(date):
        return None

    async def ingest(date):
        return IngestResult()

    async def observe(*a):
        return "obs"

    async def reflect(*a):
        return SimpleNamespace(reflection="ref", drafts=[])

    async def save(ref):
        return None

    async def no_save(*a):
        pass

    saved = (agent.load_yesterday, job.ingest_all, agent.observe, agent.reflect, agent.save_reflection,
             job.loop.record_metrics, job.loop.record_proposals, job.get_model, job._save_observation,
             job.after_merge.watched_rules)
    job._save_observation = no_save
    job.after_merge.watched_rules = lambda store, day: []
    agent.load_yesterday, job.ingest_all, agent.observe, agent.reflect = history, ingest, observe, reflect
    agent.save_reflection, job.get_model = save, lambda: "m"
    job.loop.record_metrics, job.loop.record_proposals = (lambda *a: 0), (lambda *a, **k: [])
    try:
        with _no_config():
            with _env(WISEN_OBSERVER_MODE=None):
                assert asyncio.run(job.run_synthesis_job(Ctx(), {"date": DATE})) == {
                    "date": DATE, "observer_mode": "full", "proposals": 0}
            with _env(WISEN_OBSERVER_MODE="search"):
                assert asyncio.run(job.run_synthesis_job(Ctx(), {"date": DATE}))["observer_mode"] == "search"
            with _env(WISEN_OBSERVER_MODE="bogus"):
                try:
                    asyncio.run(job.run_synthesis_job(Ctx(), {"date": DATE}))
                except PermanentFailure:
                    pass
                else:
                    raise AssertionError
    finally:
        (agent.load_yesterday, job.ingest_all, agent.observe, agent.reflect, agent.save_reflection,
         job.loop.record_metrics, job.loop.record_proposals, job.get_model, job._save_observation,
         job.after_merge.watched_rules) = saved
    print("✓ job: the result says which mode ran; a bad mode fails at once")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("OK")
