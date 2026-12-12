"""
The Synthesizer's history tools and the Synthesizer step (no model call: the
model is faked). Run from the repo root:
  python3 -m tests.test_history_tools
"""
import asyncio
import json
import tempfile
from pathlib import Path

import claude_agent_sdk
from claude_agent_sdk import ResultMessage

from tests.test_claude_cli import _env, _no_config
from wisen.reflection_tools import HIT_CAP, READABLE_FIELDS
from wisen.store import SqliteStore
from wisen.synthesis import agent, facts, history_tools
from wisen.synthesis.history_tools import HistoryTools
from wisen.synthesis.schema import (
    CloudReflection,
    DayObservation,
    Reflection,
    ReflectionDraft,
)

DATE = "2026-12-10"
MOOD = {"label": "iterating", "summary": "small loops", "evidence": "a quote"}
QUESTION = {"question": "why?", "evidence": "a quote"}
REMOVED = ("mind_map_edges", "agent_question", "config_diffs", "model_usage", "seven_day_pattern")


def _doc(day: str, score=0.5, label="friction", topics=("hooks",), friction="agents guess the test command", **extra):
    doc = {
        "date": day, "mind_map_nodes": [{"topic": t, "weight": 0.5, "is_new": False} for t in topics],
        "your_mood": MOOD, "your_question": QUESTION, "agent_mood": MOOD, "insight": "keep it short",
        "tldr": ["✅ one", "⚠️ two", "🎯 three"], "alignment_score": score, "alignment_label": label,
        "friction_points": [{"type": "unclear-prompt", "description": friction, "evidence": "how do I run the tests?"}],
        "recommendations": [{"target": "claude-md", "action": "Name the test command.", "reason": "asked twice"}],
        "friction_deltas": [], "acted_on_recommendations": [], "ignored_recommendations": [],
        "synthesis_context": "a day",
    }
    doc.update(extra)
    return doc


def _store(*docs):
    store = SqliteStore(Path(tempfile.mkdtemp()) / "wisen.db", "local")
    for d in docs:
        asyncio.run(store.upsert_reflection(d))
    return store


def _old_doc(day):
    """A day written before today's schema: no tldr, and the five removed fields still in it."""
    doc = _doc(day, score=0.3, label="misaligned")
    del doc["tldr"], doc["ignored_recommendations"]
    doc["mind_map_edges"] = [["a", "b"]]
    doc["agent_question"] = QUESTION
    doc["config_diffs"], doc["model_usage"], doc["seven_day_pattern"] = [], [], []
    return doc


def _tools(*docs, date=DATE):
    return HistoryTools(_store(*docs), date)


def run(tools, name, **args):
    return asyncio.run(tools.call(name, args))


def test_list_past_reflections_one_line_per_day_newest_first():
    t = _tools(_doc("2026-12-07"), _doc("2026-12-08", score=0.9, label="aligned", topics=("a", "b")), _doc("2026-12-09"))
    out = run(t, "list_past_reflections", before_date=DATE, limit=2).splitlines()
    assert len(out) == 2 and out[0].startswith("2026-12-09 ") and out[1].startswith("2026-12-08 0.9 aligned")
    assert "moods: you iterating, agent iterating | tldr: ✅ one / ⚠️ two / 🎯 three" in out[1] and out[1].endswith("topics: a, b")
    assert run(t, "list_past_reflections", before_date="2026-12-08", limit=5).startswith("2026-12-07 ")
    print("✓ list_past_reflections: one line per day, newest first, before_date and limit respected")


def test_only_days_before_the_day_are_visible():
    t = _tools(_doc("2026-12-09"), _doc(DATE), _doc("2026-12-11"))
    assert run(t, "list_past_reflections", before_date="2027-01-01", limit=10).count("\n") == 0
    assert run(t, "read_past_reflection", date=DATE, fields=["insight"]).startswith("error: date must be before")
    assert run(t, "read_past_reflection", date="2026-12-11", fields=["insight"]).startswith("error:")
    assert "2026-12-11" not in run(t, "search_past_reflections", text="keep it short")
    assert DATE not in run(t, "search_past_reflections", text="keep it short")
    print("✓ tools: the day itself and later days are never returned, even when asked for")


