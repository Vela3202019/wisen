"""
Codex connector finds sessions in the YYYY/MM/DD folders Codex writes, and
still finds files at the top level of sessions/ and archived_sessions/.
Run from the repo root:  python3 -m tests.test_codex
"""
import asyncio
import json
import os
import tempfile
from pathlib import Path

HOME = Path(tempfile.mkdtemp(prefix="wisen-codex-"))
os.environ["WISEN_ROOT_DIR"] = str(HOME)  # the connector fixes its dir at import

from wisen.connectors import codex


def _write(path: Path, sid: str, day: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [
        {"timestamp": f"{day}T09:00:00+00:00", "type": "session_meta",
         "payload": {"id": sid, "cwd": "/work/demo"}},
        {"timestamp": f"{day}T09:00:01+00:00", "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": f"question {sid}"}]}},
        {"timestamp": f"{day}T09:00:02+00:00", "type": "response_item",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": f"answer {sid}"}]}},
    ]
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")


async def ids(date: str | None = None) -> set[str]:
    return {s.session_id.rsplit(":", 1)[-1] async for s in codex.ingest(date)}


async def main():
    sessions = HOME / ".codex" / "sessions"
    _write(sessions / "2026" / "12" / "09" / "rollout-nested.jsonl", "nested", "2026-12-09")
    _write(sessions / "rollout-top.jsonl", "top", "2026-12-09")
    _write(HOME / ".codex" / "archived_sessions" / "rollout-archived.jsonl", "archived", "2026-12-08")
    _write(HOME / ".codex" / "archived_sessions" / "2026" / "12" / "07" / "rollout-archived-nested.jsonl",
           "archived-nested", "2026-12-07")

    assert await ids() == {"nested", "top", "archived", "archived-nested"}, await ids()
    assert await ids("2026-12-09") == {"nested", "top"}, await ids("2026-12-09")
    print("ok: nested and top-level Codex sessions are both ingested")


asyncio.run(main())
