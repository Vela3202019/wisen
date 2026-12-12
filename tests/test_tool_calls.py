"""
Connectors record the tool calls (and skill calls) of each agent turn, and the
interruptions Pi and Codex write in their own way, in the form Claude Code's are in.
A Pi "error" stop is the provider failing, not the user, so it is not one.
Run from the repo root:  python3 -m tests.test_tool_calls
"""
import asyncio
import json
import os
import sqlite3
import tempfile
from pathlib import Path

HOME = Path(tempfile.mkdtemp(prefix="wisen-tools-")).resolve()
os.environ["WISEN_ROOT_DIR"] = str(HOME)  # connectors fix their dirs at import

from wisen.connectors import claude_code, codex, gemini_cli, opencode, pi
from wisen.evals.miner import normalized_predictions
from wisen.ingestion.normalizer import INTERRUPTION_MARKER

DAY = "2026-12-09"


def jl(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")


async def collect(mod) -> list:
    return [s async for s in mod.ingest()]


def tools(session) -> list[str]:
    return [n for t in session.turns for n in t.tool_names]


def interruptions(session) -> int:
    return sum(1 for _, p in normalized_predictions(session) if p == "interruption")


def ts(n: int) -> str:
    return f"{DAY}T09:00:{n:02d}+00:00"


async def test_claude_code():
    def ev(n, role, content, mid):
        return {"type": role, "sessionId": "s1", "cwd": "/work/demo", "timestamp": ts(n),
                "message": {"id": mid, "role": role, "content": content}}
    jl(HOME / ".claude/projects/-work-demo/s1.jsonl", [
        ev(1, "user", "fix it", "u1"),
        ev(2, "assistant", [{"type": "text", "text": "Looking."}], "a1"),
        ev(3, "assistant", [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}], "a1"),
        ev(4, "user", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}], "u2"),
        ev(5, "assistant", [{"type": "tool_use", "id": "t2", "name": "Skill",
                             "input": {"skill": "commit-msg"}}], "a2"),
        ev(6, "user", [{"type": "tool_result", "tool_use_id": "t2", "content": "ok"}], "u3"),
        ev(7, "assistant", [{"type": "text", "text": "Done."}], "a3"),
        # a copy of the API request: the whole conversation again, with no timestamp
        {"type": "api-request-blob", "sessionId": "s1", "hash": "h",
         "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]}},
        {"type": "api-request-blob", "sessionId": "s1", "hash": "h2",
         "message": {"role": "user", "content": [{"type": "text", "text": "fix it"}]}},
    ])
    [s] = await collect(claude_code)
    assert tools(s) == ["Read", "Skill:commit-msg"], tools(s)  # tool-only messages are kept, not lost
    assert [t.content for t in s.turns if t.role == "assistant"] == ["Looking.", "Done."]
    assert s.turns[1].has_tool_call
    assert len(s.turns) == 5 and s.ended_at.isoformat() == ts(7), "api-request-blob events are not turns"
    print("ok: claude-code tool calls, with the skill's name")


async def test_codex():
    jl(HOME / ".codex/sessions/2026/12/09/rollout.jsonl", [
        {"timestamp": ts(0), "type": "session_meta", "payload": {"id": "c1", "cwd": "/work/demo"}},
        {"timestamp": ts(1), "type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "run tests"}]}},
        {"timestamp": ts(2), "type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Running."}]}},
        {"timestamp": ts(3), "type": "response_item", "payload": {
            "type": "function_call", "name": "shell", "arguments": "{}"}},
        {"timestamp": ts(4), "type": "response_item", "payload": {
            "type": "custom_tool_call", "name": "exec", "input": "ls"}},
        {"timestamp": ts(5), "type": "response_item", "payload": {
            "type": "function_call_output", "output": "ok"}},
        {"timestamp": ts(6), "type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}},
        {"timestamp": ts(7), "type": "event_msg", "payload": {"type": "turn_aborted", "reason": "replaced"}},
    ])
    [s] = await collect(codex)
    assert tools(s) == ["shell", "exec"], tools(s)
    assert interruptions(s) == 1, interruptions(s)  # only the user's interrupt counts
    assert any(INTERRUPTION_MARKER in t.content for t in s.turns)
    print("ok: codex tool calls, and turn_aborted (interrupted) as an interruption")


