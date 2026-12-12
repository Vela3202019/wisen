"""
Observer prompt caps by turn kind (no model call). Run from the repo root:
  python3 -m tests.test_observer_caps
"""
from datetime import UTC, datetime

from wisen.ingestion.normalizer import NormalizedSession, Turn, compute_metadata
from wisen.synthesis.agent import _format_session, turn_id

TS = datetime(2026, 1, 15, tzinfo=UTC)


def _session(turns, source="claude-code"):
    return NormalizedSession(
        session_id="s1", source=source, project_path="/p", project_name="p", date="2026-01-15",
        started_at=TS, ended_at=TS, turns=turns, metadata=compute_metadata(turns), raw_source_path="x",
    )


def _user(text="", tool="", **kw):
    """A Claude Code user turn: typed text plus optional tool output."""
    content = "\n".join(p for p in (f"[tool_result] {tool}" if tool else "", text) if p)
    return Turn(role="user", content=content, timestamp=TS, user_text=text, **kw)


def _agent(text):
    return Turn(role="assistant", content=text, timestamp=TS)


def test_typed_cap():
    short = "s" * 3999 + "!"
    out = _format_session(_session([_user(short)]))
    assert f"You: {short}" in out
    long = "H" * 3000 + "M" * 5000 + "T" * 3000
    out = _format_session(_session([_user(long)]))
    assert "…[cut 7,000 chars]…" in out
    assert "H" * 2000 in out and "T" * 2000 in out and "M" not in out.replace("Agent", "")
    assert len(out) < 4300 + 200


def test_agent_cap():
    out = _format_session(_session([_agent("a" * 1000)]))
    assert "Agent: " + "a" * 1000 in out and "cut" not in out
    out = _format_session(_session([_agent("S" * 600 + "x" * 5000 + "E" * 600)]))
    assert "…[cut 5,200 chars]…" in out and "S" * 500 in out and "E" * 500 in out and "x" not in out


def test_tool_output_cap():
    turn = Turn(role="user", content="[tool_result] " + "o" * 1000, timestamp=TS, user_text="")
    out = _format_session(_session([turn]))
    assert "[tool_result] " + "o" * 186 + "… [cut 814 chars]" in out
    assert "o" * 187 not in out
    pi_turn = Turn(role="user", content="[tool_result] " + "p" * 500, timestamp=TS)  # Pi: no user_text
    out = _format_session(_session([pi_turn]))
    assert "… [cut 314 chars]" in out and "[user-turn-id" not in out


def test_mixed_turn_caps_each_part():
    out = _format_session(_session([_user("T" * 300, tool="o" * 1000)]))
    assert "T" * 300 in out and "… [cut " in out and "o" * 200 not in out


def test_always_kept():
    long = "[tool_result] The user doesn't want to proceed with this tool use. " + "r" * 900
    rejected = Turn(role="user", content=long, timestamp=TS, user_text="", tool_rejected=True)
    interrupted = _user("[Request interrupted by user for tool use]")
    mode = Turn(role="user", content="[permission-mode] switched to plan", timestamp=TS)
    out = _format_session(_session([rejected, interrupted, mode]))
    assert long in out and "[Request interrupted by user for tool use]" in out
    assert "[permission-mode] switched to plan" in out and "cut" not in out


def test_harness_messages_dropped():
    harness = ["<system-reminder>x</system-reminder>", "<task-notification>done", "<command-name>/clear",
               "<local-command-stdout>ok", "<bash-input>ls", "Caveat: the messages below"]
    turns = [_user(h) for h in harness] + [_user("real question")]
    out = _format_session(_session(turns))
    for h in harness:
        assert h not in out, h
    assert out.count("[user-turn-id") == 1 and "You: real question" in out
    # a dropped turn still has its tool output kept
    out = _format_session(_session([_user("<system-reminder>x", tool="ran fine")]))
    assert "system-reminder" not in out and "[tool_result] ran fine" in out and "[user-turn-id" not in out


def test_turn_ids_stable():
    turns = [_user("<system-reminder>x"), _user("first"), _agent("ok"), _user("second")]
    s = _session(turns)
    out = _format_session(s)
    assert f"[user-turn-id {turn_id(s, 0)}]" not in out
    assert f"[user-turn-id {turn_id(s, 1)}]\nYou: first" in out
    assert f"[user-turn-id {turn_id(s, 3)}]\nYou: second" in out


def test_git_sessions_unchanged():
    out = _format_session(_session([Turn(role="user", content="c" * 900, timestamp=TS)], source="git"))
    assert "You: " + "c" * 400 in out and "c" * 401 not in out and "[user-turn-id" not in out


def test_connectors_do_not_cut():
    from wisen.connectors.claude_code import _events_to_turns
    big = "z" * 6000
    events = [{"type": "user", "timestamp": TS.isoformat(),
               "message": {"role": "user", "content": [{"type": "text", "text": big}]}}]
    assert _events_to_turns(events)[0].content == big


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("OK")
