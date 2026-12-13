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
from wisen import reflection_tools
from wisen.gardener.targets import SnapshotFiles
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
QUOTE = "how do I run the tests?"
MOOD = {"label": "iterating", "summary": "small loops", "quote": QUOTE, "evidence_turn_id": "t1"}
QUESTION = {"question": "why?", "why_now": "asked twice", "first_seen": "2026-12-01", "status": "continuing",
            "quote": QUOTE, "evidence_turn_id": "t1"}
REMOVED = ("tldr", "synthesis_context", "insight", "your_question", "friction_points", "friction_deltas",
           "acted_on_recommendations", "ignored_recommendations", "mind_map_nodes", "your_mood",
           "mind_map_edges", "agent_question", "config_diffs", "model_usage", "seven_day_pattern")


def _doc(day: str, score=0.5, label="friction", topics=("hooks",), friction="agents guess the test command", **extra):
    doc = {
        "date": day, "topics": [{"topic": t, "weight": 0.5, "is_new": False} for t in topics],
        "user_mood": MOOD, "core_questions": [QUESTION], "agent_mood": MOOD,
        "aha": {"title": "Keep it short", "detail": "keep it short", "quote": QUOTE, "evidence_turn_id": "t1"},
        "alignment_score": score, "alignment_label": label,
        "frictions": [{"kind": "unclear-prompt", "title": "Test command guessed", "detail": friction,
                       "quote": QUOTE, "evidence_turn_id": "t1", "status": "new", "recurring_days": [],
                       "friction_id": f"{day}-f1", "chain_id": f"{day}-f1"}],
        "harness_proposals": [{"about": "Test command guessed", "needs_change": True, "reason": "asked twice",
                               "target": "owner", "change": "Name the test command.",
                               "evidence": [{"date": day, "quote": QUOTE}]}],
        "yesterday_changes": [],
    }
    doc.update(extra)
    return doc


def _store(*docs):
    store = SqliteStore(Path(tempfile.mkdtemp()) / "wisen.db", "local")
    for d in docs:
        asyncio.run(store.upsert_reflection(d))
    return store


def _tools(*docs, date=DATE):
    return HistoryTools(_store(*docs), date, SnapshotFiles({}), None, set())


def run(tools, name, **args):
    return asyncio.run(tools.call(name, args))


def test_list_past_reflections_one_line_per_day_newest_first():
    t = _tools(_doc("2026-12-07"), _doc("2026-12-08", score=0.9, label="aligned", topics=("a", "b")), _doc("2026-12-09"))
    out = run(t, "list_past_reflections", before_date=DATE, limit=2).splitlines()
    assert len(out) == 2 and out[0].startswith("2026-12-09 ") and out[1].startswith("2026-12-08 0.9 aligned")
    assert ("moods: you iterating, agent iterating | aha: Keep it short | "
            "frictions: Test command guessed (new, 2026-12-08-f1) | "
            f"core questions: {QUESTION['question']} | ") in out[1] and out[1].endswith("topics: a, b")
    assert run(t, "list_past_reflections", before_date="2026-12-08", limit=5).startswith("2026-12-07 ")
    print("✓ list_past_reflections: one line per day, newest first, before_date and limit respected")


def test_list_past_reflections_cuts_a_long_question_and_says_none_for_a_day_without_one():
    long = {**QUESTION, "question": "How can the team " + "keep one approach " * 20 + "?"}
    t = _tools(_doc("2026-12-08", core_questions=[long, QUESTION]), _doc("2026-12-09", core_questions=[]))
    newer, older = run(t, "list_past_reflections", before_date=DATE, limit=2).splitlines()
    assert "core questions: none | " in newer
    shown = older.split("core questions: ")[1].split(" | topics")[0].split(" / ")
    assert len(shown) == 2 and shown[0].endswith("…") and len(shown[0]) == 120 and shown[1] == QUESTION["question"]
    assert "core questions" in reflection_tools.tool_specs(True)["list_past_reflections"][0]
    print("✓ list_past_reflections: each day's core questions, cut when long, none when the day has none")


