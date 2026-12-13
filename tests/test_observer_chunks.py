"""
Observer chunking and merge (no model call). Run from the repo root:
  python3 -m tests.test_observer_chunks
"""
import asyncio
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from wisen.ingestion.normalizer import NormalizedSession, Turn, compute_metadata
from wisen.ingestion.pipeline import IngestResult
from wisen.synthesis import agent, job, search_observer
from wisen.synthesis.schema import DayObservation, KeyMoment, MergedText, TurnCorrection

# the Observer saves a trace of each run: not in the developer's ~/.wisen
search_observer.TRACE_DIR = Path(tempfile.mkdtemp())

DATE = "2026-01-15"
T0 = datetime(2026, 1, 15, 9, 0, tzinfo=UTC)


def _turns(n_exchanges, size=100, at=T0):
    out = []
    for i in range(n_exchanges):
        out.append(Turn(role="user", content=f"q{i} " + "u" * size, timestamp=at + timedelta(minutes=2 * i),
                        user_text=f"q{i} " + "u" * size))
        out.append(Turn(role="assistant", content=f"a{i} " + "a" * size, timestamp=at + timedelta(minutes=2 * i + 1)))
    return out


def _session(sid, hour, n_exchanges=2, size=100):
    at = T0.replace(hour=hour)
    turns = _turns(n_exchanges, size, at)
    return NormalizedSession(
        session_id=sid, source="claude-code", project_path="/p", project_name="p",
        started_at=at, ended_at=turns[-1].timestamp, turns=turns, metadata=compute_metadata(turns),
        raw_source_path="x",
    )


def _small_budget(chars):
    """Run with the Observer budget cut to a size the tests can fill."""
    agent.OBSERVER_BUDGET_CHARS = chars


def _fixed(result):
    return len(agent.OBSERVER_PROMPT) + len(__import__("json").dumps(DayObservation.model_json_schema())) + len(
        agent._observer_prompt(DATE, agent._build_observer_context(result, DATE, None, [], chat_texts=[])))


def _ids(prompt):
    return [line.split()[1].rstrip("]") for line in prompt.splitlines() if line.startswith("[user-turn-id")]


def test_small_day_is_one_prompt_as_before():
    result = IngestResult(sessions=[_session("a", 9), _session("b", 10)])
    plan = agent.plan_observer(result, DATE, None, [])
    assert plan.prompts == [agent._observer_prompt(DATE, agent._build_observer_context(result, DATE, None, []))]
    assert plan.split == 0 and "Part" not in plan.prompts[0]


def test_packing_whole_sessions_in_time_order():
    sessions = [_session(c, h) for c, h in (("late", 15), ("early", 9), ("mid", 12), ("noon", 13))]
    result = IngestResult(sessions=sessions)
    one = len(agent._format_session(sessions[0]))
    old = agent.OBSERVER_BUDGET_CHARS
    try:
        _small_budget(_fixed(result) + agent._PART_HEADER_ALLOWANCE + 2 * (one + 7) + 50)  # two sessions per chunk
        plan = agent.plan_observer(result, DATE, None, [])
    finally:
        agent.OBSERVER_BUDGET_CHARS = old
    assert len(plan.prompts) == 2 and plan.split == 0
    first, second = plan.prompts
    assert "## Part 1 of 2" in first and "## Part 2 of 2" in second
    assert "Other parts of the day are observed separately." in first
    # order: early+mid in part 1, noon+late in part 2; every session exactly once
    pos = {c: [i for i, p in enumerate(plan.prompts) if agent.turn_id(s, 0) in p]
           for c, s in zip(("late", "early", "mid", "noon"), sessions)}
    assert pos == {"early": [0], "mid": [0], "noon": [1], "late": [1]}, pos


def test_naive_and_aware_times_pack_together():
    naive = _session("naive", 9)
    naive.started_at = naive.started_at.replace(tzinfo=None)
    naive.ended_at = naive.ended_at.replace(tzinfo=None)
    result = IngestResult(sessions=[naive, _session("aware", 10)])
    old = agent.OBSERVER_BUDGET_CHARS
    try:
        _small_budget(_fixed(result) + agent._PART_HEADER_ALLOWANCE + len(agent._format_session(naive)) + 50)
        assert len(agent.plan_observer(result, DATE, None, []).prompts) == 2
    finally:
        agent.OBSERVER_BUDGET_CHARS = old