def test_old_day_without_tldr_lists_and_reads_empty():
    t = _tools(_old_doc("2026-12-09"))
    line = run(t, "list_past_reflections", before_date=DATE, limit=3)
    assert line.startswith("2026-12-09 0.3 misaligned | moods: you iterating, agent iterating | tldr:  | topics: hooks"), line
    out = json.loads(run(t, "read_past_reflection", date="2026-12-09", fields=["tldr", "ignored_recommendations", "insight"]))
    assert out == {"date": "2026-12-09", "tldr": [], "ignored_recommendations": [], "insight": "keep it short"}
    print("✓ an old day without tldr loads: empty tldr, no failure")


def test_removed_fields_cannot_be_read_or_searched():
    t = _tools(_old_doc("2026-12-09"))
    assert not set(REMOVED) & set(READABLE_FIELDS) and "date" not in READABLE_FIELDS
    assert run(t, "read_past_reflection", date="2026-12-09", fields=["mind_map_edges"]).startswith("error: unknown fields")
    t2 = _tools(_doc("2026-12-09", mind_map_edges=[["CANARY_EDGE", "x"]], config_diffs=[{"file": "CANARY_EDGE"}]))
    assert run(t2, "search_past_reflections", text="CANARY_EDGE") == "no match"
    print("✓ the five removed fields are not offered by any tool, though an old document holds them")


def test_read_past_reflection_named_fields_and_errors():
    t = _tools(_doc("2026-12-09"))
    out = json.loads(run(t, "read_past_reflection", date="2026-12-09", fields=["friction_points", "recommendations"]))
    assert set(out) == {"date", "friction_points", "recommendations"}
    assert out["friction_points"][0]["description"] == "agents guess the test command"
    assert t.days_read == {"2026-12-09"}
    for args, text in [({"date": "2026-12-01", "fields": ["insight"]}, "no reflection for 2026-12-01"),
                       ({"date": "soon", "fields": ["insight"]}, "must be a date"),
                       ({"date": "2026-12-09", "fields": []}, "fields must be a list"),
                       ({"date": "2026-12-09", "fields": ["nope"]}, "unknown fields")]:
        assert text in run(t, "read_past_reflection", **args), args
    assert [c["tool"] for c in t.trace.calls].count("read_past_reflection") == 5
    print("✓ read_past_reflection: the named fields only; bad calls answered as text")


def test_search_past_reflections_hits_snippets_and_cap():
    t = _tools(_doc("2026-12-07", friction="the Flaky login test again"), _doc("2026-12-08"), _doc("2026-12-09", friction="flaky login"))
    out = run(t, "search_past_reflections", text="FLAKY login").splitlines()
    assert [h.split()[0] for h in out] == ["2026-12-09", "2026-12-07"]
    assert out[0].startswith("2026-12-09 friction_points[0].description: flaky login")
    assert run(t, "search_past_reflections", text="no such thing") == "no match"
    assert run(t, "search_past_reflections", text="").startswith("error:")
    many = _tools(*[_doc(f"2026-11-{d:02d}") for d in range(1, 29)], date="2026-12-01")
    hits = run(many, "search_past_reflections", text="keep it short").splitlines()
    assert len(hits) == HIT_CAP + 1 and hits[-1] == f"{28 - HIT_CAP} more, narrow the text"
    print("✓ search_past_reflections: case-insensitive, field path and snippet, newest first, capped")


def test_limit_is_checked():
    t = _tools(_doc("2026-12-09"))
    assert run(t, "list_past_reflections", before_date=DATE, limit=0).startswith("error: limit")
    assert run(t, "list_past_reflections", before_date="x", limit=3).startswith("error: before_date")
    print("✓ list_past_reflections: bad limit or date answered as text")