def test_only_days_before_the_day_are_visible():
    t = _tools(_doc("2026-12-09"), _doc(DATE), _doc("2026-12-11"))
    assert run(t, "list_past_reflections", before_date="2027-01-01", limit=10).count("\n") == 0
    assert run(t, "read_past_reflection", date=DATE, fields=["aha"]).startswith("error: date must be before")
    assert run(t, "read_past_reflection", date="2026-12-11", fields=["aha"]).startswith("error:")
    assert "2026-12-11" not in run(t, "search_past_reflections", text="keep it short")
    assert DATE not in run(t, "search_past_reflections", text="keep it short")
    print("✓ tools: the day itself and later days are never returned, even when asked for")


def test_a_day_that_lacks_a_field_reads_empty():
    doc = _doc("2026-12-09")
    del doc["aha"], doc["yesterday_changes"]
    t = _tools(doc)
    line = run(t, "list_past_reflections", before_date=DATE, limit=3)
    assert "aha: none |" in line, line
    out = json.loads(run(t, "read_past_reflection", date="2026-12-09", fields=["aha", "yesterday_changes"]))
    assert out == {"date": "2026-12-09", "aha": None, "yesterday_changes": None}
    print("✓ a day that lacks a field lists and reads empty, no failure")


def test_removed_fields_cannot_be_read_or_searched():
    t = _tools(_doc("2026-12-09"))
    assert not set(REMOVED) & set(READABLE_FIELDS) and "date" not in READABLE_FIELDS
    assert run(t, "read_past_reflection", date="2026-12-09", fields=["mind_map_edges"]).startswith("error: unknown fields")
    t2 = _tools(_doc("2026-12-09", mind_map_edges=[["CANARY_EDGE", "x"]], config_diffs=[{"file": "CANARY_EDGE"}]))
    assert run(t2, "search_past_reflections", text="CANARY_EDGE") == "no match"
    print("✓ the removed fields are not offered by any tool, though a document may still hold them")


def test_read_past_reflection_named_fields_and_errors():
    t = _tools(_doc("2026-12-09"))
    out = json.loads(run(t, "read_past_reflection", date="2026-12-09", fields=["frictions", "harness_proposals"]))
    assert set(out) == {"date", "frictions", "harness_proposals"}
    assert out["frictions"][0]["detail"] == "agents guess the test command"
    assert t.days_read == {"2026-12-09"}
    for args, text in [({"date": "2026-12-01", "fields": ["aha"]}, "no reflection for 2026-12-01"),
                       ({"date": "soon", "fields": ["aha"]}, "must be a date"),
                       ({"date": "2026-12-09", "fields": []}, "fields must be a list"),
                       ({"date": "2026-12-09", "fields": ["nope"]}, "unknown fields")]:
        assert text in run(t, "read_past_reflection", **args), args
    assert [c["tool"] for c in t.trace.calls].count("read_past_reflection") == 5
    print("✓ read_past_reflection: the named fields only; bad calls answered as text")


def test_search_past_reflections_hits_snippets_and_cap():
    t = _tools(_doc("2026-12-07", friction="the Flaky login test again"), _doc("2026-12-08"), _doc("2026-12-09", friction="flaky login"))
    out = run(t, "search_past_reflections", text="FLAKY login").splitlines()
    assert [h.split()[0] for h in out] == ["2026-12-09", "2026-12-07"]
    assert out[0].startswith("2026-12-09 frictions[0].detail: flaky login")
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


