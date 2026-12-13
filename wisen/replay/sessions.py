"""
The owner's sessions, as the replay agent's history tools see them. One class, `LocalSessions`, over the
connectors (wisen/ingestion/pipeline.py): the sessions of each day on this machine. A turn is named by the same
`turn_id` as everywhere else (wisen/synthesis/agent.py), so a turn id from a Reflection finds its turn here.

Tests give the tools a stand-in with the same three methods (the sessions of a temp folder).
"""
from dataclasses import dataclass
from datetime import date as Date
from datetime import timedelta

from wisen.ingestion.normalizer import NormalizedSession
from wisen.ingestion.pipeline import ingest_sessions
from wisen.replay import raw
from wisen.synthesis import agent as full_agent
from wisen.synthesis.evidence import quote_in_text

MAX_DAYS = 14
HEAD_CHARS = 300


@dataclass
class UserTurn:
    turn_id: str
    session_id: str
    source: str
    raw_path: str
    project_path: str
    date: str
    index: int         # the turn's number in the session
    text: str          # the whole message


def _turns(s: NormalizedSession) -> list[UserTurn]:
    return [UserTurn(full_agent.turn_id(s, i), s.session_id, s.source, s.raw_source_path, s.project_path, s.date, i,
                     t.user_text or t.content) for i, t in enumerate(s.turns) if t.role == "user"]


class LocalSessions:
    def __init__(self):
        self._days: dict[str, list[NormalizedSession]] = {}

    async def _day(self, day: str) -> list[NormalizedSession]:
        if day not in self._days:
            self._days[day] = [s for s in (await ingest_sessions(day)).sessions if s.source in raw.HARNESSES]
        return self._days[day]

    async def sessions(self, source: str | None, project_path: str | None, date_from: str,
                       date_to: str) -> list[NormalizedSession]:
        first, last = Date.fromisoformat(date_from), Date.fromisoformat(date_to)
        if last < first or (last - first).days >= MAX_DAYS:
            raise ValueError(f"a window is at most {MAX_DAYS} days, from date_from to date_to")
        found = []
        for n in range((last - first).days + 1):
            found += [s for s in await self._day((first + timedelta(days=n)).isoformat())
                      if (source is None or s.source == source)
                      and (project_path is None or s.project_path == project_path)]
        return sorted(found, key=lambda s: s.started_at)

    async def find(self, quote: str, day: str) -> list[UserTurn]:
        """The user turns of `day` whose text holds `quote`."""
        return [t for s in await self._day(day) for t in _turns(s) if quote_in_text(quote, t.text)]

    async def turns(self, session_id: str, day: str) -> list[UserTurn]:
        return [t for s in await self._day(day) if s.session_id == session_id for t in _turns(s)]

    async def turn(self, turn_id: str, days: list[str]) -> UserTurn | None:
        for day in days:
            for s in await self._day(day):
                for t in _turns(s):
                    if t.turn_id == turn_id:
                        return t
        return None
