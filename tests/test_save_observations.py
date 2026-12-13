"""
Every day's Observer output is saved locally (no model call). Run from the repo root:
  python3 -m tests.test_save_observations
"""
import asyncio
import contextlib
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

from tests.test_observer_chunks import DATE, _fixed, _obs, _session, _small_budget
from wisen.evals import calibration
from wisen.evals.calibration import Labels
from wisen.ingestion.pipeline import IngestResult
from wisen.store import SqliteStore
from wisen.synthesis import agent, job, search_observer
from wisen.synthesis.schema import MergedText, TurnCorrection


@contextlib.contextmanager
def _env(**kw):
    saved = {k: os.environ.get(k) for k in kw}
    os.environ.update({k: v for k, v in kw.items() if v is not None})
    for k, v in kw.items():
        if v is None:
            os.environ.pop(k, None)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class _Ctx:
    def __init__(self, store=None):
        self.steps = []
        self.engine = SimpleNamespace(store=store or SimpleNamespace(user_id="local"), clock=lambda: None)

    async def step(self, name, fn, *, replay_safe, output=None):
        self.steps.append(name)
        return await fn()


def _run_job(result, store, mode="full", synth_fails=False, trace_dir=None):
    async def ingest(date):
        return result

    async def history(date):
        return None

    async def fake_generate(system, user, output_type, model):
        if output_type is MergedText:
            return MergedText(mood_signals_user="U", mood_signals_agent="A", commit_drift="D", day_summary="merged")
        return _obs(day_summary="one part")

    async def fake_search_observe(res, date, yesterday, model, watched):
        return _obs(day_summary="searched",
                    turn_corrections=[TurnCorrection(turn_id="t1", kind="interruption")])

    async def reflect(*a):
        if synth_fails:
            raise RuntimeError("synthesizer down")
        return SimpleNamespace(reflection="reflection", drafts=[])

    async def save(reflection):
        return None

    # The proposal steps are tested in tests/test_harness_proposals.py.
    patches = [(job, "ingest_all", ingest), (job, "get_model", lambda: "m"), (job, "get_store", lambda: store),
               (job.loop, "record_metrics", lambda *a: 0), (job.loop, "record_proposals", lambda *a, **k: []),
               (agent, "load_yesterday", history), (agent, "_generate", fake_generate),
               (agent, "reflect", reflect), (agent, "save_reflection", save),
               (search_observer, "observe", fake_search_observe),
               (job.after_merge, "watched_rules", lambda store, day: [])]
    patches.append((search_observer, "TRACE_DIR", trace_dir or Path(tempfile.mkdtemp())))
    saved = [(o, n, getattr(o, n)) for o, n, _ in patches]
    for o, n, v in patches:
        setattr(o, n, v)
    ctx = _Ctx(store)
    try:
        with _env(WISEN_OBSERVER_MODE=mode, WISEN_SYNTH_MODEL="claude-cli:sonnet"):
            try:
                asyncio.run(job.run_synthesis_job(ctx, {"date": DATE}))
            except RuntimeError as e:
                assert synth_fails and "synthesizer down" in str(e)
    finally:
        for o, n, v in saved:
            setattr(o, n, v)
    return ctx.steps


def _store(tmp):
    return SqliteStore(Path(tmp) / "wisen.db", "local")


def test_single_run_saves_the_observation_before_the_synthesizer():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        steps = _run_job(IngestResult(sessions=[_session("a", 9)]), store)
        assert steps.index("save-observation") < steps.index("synthesize"), steps
        row = asyncio.run(store.get_observation(DATE))
        assert row["observation"]["day_summary"] == "one part"
        assert (row["mode"], row["model"], row["chunks"]) == ("full", "claude-cli:sonnet", 1)
        assert row["trace"] == {"date": DATE, "observer_mode": "full", "key_moments_dropped": 0, "key_moments_kept": 0,
                            "watched_situations_dropped": 0, "watched_situations_kept": 0}
        assert row["prompt_hash"] == agent.observer_identity("full", "m")[1]
        _run_job(IngestResult(sessions=[_session("a", 9)]), store)  # a re-run replaces the row
        assert len(asyncio.run(store.list_observations())) == 1