def test_reflection_schema_has_only_the_new_fields():
    for f in REMOVED:
        assert f not in Reflection.model_fields and f not in CloudReflection.model_fields and f not in ReflectionDraft.model_fields
    assert {"alignment_label", "yesterday_changes"} <= set(Reflection.model_fields)
    assert not {"alignment_label", "yesterday_changes"} & set(ReflectionDraft.model_fields)
    assert {"alignment_label", "yesterday_changes"} <= set(CloudReflection.model_fields)
    assert set(READABLE_FIELDS) == set(Reflection.model_fields) - {"date"}
    print("✓ schema: the new fields only; the model's output type leaves out the two that code sets")


# ── the Synthesizer step, with the model faked ──

OBS = DayObservation.model_validate({
    "mood_signals_user": "terse", "mood_signals_agent": "careful", "topics_raw": ["hooks"],
    "key_moments": [{"session_source": "claude-code", "turn_id": "t1", "quote": QUOTE + " Again.", "significance": "asked twice"}],
    "commit_drift": "none", "config_changes_observed": [], "friction_observed": [], "model_usage_observed": [],
    "yesterday_recs_followed": ["Name the test command."], "yesterday_recs_ignored": ["Pin the Python version."],
    "day_summary": "calm"})
DRAFT = ReflectionDraft.model_validate(_doc(DATE))


def test_context_holds_only_today_and_reflect_sets_the_code_fields():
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
        await tools.call("read_past_reflection", {"date": "2026-12-09", "fields": ["frictions"]})
        return DRAFT.model_copy(update={"date": "wrong"}), {"runner": "fake", "usage": {}}

    saved = agent._run_synthesizer, history_tools.TRACE_DIR
    tmp = Path(tempfile.mkdtemp())
    agent._run_synthesizer, history_tools.TRACE_DIR = fake, tmp
    try:
        reflection = asyncio.run(agent.reflect(OBS, facts_, DATE, "m", _store(_doc("2026-12-09")), SnapshotFiles({}))).reflection
    finally:
        agent._run_synthesizer, history_tools.TRACE_DIR = saved
    assert seen["context"] == context
    assert reflection.date == DATE
    assert [(c.change, c.happened) for c in reflection.yesterday_changes] == [
        ("Name the test command.", True), ("Pin the Python version.", False)]
    assert reflection.alignment_label == "friction"          # set by code from the score of 0.5
    (path,) = tmp.glob(f"{DATE}-*.json")
    trace = json.loads(path.read_text())
    assert [c["tool"] for c in trace["calls"]] == ["list_past_reflections", "read_past_reflection"]
    assert trace["calls"][1]["args"] == {"date": "2026-12-09", "fields": ["frictions"]}
    assert trace["evidence"]["frictions_dropped"] == 0 and trace["evidence"]["evidence_removed"] == []
    assert trace["days_read"] == ["2026-12-09"] and trace["tool_calls"] == 2 and trace["runner"] == "fake"
    assert "agents guess the test command" not in path.read_text()      # the trace holds no Reflection text
    print("✓ reflect: today's job only in the context, label and changes set by code, trace saved")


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
    assert list(history_tools.TOOL_SPECS) == ["list_past_reflections", "search_past_reflections", "read_past_reflection",
                                              "list_instruction_files_loaded", "read_instruction_file",
                                              "list_past_file_proposals"]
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
    print("✓ sdk run: our six tools only, subscription env, one max_turns stop, date and context up front")


def test_api_runner_has_the_six_tools_and_calls_them():
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    t = _tools(_doc("2026-12-09"))
    seen_tools = []

    async def model(messages, info: AgentInfo):
        if not seen_tools:
            seen_tools.extend(sorted(x.name for x in info.function_tools))
            return ModelResponse(parts=[ToolCallPart("read_past_reflection", {"date": "2026-12-09", "fields": ["aha"]})])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, DRAFT.model_dump())])

    draft, run = asyncio.run(history_tools.run_api(t, "SYSTEM", "CONTEXT", FunctionModel(model)))
    assert seen_tools == ["list_instruction_files_loaded", "list_past_file_proposals", "list_past_reflections",
                          "read_instruction_file", "read_past_reflection", "search_past_reflections"]
    assert t.days_read == {"2026-12-09"} and draft.alignment_score == 0.5 and run["runner"] == "pydantic-ai"
    print("✓ api runner: pydantic-ai agent with the same six tools")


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
    deps = chat.ChatDeps(db=store)
    asyncio.run(chat_agent.run("q", deps=deps))
    events = []
    while not deps.events.empty():
        events.append(deps.events.get_nowait())
    return replies, events


