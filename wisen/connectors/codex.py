"""
Reads Codex (OpenAI) sessions from ~/.codex/.
Session files live in:
  ~/.codex/sessions/           — active sessions (JSONL), in YYYY/MM/DD/ folders
  ~/.codex/archived_sessions/  — completed sessions (JSONL)

Each JSONL line: { timestamp, type, payload }
Relevant types:
  session_meta   — session id, cwd
  turn_context   — one per turn: the model and effort the turn runs on
  response_item  — { type:"message", role:"user"|"assistant"|"developer", content:[{type,text}] }
  event_msg      — user_message events with plain text

Example events:

  # Session header — one per file; supplies session_id + project_path
  {"timestamp": "2026-07-21T09:12:01.000Z", "type": "session_meta",
   "payload": {"id": "0198f2…", "cwd": "/Users/me/proj"}}

  # Start of each turn — the model and effort for the agent messages after it,
  # until the next turn_context (a session can change model between turns)
  {"timestamp": "…", "type": "turn_context",
   "payload": {"model": "gpt-5.6-terra", "effort": "medium", …}}

  # Conversation messages — nested under payload, content is a block list
  {"timestamp": "…", "type": "response_item",
   "payload": {"type": "message", "role": "user",
     "content": [{"type": "input_text", "text": "add pagination"}]}}
  {"timestamp": "…", "type": "response_item",
   "payload": {"type": "message", "role": "assistant",
     "content": [{"type": "output_text", "text": "I'll add cursor-based…"}]}}

  # Codex logs its own scaffolding as ordinary messages — dropped via
  # _SKIP_ROLES, else every session would "start" with Codex's system prompt
  {"timestamp": "…", "type": "response_item",
   "payload": {"type": "message", "role": "developer",
     "content": [{"type": "input_text", "text": "# Instructions\\nYou are Codex…"}]}}

  # Duplicate channel — user prompts ALSO appear as event_msg; we read one
  # channel so each prompt counts once
  {"timestamp": "…", "type": "event_msg",
   "payload": {"type": "user_message", "message": "add pagination"}}
"""
import json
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
    interruption_turn,
    tool_call_turn,
)

_CODEX_DIR = config.root() / ".codex"
_SESSION_DIRS = ["sessions", "archived_sessions"]

# Roles to skip (system/developer instructions injected by Codex itself)
_SKIP_ROLES = {"developer", "system"}

# event_msg types that carry the actual user text
_USER_MSG_TYPES = {"user_message"}

# response_item types that are the agent calling a tool; the tool's name is payload["name"]
_TOOL_CALL_TYPES = {"function_call", "custom_tool_call"}


def _parse_session_file(path: Path) -> list[NormalizedSession]:
    events: list[dict] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []

    if not events:
        return []

    # Extract session metadata
    meta = next(
        (e["payload"] for e in events if e.get("type") == "session_meta"),
        {},
    )
    session_id = meta.get("id", path.stem)
    cwd = meta.get("cwd", "")
    project_name = repo_name(cwd) if cwd else path.stem

    turns: list[Turn] = []
    model = effort = None   # from the latest turn_context

    for e in events:
        etype = e.get("type")
        payload = e.get("payload", {})
        ts_str = e.get("timestamp", "")

        try:
            ts = datetime.fromisoformat(ts_str)
        except ValueError:
            ts = datetime.now(UTC)

        if etype == "turn_context":
            model, effort = payload.get("model"), payload.get("effort")
            continue

        # response_item: assistant or user message
        if etype == "response_item":
            if payload.get("type") in _TOOL_CALL_TYPES and payload.get("name"):
                turns.append(tool_call_turn([payload["name"]], ts, model, effort))
                continue
            role = payload.get("role", "")
            if role in _SKIP_ROLES:
                continue
            if role not in ("user", "assistant"):
                continue

            content_blocks = payload.get("content", [])
            text = " ".join(
                b.get("text", "")
                for b in content_blocks
                if isinstance(b, dict) and b.get("type") in ("input_text", "output_text", "text")
            ).strip()

            # Skip Codex-injected system context blocks
            if text.startswith(("<environment_context>", "<permissions")):
                continue
            if not text:
                continue

            turns.append(Turn(
                role=role,
                content=text,
                timestamp=ts,
                model=model if role == "assistant" else None,
                effort=effort if role == "assistant" else None,
            ))

        # event_msg with user_message type — captures the raw user prompt text
        elif etype == "event_msg":
            msg_type = payload.get("type", "")
            # "interrupted" is the user stopping the turn; the other reasons ("replaced", "review_ended") are not.
            if msg_type == "turn_aborted" and payload.get("reason") == "interrupted":
                turns.append(interruption_turn(ts))
                continue
            if msg_type not in _USER_MSG_TYPES:
                continue
            text = payload.get("message", "").strip()
            if not text:
                # Fall back to text_elements
                elements = payload.get("text_elements", [])
                text = " ".join(
                    el.get("text", "") for el in elements if isinstance(el, dict)
                ).strip()
            if not text:
                continue
            # Deduplicate: skip if same content as last user turn (Codex sometimes emits both)
            if turns and turns[-1].role == "user" and turns[-1].content[:50] == text[:50]:
                continue
            turns.append(Turn(
                role="user",
                content=text,
                timestamp=ts,
            ))

    if not turns:
        return []

    turns.sort(key=lambda t: t.timestamp)
    turns = fold_tool_calls(turns)
    if not turns:
        return []
    date = turns[0].timestamp.date().isoformat()

    return [NormalizedSession(
        session_id=f"codex:{cwd}:{session_id}",
        source="codex",
        project_path=cwd,
        project_name=project_name,
        date=date,
        started_at=turns[0].timestamp,
        ended_at=turns[-1].timestamp,
        turns=turns,
        metadata=compute_metadata(turns),
        raw_source_path=str(path),
    )]


async def ingest(date: str | None = None) -> AsyncIterator[NormalizedSession]:
    if not _CODEX_DIR.exists():
        return

    for subdir_name in _SESSION_DIRS:
        subdir = _CODEX_DIR / subdir_name
        if not subdir.exists():
            continue
        for jsonl_file in subdir.rglob("*.jsonl"):
            for session in _parse_session_file(jsonl_file):
                if date and session.date != date:
                    continue
                yield session
