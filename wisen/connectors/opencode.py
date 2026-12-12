"""
Reads opencode sessions from ~/.local/share/opencode/opencode.db (SQLite).

Schema (v1.17+):
  session  — id, title, directory, time_created, time_updated
  message  — id, session_id, time_created, data (JSON: {role, ...}); an assistant message's
             data also holds "modelID" (the model) and, for some models, "variant" (the
             reasoning setting, e.g. "high")
  part     — id, message_id, session_id, time_created, data (JSON: {type, text, ...})
"""
import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

from wisen import config
from wisen.connectors.project import repo_name
from wisen.ingestion.normalizer import (
    NormalizedSession,
    Turn,
    compute_metadata,
    fold_tool_calls,
    skill_call_name,
    tool_call_turn,
)

_DB_PATH = config.root() / ".local" / "share" / "opencode" / "opencode.db"


def _ts(ms: int | None) -> datetime:
    if ms is None:
        return datetime.now(UTC)
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def _read_sessions(db_path: Path) -> list[dict]:
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        cur.execute("SELECT id, title, directory, time_created, time_updated FROM session")
        sessions = [dict(r) for r in cur.fetchall()]

        # data column contains JSON with role
        cur.execute("SELECT id, session_id, time_created, data FROM message ORDER BY time_created")
        messages = [dict(r) for r in cur.fetchall()]

        # data column contains JSON with type + text
        cur.execute("SELECT message_id, data FROM part ORDER BY time_created")
        parts = [dict(r) for r in cur.fetchall()]

        conn.close()
        return _assemble(sessions, messages, parts)
    except sqlite3.Error:
        return []


def _parse_data(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}


def _tool_name(part: dict) -> str:
    """The tool a "tool" part called; for the skill tool, "Skill:<name>"."""
    if part["tool"] == "skill":
        inp = (part.get("state") or {}).get("input")
        return skill_call_name(inp.get("name") if isinstance(inp, dict) else None)
    return part["tool"]


def _assemble(sessions, messages, parts) -> list[dict]:
    # Collect text content per message_id
    parts_by_msg: dict[str, list[str]] = {}
    tools_by_msg: dict[str, list[str]] = {}
    for p in parts:
        mid = p["message_id"]
        d = _parse_data(p.get("data"))
        if d.get("type") == "text" and d.get("text"):
            parts_by_msg.setdefault(mid, []).append(d["text"])
        elif d.get("type") == "tool" and d.get("tool"):
            tools_by_msg.setdefault(mid, []).append(_tool_name(d))

    # Parse role from message.data, attach text content
    msgs_by_session: dict[str, list[dict]] = {}
    for m in messages:
        d = _parse_data(m.get("data"))
        m["role"] = d.get("role", "")
        m["model"] = d.get("modelID") if m["role"] == "assistant" else None
        m["effort"] = d.get("variant") if m["model"] else None
        m["content"] = " ".join(parts_by_msg.get(m["id"], []))
        m["tool_names"] = tools_by_msg.get(m["id"], [])
        msgs_by_session.setdefault(m["session_id"], []).append(m)

    return [
        {"session": s, "messages": msgs_by_session.get(s["id"], [])}
        for s in sessions
    ]


async def ingest(date: str | None = None) -> AsyncIterator[NormalizedSession]:
    for raw in _read_sessions(_DB_PATH):
        s = raw["session"]
        msgs = raw["messages"]
        if not msgs:
            continue

        turns = []
        for m in msgs:
            role = m.get("role", "")
            if role not in ("user", "assistant"):
                continue
            content = m.get("content", "").strip()
            tool_names = m["tool_names"] if role == "assistant" else []
            if not content:
                if tool_names:
                    turns.append(tool_call_turn(tool_names, _ts(m.get("time_created")), m["model"], m["effort"]))
                continue
            turns.append(Turn(
                role=role,
                content=content,
                timestamp=_ts(m.get("time_created")),
                has_tool_call=bool(tool_names),
                tool_names=tool_names,
                model=m["model"],
                effort=m["effort"],
            ))

        turns = fold_tool_calls(sorted(turns, key=lambda t: t.timestamp))
        if not turns:
            continue
        session_date = turns[0].timestamp.date().isoformat()
        if date and session_date != date:
            continue

        yield NormalizedSession(
            session_id=f"opencode:{s['id']}",
            source="opencode",
            project_path=s.get("directory", ""),
            project_name=repo_name(s["directory"]) if s.get("directory") else s.get("title") or "opencode",
            date=session_date,
            started_at=turns[0].timestamp,
            ended_at=turns[-1].timestamp,
            turns=turns,
            metadata=compute_metadata(turns),
            raw_source_path=str(_DB_PATH),
        )