def test_chat_has_the_same_three_tools_and_no_old_ones():
    from wisen.chat import agent as chat
    from wisen.reflection_tools import TOOL_NAMES

    assert [t.name for t in chat._reflection_tools()] == list(TOOL_NAMES) == list(history_tools.TOOL_SPECS)[:3]   # the Synthesizer has three more
    assert not hasattr(chat, "get_reflection") and not hasattr(chat, "list_reflections")
    for name in TOOL_NAMES:
        assert f"- {name} " in chat._SYSTEM_PROMPT, name
    assert "get_reflection" not in chat._SYSTEM_PROMPT and "list_reflections" not in chat._SYSTEM_PROMPT
    print("✓ chat: the three shared tools, named as the Synthesizer's, in the prompt; the old two are gone")


def test_chat_reads_the_latest_day_the_synthesizer_cannot():
    store = _store(_doc("2026-12-09"), _doc("2026-12-10", friction="the latest day"))
    replies, events = _chat_run(store, [
        ("list_past_reflections", {"limit": 7}),
        ("read_past_reflection", {"date": "2026-12-10", "fields": ["frictions"]}),
        ("search_past_reflections", {"text": "latest day"}),
    ])
    assert replies[0].splitlines()[0].startswith("2026-12-10 ") and len(replies[0].splitlines()) == 2
    assert json.loads(replies[1])["frictions"][0]["detail"] == "the latest day"
    assert replies[2].startswith("2026-12-10 frictions[0].detail")
    assert [(e["type"], e["name"]) for e in events if e["type"] != "status"] == [
        (kind, n) for n in ("list_past_reflections", "read_past_reflection", "search_past_reflections")
        for kind in ("tool_call", "tool_result")]
    assert [e["summary"] for e in events if e["type"] == "tool_result"] == ["2 days", "loaded", "1 match"]
    synth = HistoryTools(store, "2026-12-10", SnapshotFiles({}), None, set())        # the same store, with the Synthesizer's limit
    assert run(synth, "read_past_reflection", date="2026-12-10", fields=["aha"]).startswith("error: date must be before")
    print("✓ chat: no date limit, same output; the Synthesizer's limit is a parameter of the same code")


def test_chat_and_synthesizer_outputs_are_identical_below_the_limit():
    store = _store(_doc("2026-12-08"), _doc("2026-12-09", score=0.9, label="aligned"))
    replies, _ = _chat_run(store, [("list_past_reflections", {"before_date": DATE, "limit": 5}),
                                   ("read_past_reflection", {"date": "2026-12-09", "fields": ["user_mood", "aha"]}),
                                   ("search_past_reflections", {"text": "name the test"})])
    synth = HistoryTools(store, DATE, SnapshotFiles({}), None, set())
    assert replies == [run(synth, "list_past_reflections", before_date=DATE, limit=5),
                       run(synth, "read_past_reflection", date="2026-12-09", fields=["user_mood", "aha"]),
                       run(synth, "search_past_reflections", text="name the test")]
    print("✓ chat and Synthesizer: byte-identical replies for the same call")


def test_chat_tool_errors_and_natural_dates():
    from datetime import UTC, datetime, timedelta

    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    store = _store(_doc(yesterday))
    replies, events = _chat_run(store, [("read_past_reflection", {"date": "yesterday", "fields": ["aha"]}),
                                        ("read_past_reflection", {"date": "2020-01-01", "fields": ["aha"]})])
    assert json.loads(replies[0]) == {"date": yesterday, "aha": _doc(yesterday)["aha"]}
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
