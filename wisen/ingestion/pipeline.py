"""
Reads all local agent data into memory. Nothing is written to the store here.
The store only receives the final Reflection produced by the synthesis agent.

Returns:
  IngestResult.sessions — NormalizedSession objects from all connectors
  IngestResult.configs  — AgentConfig objects (CLAUDE.md, AGENTS.md, MCP, etc.)
"""
from dataclasses import dataclass, field
from datetime import UTC, datetime

from wisen.connectors import (
    agent_configs,
    claude_code,
    codex,
    cursor,
    gemini_cli,
    generic_export,
    git_commits,
    opencode,
    pi,
)
from wisen.connectors.agent_configs import AgentConfig
from wisen.ingestion.normalizer import NormalizedSession, sessions_on_day


@dataclass
class IngestResult:
    sessions: list[NormalizedSession] = field(default_factory=list)
    configs: list[AgentConfig] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def day_sessions(self, date: str) -> list[NormalizedSession]:
        """The agent sessions with turns on `date` (local time), each cut to that day's turns. Git commits are not sessions."""
        return [s for s in sessions_on_day(self.sessions, date) if s.source != "git"]

    def day_commits(self, date: str) -> list[NormalizedSession]:
        """The git commit sessions on `date` (local time)."""
        return [s for s in sessions_on_day(self.sessions, date) if s.source == "git"]

    def summary(self) -> dict:
        by_source: dict[str, int] = {}
        for s in self.sessions:
            by_source[s.source] = by_source.get(s.source, 0) + 1
        return {
            "total_sessions": len(self.sessions),
            "total_configs": len(self.configs),
            "by_source": by_source,
            "errors": self.errors,
        }


def _local_connectors(date: str | None) -> list:
    return [
        ("claude-code",  claude_code.ingest(date)),
        ("codex",        codex.ingest(date)),
        ("opencode",     opencode.ingest(date)),
        ("cursor",       cursor.ingest(date)),
        ("gemini-cli",   gemini_cli.ingest(date)),
        ("pi",           pi.ingest(date=date)),
        ("export",       generic_export.ingest(date=date)),
    ]


async def _read(result: IngestResult, connectors: list) -> None:
    for source_name, gen in connectors:
        try:
            async for session in gen:
                result.sessions.append(session)
        except (OSError, ValueError) as e:
            result.errors.append(f"{source_name}: {e}")


async def ingest_sessions(date: str) -> IngestResult:
    """The day's agent sessions from local history only: no git commits, so
    no network."""
    result = IngestResult()
    await _read(result, _local_connectors(date))
    return result


async def session_days() -> tuple[dict[str, dict[str, int]], list[str]]:
    """Every day with agent sessions in local history, as date -> source ->
    session count (a session counts on each day it has turns), plus connector errors. Sessions are counted and dropped as
    they are read, so a long history is not held in memory."""
    days: dict[str, dict[str, int]] = {}
    errors: list[str] = []
    for source_name, gen in _local_connectors(None):
        try:
            async for session in gen:
                for day in session.days():
                    by_source = days.setdefault(day, {})
                    by_source[session.source] = by_source.get(session.source, 0) + 1
        except (OSError, ValueError) as e:
            errors.append(f"{source_name}: {e}")
    return days, errors


async def ingest_all(date: str | None = None) -> IngestResult:
    result = IngestResult()
    today = date or datetime.now(UTC).date().isoformat()

    await _read(result, [*_local_connectors(date), ("git", git_commits.ingest(date))])

    try:
        async for config in agent_configs.ingest(today):
            result.configs.append(config)
    except (OSError, ValueError) as e:
        result.errors.append(f"agent_configs: {e}")

    return result