def test_chunked_run_saves_the_merged_observation_with_the_chunk_count():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        result = IngestResult(sessions=[_session(c, h) for c, h in (("a", 9), ("b", 10), ("c", 11))])
        old = agent.OBSERVER_BUDGET_CHARS
        try:
            _small_budget(_fixed(result) + agent._PART_HEADER_ALLOWANCE + len(agent._format_session(result.sessions[0])) + 50)
            steps = _run_job(result, store)
        finally:
            agent.OBSERVER_BUDGET_CHARS = old
        assert steps.index("observe-merge") < steps.index("save-observation"), steps
        row = asyncio.run(store.get_observation(DATE))
        assert row["chunks"] == 3 and row["observation"]["day_summary"] == "merged", row


def test_search_run_saves_the_observation_with_its_trace():
    with tempfile.TemporaryDirectory() as tmp:
        store, traces = _store(tmp), Path(tmp) / "traces"
        traces.mkdir()
        (traces / f"{DATE}-20260101T000000Z.json").write_text(json.dumps({"tool_calls": 1}))
        (traces / f"{DATE}-20260102T000000Z.json").write_text(json.dumps({"tool_calls": 7, "coverage": 0.5}))
        (traces / "2026-01-16-20260103T000000Z.json").write_text(json.dumps({"tool_calls": 99}))
        _run_job(IngestResult(sessions=[_session("a", 9)]), store, mode="search", trace_dir=traces)
        row = asyncio.run(store.get_observation(DATE))
        assert row["mode"] == "search" and row["chunks"] == 1
        assert row["trace"] == {"tool_calls": 7, "coverage": 0.5}, row["trace"]  # newest trace of that day
        assert row["observation"]["turn_corrections"] == [{"turn_id": "t1", "kind": "interruption"}]
        assert row["prompt_hash"] == agent.observer_identity("search", "m")[1] != agent.observer_identity("full", "m")[1]


def test_failed_synthesizer_still_leaves_the_row():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        steps = _run_job(IngestResult(sessions=[_session("a", 9)]), store, synth_fails=True)
        assert "save-observation" in steps and "save" not in steps
        assert asyncio.run(store.get_observation(DATE))["observation"]["day_summary"] == "one part"


def _calibrate(store, saved_row=None, mode="full", synth="claude-cli:sonnet"):
    """Run sample_turns; return (summary, number of Observer runs)."""
    runs = []

    async def ingest(day):
        return IngestResult(sessions=[_session("a", 9)])

    async def observe(*a):
        runs.append(a)
        return _obs(day_summary="fresh")

    from wisen import llm
    from wisen.ingestion import pipeline
    patches = [(pipeline, "ingest_all", ingest), (llm, "get_model", lambda: "m"), (agent, "observe", observe)]
    saved = [(o, n, getattr(o, n)) for o, n, _ in patches]
    for o, n, v in patches:
        setattr(o, n, v)
    try:
        with _env(WISEN_OBSERVER_MODE=mode, WISEN_SYNTH_MODEL=synth):
            if saved_row:
                asyncio.run(store.upsert_observation(DATE, _obs(day_summary="saved").model_dump(mode="json"),
                                                     **saved_row))
            out = asyncio.run(calibration.sample_turns(Labels(store), [DATE], "ds", n=5))
    finally:
        for o, n, v in saved:
            setattr(o, n, v)
    return out, len(runs)


def _row(mode="full", model="claude-cli:sonnet", prompt_hash=None):
    return {"mode": mode, "model": model, "chunks": 1,
            "prompt_hash": prompt_hash or agent.observer_identity(mode, "m")[1]}


def test_calibration_uses_a_matching_saved_row():
    with tempfile.TemporaryDirectory() as tmp:
        out, runs = _calibrate(_store(tmp), _row())
        assert runs == 0 and out["observer_from_saved"] == [DATE] and out["observer_rerun"] == []


def test_calibration_ignores_a_stale_row():
    for stale in (_row(prompt_hash="old-prompt"), _row(model="claude-cli:opus"), _row(mode="search")):
        with tempfile.TemporaryDirectory() as tmp:
            out, runs = _calibrate(_store(tmp), stale)
            assert runs == 1 and out["observer_rerun"] == [DATE] and out["observer_from_saved"] == [], stale
    with tempfile.TemporaryDirectory() as tmp:  # no row at all: as before
        out, runs = _calibrate(_store(tmp))
        assert runs == 1 and out["observer_rerun"] == [DATE]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("✓", name)
    print("OK")