def test_split_session_cuts_before_typed_turns_with_overlap_and_stable_ids():
    s = _session("big", 9, n_exchanges=40, size=200)
    room = 3000
    units = agent._split_session(s, room)
    assert len(units) > 3
    all_ids = [agent.turn_id(s, i) for i in range(len(s.turns)) if i % 2 == 0]
    seen_new, end, start = [], 0, 0  # end: first turn not yet seen as new; start: where the last piece began
    for k, u in enumerate(units):
        if k == 0:
            new = _ids(u.text)
        else:
            before, _, after = u.text.partition("(New turns start here")
            assert "context already observed" in before and after
            assert after.split("\n")[1].startswith("[user-turn-id")  # cut right before a typed turn
            overlap = _ids(before)
            assert 1 <= len(overlap) <= 5  # 10 turns = 5 exchanges
            assert overlap == [agent.turn_id(s, i) for i in range(max(start, end - 10), end) if i % 2 == 0]
            new = _ids(after)
        seen_new += new
        start = end
        end += 2 * len(new)
    assert seen_new == all_ids  # every turn is new in exactly one piece; ids are those of the full session


def test_oversize_session_makes_chunks_and_counts_split():
    big = _session("big", 10, n_exchanges=60, size=300)
    small = _session("small", 9)
    result = IngestResult(sessions=[big, small])
    old = agent.OBSERVER_BUDGET_CHARS
    try:
        _small_budget(_fixed(result) + agent._PART_HEADER_ALLOWANCE + 9000)
        plan = agent.plan_observer(result, DATE, None, [])
    finally:
        agent.OBSERVER_BUDGET_CHARS = old
    assert plan.split == 1 and len(plan.prompts) > 2
    assert agent.turn_id(small, 0) in plan.prompts[0]


def test_no_cut_point_runs_over_instead_of_splitting_an_exchange():
    turns = [Turn(role="user", content="go", timestamp=T0, user_text="go")]
    turns += [Turn(role="assistant", content="x" * 900, timestamp=T0 + timedelta(minutes=i)) for i in range(1, 30)]
    turns += [Turn(role="user", content="next", timestamp=T0 + timedelta(hours=1), user_text="next")]
    s = NormalizedSession(session_id="s", source="claude-code", project_path="/p", project_name="p",
                          started_at=T0, ended_at=T0, turns=turns, metadata=compute_metadata(turns), raw_source_path="x")
    units = agent._split_session(s, 5000)
    assert len(units) == 2 and "You: go" in units[0].text and "Agent" in units[0].text
    assert "You: next" in units[1].text.split("(New turns start here")[1]


def _obs(**kw):
    base = {"mood_signals_user": "u", "mood_signals_agent": "a", "topics_raw": [], "key_moments": [],
            "commit_drift": "d", "friction_observed": [],
            "yesterday_recs_followed": [], "yesterday_recs_ignored": [],
            "day_summary": "s"}
    return DayObservation(**{**base, **kw})


def test_merge_rules():
    km = KeyMoment(session_source="pi", turn_id="t1", quote="q", significance="s")
    p1 = _obs(topics_raw=["x", "y"], key_moments=[km], friction_observed=["f"],
              yesterday_recs_followed=["r1"],
              yesterday_recs_ignored=["r2", "r3", "r4"],
              turn_corrections=[TurnCorrection(turn_id="t1", kind="interruption")])
    p2 = _obs(topics_raw=["y", "z"], key_moments=[km, KeyMoment(session_source="pi", turn_id="t1", quote="q2", significance="s")],
              friction_observed=["f", "g"], yesterday_recs_followed=["r3"],
              yesterday_recs_ignored=["r2", "r4"],
              turn_corrections=[TurnCorrection(turn_id="t1", kind="tool-rejection"),
                                TurnCorrection(turn_id="t2", kind="interruption")])
    merged = agent.merge_lists([p1, p2], MergedText(
        mood_signals_user="U", mood_signals_agent="A", commit_drift="D", day_summary="S"))
    assert merged.topics_raw == ["x", "y", "z"]
    assert [k.quote for k in merged.key_moments] == ["q", "q2"]
    assert merged.friction_observed == ["f", "g"]
    assert merged.yesterday_recs_followed == ["r1", "r3"]
    assert merged.yesterday_recs_ignored == ["r2", "r4"]  # r3 followed in part 2; r2, r4 ignored in both
    assert [(c.turn_id, c.kind) for c in merged.turn_corrections] == [("t1", "interruption"), ("t2", "interruption")]
    assert (merged.mood_signals_user, merged.mood_signals_agent, merged.commit_drift, merged.day_summary) == \
        ("U", "A", "D", "S")