def test_reflection_schema_drops_five_fields_but_loads_old_documents():
    for f in REMOVED:
        assert f not in Reflection.model_fields and f not in CloudReflection.model_fields and f not in ReflectionDraft.model_fields
    assert "acted_on_recommendations" in Reflection.model_fields and "ignored_recommendations" in CloudReflection.model_fields
    assert "acted_on_recommendations" not in ReflectionDraft.model_fields and "ignored_recommendations" not in ReflectionDraft.model_fields
    old = Reflection.model_validate(_old_doc("2026-12-09"))
    assert old.tldr == [] and old.ignored_recommendations == []
    assert CloudReflection.model_validate(_old_doc("2026-12-09")).date == "2026-12-09"
    print("✓ schema: five fields gone, the model's output type drops the copied two, old documents still load")


# ── the Synthesizer step, with the model faked ──

OBS = DayObservation.model_validate({
    "mood_signals_user": "terse", "mood_signals_agent": "careful", "topics_raw": ["hooks"], "key_moments": [],
    "commit_drift": "none", "config_changes_observed": [], "friction_observed": [], "model_usage_observed": [],
    "yesterday_recs_followed": ["Name the test command."], "yesterday_recs_ignored": ["Pin the Python version."],
    "day_summary": "calm"})
DRAFT = ReflectionDraft.model_validate(_doc(DATE))


def test_context_holds_only_today_and_reflect_fills_the_copied_fields():
    facts_ = facts.DayFacts(date=DATE, sessions=[], repos=[], tools={}, skills={}, models_by_agent={}, config_changes=[],
                            configs_without_history=0)
    context = agent._build_synthesizer_context(OBS, facts_)
    assert "## DayObservation" in context and "## DayFacts" in context and "calm" in context
    assert "Yesterday" not in context and "Past 7 Days" not in context and "score=" not in context
    assert "## DayFacts" not in agent._build_synthesizer_context(OBS, None)
    seen = {}

    async def fake(tools, ctx, model):
        seen["context"] = ctx
        await tools.call("list_past_reflections", {"before_date": DATE, "limit": 3})
        await tools.call("read_past_reflection", {"date": "2026-12-09", "fields": ["friction_points"]})
        return DRAFT.model_copy(update={"date": "wrong"}), {"runner": "fake", "usage": {}}

    saved = agent._run_synthesizer, history_tools.TRACE_DIR
    tmp = Path(tempfile.mkdtemp())
    agent._run_synthesizer, history_tools.TRACE_DIR = fake, tmp
    try:
        reflection = asyncio.run(agent.reflect(OBS, facts_, DATE, "m", _store(_doc("2026-12-09"))))
    finally:
        agent._run_synthesizer, history_tools.TRACE_DIR = saved
    assert seen["context"] == context
    assert reflection.date == DATE
    assert reflection.acted_on_recommendations == ["Name the test command."]
    assert reflection.ignored_recommendations == ["Pin the Python version."]
    (path,) = tmp.glob(f"{DATE}-*.json")
    trace = json.loads(path.read_text())
    assert [c["tool"] for c in trace["calls"]] == ["list_past_reflections", "read_past_reflection"]
    assert trace["calls"][1]["args"] == {"date": "2026-12-09", "fields": ["friction_points"]}
    assert trace["days_read"] == ["2026-12-09"] and trace["tool_calls"] == 2 and trace["runner"] == "fake"
    assert "agents guess the test command" not in path.read_text()      # the trace holds no Reflection text
    print("✓ reflect: today's job only in the context, copied fields from the observation, trace saved")


class _FakeQuery:
    def __init__(self, script, structured=None, subtype="success", text=None):
        self.script, self.structured, self.subtype, self.text = script, structured, subtype, text

    def __call__(self, *, prompt, options):
        self.prompt, self.options = prompt, options

        async def play():
            for name, args in self.script:
                await self.tools.call(name, args)
            yield ResultMessage(subtype=self.subtype, duration_ms=5, duration_api_ms=4,
                                is_error=self.subtype != "success", num_turns=len(self.script) + 1,
                                session_id="s", result=self.text, usage={"input_tokens": 10, "output_tokens": 3},
                                structured_output=self.structured)
        return play()


