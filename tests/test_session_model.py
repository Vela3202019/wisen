"""
Each connector records the model (and effort) of each agent turn, from the agent's own file,
and records nothing where the file names none. A session lists the models it used; DayFacts
and the `list_sessions` line show them. One fixture per connector that records a model (Claude Code, Codex, Pi, opencode); Cursor and
Gemini CLI files show none, so they record none. No model call.
Run from the repo root:  python3 -m tests.test_session_model
"""
import asyncio
import json
import os
import sqlite3
import tempfile
from pathlib import Path

HOME = Path(tempfile.mkdtemp(prefix="wisen-models-"))
os.environ["WISEN_ROOT_DIR"] = str(HOME)  # connectors fix their dirs at import
os.environ["GIT_SCAN_DIRS"] = str(HOME / "repos")

from wisen.connectors import claude_code, codex, opencode, pi
from wisen.ingestion.pipeline import IngestResult
from wisen.synthesis import facts

DAY = "2026-12-09"
MS = 1_796_810_000_000   # 2026-12-09, in ms


def jsonl(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")


def at(minute: int) -> str:
    return f"{DAY}T09:{minute:02d}:00+00:00"


def models_of(session):
    return [(t.role, t.model, t.effort) for t in session.turns]


async def one(connector):
    return [s async for s in connector.ingest(DAY)]


async def main():
    # Claude Code: message.model, the event's effort; "<synthetic>" is no model; a tool-only message counts
    def cc(minute, model, effort=None, content="text", tool=None):
        blocks = [{"type": "tool_use", "id": "t", "name": tool, "input": {}}] if tool else [{"type": "text", "text": content}]
        e = {"type": "assistant", "sessionId": "s1", "cwd": "/w/demo", "timestamp": at(minute),
             "message": {"role": "assistant", "model": model, "content": blocks}}
        if effort:
            e["effort"] = effort
        return e
    jsonl(HOME / ".claude/projects/-w-demo/s1.jsonl", [
        {"type": "user", "sessionId": "s1", "cwd": "/w/demo", "timestamp": at(0),
         "message": {"role": "user", "content": "hello"}},
        cc(1, "claude-opus-5-5", "xhigh", "one"),
        cc(2, "claude-sonnet-5-5", "medium", "two"),
        cc(3, "claude-sonnet-5-5", "medium", tool="Bash", content=""),
        cc(4, "<synthetic>", None, "No response requested."),
    ])
    jsonl(HOME / ".claude/projects/-w-old/s2.jsonl", [   # an agent turn with no model key: nothing recorded
        {"type": "user", "sessionId": "s2", "cwd": "/w/old", "timestamp": at(0),
         "message": {"role": "user", "content": "hi"}},
        {"type": "assistant", "sessionId": "s2", "timestamp": at(1),
         "message": {"role": "assistant", "content": [{"type": "text", "text": "yes"}]}},
    ])
    jsonl(HOME / ".claude/projects/-w-first/s3.jsonl", [   # the first agent message only calls a tool: its model is kept
        {"type": "user", "sessionId": "s3", "cwd": "/w/first", "timestamp": at(0),
         "message": {"role": "user", "content": "hi"}},
        {**cc(1, "claude-opus-5-5", "high", tool="Bash", content=""), "sessionId": "s3", "cwd": "/w/first"},
        {**cc(2, "<synthetic>", None, "No response requested."), "sessionId": "s3", "cwd": "/w/first"},
    ])
    s1, s2, s3 = sorted(await one(claude_code), key=lambda s: s.session_id.rsplit(":", 1)[-1])
    assert s3.models() == ["claude-opus-5-5"] and s3.turns[-1].effort == "high", models_of(s3)
    # the "<synthetic>" reply has no model; the tool-only message folds into the turn before it
    assert models_of(s1) == [("user", None, None), ("assistant", "claude-opus-5-5", "xhigh"),
                             ("assistant", "claude-sonnet-5-5", "medium"), ("assistant", None, None)], models_of(s1)
    assert s1.models() == ["claude-opus-5-5", "claude-sonnet-5-5"], s1.models()
    assert s2.models() == [] and all(t.model is None for t in s2.turns), models_of(s2)

    # Codex: turn_context sets the model for the turns after it; a change shows per turn
    def cx(minute, kind, payload):
        return {"timestamp": at(minute), "type": kind, "payload": payload}
    def msg(role, text):
        return {"type": "message", "role": role, "content": [{"type": "output_text", "text": text}]}
    jsonl(HOME / ".codex/sessions/rollout-a.jsonl", [
        cx(0, "session_meta", {"id": "a", "cwd": "/w/demo"}),
        cx(1, "turn_context", {"model": "gpt-6.2-sol", "effort": "medium"}),
        cx(1, "response_item", msg("user", "go")),
        cx(2, "response_item", msg("assistant", "one")),
        cx(3, "turn_context", {"model": "gpt-6-astra", "effort": "low"}),
        cx(4, "response_item", {"type": "function_call", "name": "exec_command"}),
        cx(5, "response_item", msg("assistant", "two")),
    ])
    jsonl(HOME / ".codex/sessions/rollout-b.jsonl", [   # no turn_context: nothing recorded
        cx(0, "session_meta", {"id": "b", "cwd": "/w/demo"}),
        cx(1, "response_item", msg("user", "go")),
        cx(2, "response_item", msg("assistant", "one")),
    ])
    a, b = sorted(await one(codex), key=lambda s: s.session_id)
    assert models_of(a) == [("user", None, None), ("assistant", "gpt-6.2-sol", "medium"),
                            ("assistant", "gpt-6-astra", "low")], models_of(a)
    assert a.models() == ["gpt-6.2-sol", "gpt-6-astra"] and b.models() == [], (a.models(), b.models())

    # Pi: model and thinkingLevel on each assistant message
    def pi_msg(i, minute, role, **kw):
        return {"type": "message", "id": f"m{i}", "parentId": f"m{i - 1}" if i else None, "timestamp": at(minute),
                "message": {"role": role, "content": [{"type": "text", "text": f"{role} {i}"}], **kw}}
    jsonl(HOME / ".pi/agent/sessions/--w-demo--/p1.jsonl", [
        {"type": "session", "id": "p1", "cwd": "/w/demo", "timestamp": at(0)},
        pi_msg(0, 0, "user"),
        pi_msg(1, 1, "assistant", model="deepseek-flash", thinkingLevel="high"),
        pi_msg(2, 2, "user"),
        pi_msg(3, 3, "assistant", model="claude-opus-5-5"),   # no thinkingLevel written: none recorded
    ])
    (p1,) = await one(pi)
    assert models_of(p1) == [("user", None, None), ("assistant", "deepseek-flash", "high"), ("user", None, None),
                             ("assistant", "claude-opus-5-5", None)], models_of(p1)
    assert p1.models() == ["deepseek-flash", "claude-opus-5-5"]

    # opencode: modelID and variant on the assistant message data
    db = HOME / ".local/share/opencode/opencode.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.executescript("""create table session (id, title, directory, time_created, time_updated);
        create table message (id, session_id, time_created, data);
        create table part (id, message_id, session_id, time_created, data);""")
    conn.execute("insert into session values ('o1','t','/w/demo',?,?)", (MS, MS))
    rows = [("m1", MS, {"role": "user"}, "go"),
            ("m2", MS + 1000, {"role": "assistant", "modelID": "deepseek-v4-pro", "variant": "high"}, "one"),
            ("m3", MS + 2000, {"role": "assistant", "modelID": "big-pickle"}, "two")]
    for mid, t, data, text in rows:
        conn.execute("insert into message values (?,?,?,?)", (mid, "o1", t, json.dumps(data)))
        conn.execute("insert into part values (?,?,?,?,?)", (f"p{mid}", mid, "o1", t, json.dumps({"type": "text", "text": text})))
    conn.commit()
    conn.close()
    (o1,) = [s for s in await one(opencode)]
    assert models_of(o1) == [("user", None, None), ("assistant", "deepseek-v4-pro", "high"),
                             ("assistant", "big-pickle", None)], models_of(o1)

    # DayFacts and the list_sessions line
    result = IngestResult(sessions=[s1, s2, a, b, p1, o1])
    day = facts.day_facts(result, DAY)
    assert day.models_by_agent == {
        "claude-code": ["claude-opus-5-5", "claude-sonnet-5-5"],
        "codex": ["gpt-6.2-sol", "gpt-6-astra"],
        "pi": ["deepseek-flash", "claude-opus-5-5"],
        "opencode": ["deepseek-v4-pro", "big-pickle"]}, day.models_by_agent
    lines = [facts.session_line(f, s) for (k, s), f in zip(facts.day_sessions(result, DAY).items(), day.sessions)]
    assert any("model=claude-opus-5-5/xhigh:1,claude-sonnet-5-5/medium:1 " in ln for ln in lines), lines
    assert sum(" model=- " in ln for ln in lines) == 2, lines   # the two sessions whose files name no model
    assert "models per agent: claude-code claude-opus-5-5, claude-sonnet-5-5" in facts.format_stats(day)

    print("OK")


asyncio.run(main())