async def test_pi():
    def msg(n, mid, parent, message):
        return {"type": "message", "id": mid, "parentId": parent, "timestamp": ts(n), "message": message}
    jl(HOME / ".pi/agent/sessions/--work-demo--/2026-12-09T09-00-00_p1.jsonl", [
        {"type": "session", "id": "p1", "cwd": "/work/demo", "timestamp": ts(0)},
        msg(1, "m1", None, {"role": "user", "content": "look around"}),
        msg(2, "m2", "m1", {"role": "assistant", "stopReason": "toolUse", "content": [
            {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {}}]}),
        msg(3, "m3", "m2", {"role": "toolResult", "toolName": "bash",
                            "content": [{"type": "text", "text": "ok"}]}),
        msg(4, "m4", "m3", {"role": "assistant", "stopReason": "aborted", "errorMessage": "Operation aborted",
                            "content": [{"type": "thinking", "thinking": "hmm"}]}),
        msg(5, "m5", "m4", {"role": "user", "content": "never mind"}),
        msg(6, "m6", "m5", {"role": "assistant", "stopReason": "error", "errorMessage": "429",
                            "content": []}),
        msg(7, "m7", "m6", {"role": "user", "content": "try again"}),
        msg(8, "m8", "m7", {"role": "assistant", "stopReason": "stop", "content": [
            {"type": "text", "text": "Done."}]}),
    ])
    [s] = [x for x in await collect(pi) if x.source == "pi" and x.project_path == "/work/demo"]
    assert tools(s) == ["bash"], tools(s)
    assert interruptions(s) == 1, interruptions(s)  # the abort counts; the error stop does not
    print("ok: pi tool calls, abort as an interruption, error stop not")


async def test_opencode():
    db = HOME / ".local/share/opencode/opencode.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.executescript("""
        create table session (id, title, directory, time_created, time_updated);
        create table message (id, session_id, time_created, data);
        create table part (id, message_id, session_id, time_created, data);""")
    con.execute("insert into session values ('o1','t','/work/demo',0,0)")
    base = 1796806800000  # 2026-12-09 09:00 UTC
    for i, (mid, role) in enumerate([("m1", "user"), ("m2", "assistant"), ("m3", "assistant")]):
        con.execute("insert into message values (?,?,?,?)", (mid, "o1", base + i * 1000, json.dumps({"role": role})))
    parts = {"m1": [{"type": "text", "text": "read it"}],
             "m2": [{"type": "tool", "tool": "read", "state": {"input": {}}},
                    {"type": "tool", "tool": "skill", "state": {"input": {"name": "commit-msg"}}}],
             "m3": [{"type": "text", "text": "Done."}]}
    for i, (mid, ps) in enumerate(parts.items()):
        for j, p in enumerate(ps):
            con.execute("insert into part values (?,?,?,?,?)", (f"p{i}{j}", mid, "o1", base + i * 1000 + j, json.dumps(p)))
    con.commit()
    con.close()
    [s] = await collect(opencode)
    assert tools(s) == ["read", "Skill:commit-msg"], tools(s)
    print("ok: opencode tool calls, with the skill's name")


async def test_gemini():
    path = HOME / ".gemini/tmp/gemini-g1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"sessionId": "g1", "createdAt": ts(0), "conversationHistory": [
        {"role": "user", "parts": [{"text": "list files"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "list_directory", "args": {}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "list_directory", "response": {}}}]},
        {"role": "model", "parts": [{"text": "Here they are."}]},
    ]}))
    [s] = await collect(gemini_cli)
    assert tools(s) == ["list_directory"], tools(s)
    print("ok: gemini tool calls")


async def main():
    await test_claude_code()
    await test_codex()
    await test_pi()
    await test_opencode()
    await test_gemini()


asyncio.run(main())