def _run_sdk(fake, tools):
    fake.tools = tools
    saved = claude_agent_sdk.query
    claude_agent_sdk.query = fake
    try:
        with _no_config(), _env(WISEN_SYNTH_MODEL=None):
            return asyncio.run(history_tools.run_sdk(tools, "SYSTEM", "CONTEXT"))
    finally:
        claude_agent_sdk.query = saved


def test_sdk_run_options_tools_and_safety_stop():
    t = _tools(_doc("2026-12-09"))
    fake = _FakeQuery([("list_past_reflections", {"before_date": DATE, "limit": 5})], structured=DRAFT.model_dump())
    draft, run = _run_sdk(fake, t)
    o = fake.options
    assert o.tools == [] and o.strict_mcp_config and o.setting_sources == [] and o.max_turns == history_tools.MAX_TURNS
    assert o.env == {"ANTHROPIC_API_KEY": ""} and o.model == "sonnet" and o.system_prompt == "SYSTEM"
    assert o.allowed_tools == [f"mcp__wisen_synthesizer__{n}" for n in history_tools.TOOL_SPECS]
    assert list(history_tools.TOOL_SPECS) == ["list_past_reflections", "search_past_reflections", "read_past_reflection"]
    assert fake.prompt == f"Synthesize the Reflection for {DATE}.\n\nCONTEXT"
    assert draft.alignment_score == 0.5 and run["max_turns_hit"] is False and t.trace.calls[0]["tool"] == "list_past_reflections"
    fake2 = _FakeQuery([], text="Here:\n" + DRAFT.model_dump_json())
    assert _run_sdk(fake2, t)[0].date == DATE
    try:
        _run_sdk(_FakeQuery([], subtype="error_max_turns"), t)
    except RuntimeError as e:
        assert f"{history_tools.MAX_TURNS}-turn safety limit" in str(e)
    else:
        raise AssertionError
    print("✓ sdk run: three tools only, subscription env, one max_turns stop, date and context up front")


def test_api_runner_has_the_three_tools_and_calls_them():
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    t = _tools(_doc("2026-12-09"))
    seen_tools = []

    async def model(messages, info: AgentInfo):
        if not seen_tools:
            seen_tools.extend(sorted(x.name for x in info.function_tools))
            return ModelResponse(parts=[ToolCallPart("read_past_reflection", {"date": "2026-12-09", "fields": ["insight"]})])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, DRAFT.model_dump())])

    draft, run = asyncio.run(history_tools.run_api(t, "SYSTEM", "CONTEXT", FunctionModel(model)))
    assert seen_tools == ["list_past_reflections", "read_past_reflection", "search_past_reflections"]
    assert t.days_read == {"2026-12-09"} and draft.alignment_label == "friction" and run["runner"] == "pydantic-ai"
    print("✓ api runner: pydantic-ai agent with the same three tools")


# ── the chat agent reads through the same code ──

def _chat_run(store, calls):
    """Run the chat agent's reflection tools under a faked model that makes `calls`
    (name, args) in order; return (tool replies by call, the events the UI got)."""
    from pydantic_ai import Agent
    from pydantic_ai.messages import (
        ModelResponse,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
    )
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from wisen.chat import agent as chat

    replies = []

    async def model(messages, info: AgentInfo):
        done = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]
        replies[:] = [p.content for p in done]
        if len(done) < len(calls):
            name, args = calls[len(done)]
            return ModelResponse(parts=[ToolCallPart(name, args)])
        return ModelResponse(parts=[TextPart("done")])

    chat_agent = Agent(model=FunctionModel(model), output_type=str, deps_type=chat.ChatDeps,
                       tools=chat._reflection_tools())
    deps = chat.ChatDeps(db=store, synthesis_context="")
    asyncio.run(chat_agent.run("q", deps=deps))
    events = []
    while not deps.events.empty():
        events.append(deps.events.get_nowait())
    return replies, events