def test_merge_call_sees_only_four_fields():
    seen = []

    async def fake_generate(system, user, output_type, model):
        seen.append((user, output_type))
        return MergedText(mood_signals_user="U", mood_signals_agent="A", commit_drift="D", day_summary="S")

    real, agent._generate = agent._generate, fake_generate
    try:
        out = asyncio.run(agent.merge_observations(
            [_obs(topics_raw=["secret-topic"], day_summary="one"), _obs(day_summary="two")], DATE, "m"))
    finally:
        agent._generate = real
    (user, output_type), = seen
    assert output_type is MergedText and "one" in user and "two" in user and "secret-topic" not in user
    assert "## Part 2 of 2" in user and out.day_summary == "S" and out.topics_raw == ["secret-topic"]


class _Ctx:
    """Stands in for JobContext: records step names, runs each once."""
    def __init__(self):
        self.steps = []
        self.engine = SimpleNamespace(store=None)   # the watch list is faked in these tests

    async def step(self, name, fn, *, replay_safe, output=None):
        self.steps.append(name)
        return await fn()


def _run_job(result, mode="full"):
    calls = []

    async def ingest(date):
        calls.append("ingest")
        return result

    async def history(date):
        return None

    async def fake_generate(system, user, output_type, model):
        calls.append(output_type.__name__)
        if output_type is MergedText:
            return MergedText(mood_signals_user="U", mood_signals_agent="A", commit_drift="D", day_summary="S")
        return _obs(topics_raw=[f"t{len(calls)}"])

    async def no_save(*a):
        pass

    async def fake_search_observe(res, date, yesterday, model, watched):
        calls.append("search")
        return _obs(topics_raw=["searched"])

    from wisen.synthesis import search_observer
    saved = (job.ingest_all, agent.load_yesterday, agent._generate, job.get_model, agent._build_synthesizer_context)
    saved_search, saved_mode = search_observer.observe, os.environ.get("WISEN_OBSERVER_MODE")
    search_observer.observe = fake_search_observe
    saved_save, job._save_observation = job._save_observation, no_save  # never touch the real store
    saved_watched, job.after_merge.watched_rules = job.after_merge.watched_rules, lambda store, day: []
    os.environ["WISEN_OBSERVER_MODE"] = mode
    job.ingest_all, agent.load_yesterday, agent._generate, job.get_model = ingest, history, fake_generate, lambda: "m"

    class Stop(Exception):
        pass

    async def stop(*a, **k):
        raise Stop

    real_reflect, agent.reflect = agent.reflect, stop
    ctx = _Ctx()
    try:
        try:
            asyncio.run(job.run_synthesis_job(ctx, {"date": DATE}))
        except Stop:
            pass
    finally:
        job.ingest_all, agent.load_yesterday, agent._generate, job.get_model, _ = saved
        agent.reflect = real_reflect
        search_observer.observe = saved_search
        job._save_observation = saved_save
        job.after_merge.watched_rules = saved_watched
        if saved_mode is None:
            os.environ.pop("WISEN_OBSERVER_MODE")
        else:
            os.environ["WISEN_OBSERVER_MODE"] = saved_mode
    return [n for n in ctx.steps if n.startswith("observe")], calls


def test_small_day_is_one_observe_step():
    steps, calls = _run_job(IngestResult(sessions=[_session("a", 9)]))
    assert steps == ["observe"] and calls == ["ingest", "DayObservation"]


def test_big_day_is_one_step_per_chunk_then_merge_with_one_ingest():
    result = IngestResult(sessions=[_session(c, h) for c, h in (("a", 9), ("b", 10), ("c", 11))])
    old = agent.OBSERVER_BUDGET_CHARS
    try:
        _small_budget(_fixed(result) + agent._PART_HEADER_ALLOWANCE + len(agent._format_session(result.sessions[0])) + 50)
        steps, calls = _run_job(result)
    finally:
        agent.OBSERVER_BUDGET_CHARS = old
    assert steps == ["observe-1", "observe-2", "observe-3", "observe-merge"], steps
    assert calls == ["ingest", "DayObservation", "DayObservation", "DayObservation", "MergedText"], calls


def test_search_mode_on_a_big_day_is_one_search_observe_step_never_chunks():
    result = IngestResult(sessions=[_session(c, h) for c, h in (("a", 9), ("b", 10), ("c", 11))])
    old = agent.OBSERVER_BUDGET_CHARS
    try:
        _small_budget(_fixed(result) + agent._PART_HEADER_ALLOWANCE + len(agent._format_session(result.sessions[0])) + 50)
        assert len(agent.plan_observer(result, DATE, None, []).prompts) > 1  # full mode would chunk this day
        steps, calls = _run_job(result, mode="search")
        full_steps, _ = _run_job(result, mode="full")
    finally:
        agent.OBSERVER_BUDGET_CHARS = old
    assert steps == ["observe"] and calls == ["ingest", "search"], (steps, calls)
    assert full_steps == ["observe-1", "observe-2", "observe-3", "observe-merge"], full_steps


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("OK")
