"""Pi export search keeps valid turns on both sides of malformed messages."""
import asyncio
import json
import os
import tempfile
from pathlib import Path


async def main():
    with tempfile.TemporaryDirectory() as root:
        # Search resolves both paths at import time.
        os.environ["WISEN_ROOT_DIR"] = root
        os.environ["PI_EXPORT_DIR"] = root
        from wisen.chat.search import search_chat_history

        messages = [
            {"role": "human", "content": "find the parser", "created_at": "2026-01-15T10:00:00Z"},
            None,
            "bad message",
            {"role": ["user"], "content": "ignore this parser"},
            {"role": "Pi", "content": "the parser is here", "created_at": "2026-01-15T10:01:00Z"},
        ]
        for export in ([{"messages": messages}], {"turns": messages}):
            (Path(root) / "export.json").write_text(json.dumps(export), encoding="utf-8")
            hits = await search_chat_history("parser", sources=["pi"])
            assert [(h["role"], h["excerpt"]) for h in hits] == [
                ("user", "find the parser"),
                ("assistant", "the parser is here"),
            ], hits


asyncio.run(main())