def test_chat_has_the_same_three_tools_and_no_old_ones():
    from wisen.chat import agent as chat
    from wisen.reflection_tools import TOOL_NAMES

    assert [t.name for t in chat._reflection_tools()] == list(TOOL_NAMES) == list(history_tools.TOOL_SPECS)
    assert not hasattr(chat, "get_reflection") and not hasattr(chat, "list_reflections")
    for name in TOOL_NAMES:
        assert f"- {name} " in chat._SYSTEM_PROMPT, name
    assert "get_reflection" not in chat._SYSTEM_PROMPT and "list_reflections" not in chat._SYSTEM_PROMPT
    print("✓ chat: the three shared tools, named as the Synthesizer's, in the prompt; the old two are gone")


def test_chat_reads_the_latest_day_the_synthesizer_cannot():
    store = _store(_doc("2026-12-09"), _doc("2026-12-10", friction="the latest day"))
    replies, events = _chat_run(store, [
        ("list_past_reflections", {"limit": 7}),
        ("read_past_reflection", {"date": "2026-12-10", "fields": ["friction_points"]}),
        ("search_past_reflections", {"text": "latest day"}),
    ])
    assert replies[0].splitlines()[0].startswith("2026-12-10 ") and len(replies[0].splitlines()) == 2
    assert json.loads(replies[1])["friction_points"][0]["description"] == "the latest day"
    assert replies[2].startswith("2026-12-10 friction_points[0].description")
    assert [(e["type"], e["name"]) for e in events if e["type"] != "status"] == [
        (kind, n) for n in ("list_past_reflections", "read_past_reflection", "search_past_reflections")
        for kind in ("tool_call", "tool_result")]
    assert [e["summary"] for e in events if e["type"] == "tool_result"] == ["2 days", "loaded", "1 match"]
    synth = HistoryTools(store, "2026-12-10")        # the same store, with the Synthesizer's limit
    assert run(synth, "read_past_reflection", date="2026-12-10", fields=["insight"]).startswith("error: date must be before")
    print("✓ chat: no date limit, same output; the Synthesizer's limit is a parameter of the same code")


def test_chat_and_synthesizer_outputs_are_identical_below_the_limit():
    store = _store(_doc("2026-12-08"), _doc("2026-12-09", score=0.9, label="aligned"))
    replies, _ = _chat_run(store, [("list_past_reflections", {"before_date": DATE, "limit": 5}),
                                   ("read_past_reflection", {"date": "2026-12-09", "fields": ["your_mood", "tldr"]}),
                                   ("search_past_reflections", {"text": "name the test"})])
    synth = HistoryTools(store, DATE)
    assert replies == [run(synth, "list_past_reflections", before_date=DATE, limit=5),
                       run(synth, "read_past_reflection", date="2026-12-09", fields=["your_mood", "tldr"]),
                       run(synth, "search_past_reflections", text="name the test")]
    print("✓ chat and Synthesizer: byte-identical replies for the same call")


def test_chat_tool_errors_and_natural_dates():
    from datetime import UTC, datetime, timedelta

    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    store = _store(_doc(yesterday))
    replies, events = _chat_run(store, [("read_past_reflection", {"date": "yesterday", "fields": ["insight"]}),
                                        ("read_past_reflection", {"date": "2020-01-01", "fields": ["insight"]})])
    assert json.loads(replies[0]) == {"date": yesterday, "insight": "keep it short"}
    assert replies[1].startswith("error: no reflection for 2020-01-01")
    assert [e["summary"] for e in events if e["type"] == "tool_result"] == ["loaded", "error"]
    print("✓ chat: 'yesterday' still resolves; a missing day comes back as an error line")


def test_tool_descriptions_state_the_limit_only_when_there_is_one():
    from wisen.reflection_tools import tool_specs

    limited, free = tool_specs(limited=True), tool_specs(limited=False)
    assert all("before the day you reflect on" in str(v) for v in limited.values())
    assert not any("reflect on" in str(v) for v in free.values())
    assert free["list_past_reflections"][1]["required"] == ["limit"]
    assert limited["list_past_reflections"][1]["required"] == ["before_date", "limit"]
    print("✓ specs: the Synthesizer's descriptions name its date limit, chat's say nothing of it")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("OK")
