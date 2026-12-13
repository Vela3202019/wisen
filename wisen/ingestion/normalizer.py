import re
from collections.abc import Iterable
from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    timestamp: datetime
    has_tool_call: bool = False
    tool_names: list[str] = []
    user_text: str | None = None
    tool_rejected: bool = False
    model: str | None = None    # agent turns only: the model the agent's own file names for this turn
    effort: str | None = None   # the effort or reasoning setting, only where the file writes it next to the model


class SessionMetadata(BaseModel):
    total_turns: int
    user_turns: int
    assistant_turns: int
    session_length_minutes: float


def local_day(ts: datetime) -> str:
    """The day (YYYY-MM-DD) a moment falls on in the machine's local time zone. A time
    without a zone is taken as local time already. This is the only place a day is decided."""
    return ts.astimezone().date().isoformat()


class NormalizedSession(BaseModel):
    session_id: str
    source: Literal["claude-code", "cursor", "opencode", "codex", "gemini-cli", "pi", "export", "git"]
    project_path: str
    project_name: str
    started_at: datetime
    ended_at: datetime
    turns: list[Turn]         # held in memory for synthesis; NOT persisted to the store
    metadata: SessionMetadata
    raw_source_path: str      # local path — synthesis agent re-reads this for content
    turn_offset: int = 0      # where turns[0] sits in the whole session: nonzero only for a one-day cut (`on_day`)

    @property
    def date(self) -> str:
        """The local day of the first turn. A label only: use `days()` or `on_day()` to ask which turns belong to a day."""
        return local_day(self.started_at)

    def days(self) -> list[str]:
        """Every local day with at least one turn, in order."""
        return list(dict.fromkeys(local_day(t.timestamp) for t in self.turns))

    def on_day(self, day: str) -> "NormalizedSession | None":
        """The session cut to the turns that happened on `day` (local time), or None if none did.
        A cut keeps the session id and the turn ids (`turn_offset`); its times, length and counts are
        those of that day's turns. A session that sits within one day is returned as it is."""
        inside = [i for i, t in enumerate(self.turns) if local_day(t.timestamp) == day]
        if not inside:
            return None
        if len(inside) == len(self.turns):
            return self
        turns = self.turns[inside[0]:inside[-1] + 1]
        return self.model_copy(update={
            "turns": turns,
            "turn_offset": self.turn_offset + inside[0],
            "started_at": turns[0].timestamp,
            "ended_at": turns[-1].timestamp,
            "metadata": compute_metadata(turns),
        })

    def models(self) -> list[str]:
        """The models the session used, in the order they first appear. Empty when the agent's files do not name one."""
        return list(dict.fromkeys(t.model for t in self.turns if t.model))

    def meta_doc(self) -> dict:
        """Storable dict: metadata signals only, no turns content."""
        return {
            "session_id": self.session_id,
            "source": self.source,
            "project_path": self.project_path,
            "project_name": self.project_name,
            "date": self.date,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "raw_source_path": self.raw_source_path,
            "metadata": self.metadata.model_dump(),
        }


def compute_metadata(turns: list[Turn]) -> SessionMetadata:
    """Objective session facts only. Qualitative friction signals (rephrases,
    hedges, clarifications) are the Observer LLM's job — it reads the turns."""
    if not turns:
        return SessionMetadata(
            total_turns=0, user_turns=0, assistant_turns=0,
            session_length_minutes=0.0,
        )

    user_turns = [t for t in turns if t.role == "user"]
    assistant_turns = [t for t in turns if t.role == "assistant"]

    duration = (turns[-1].timestamp - turns[0].timestamp).total_seconds() / 60

    return SessionMetadata(
        total_turns=len(turns),
        user_turns=len(user_turns),
        assistant_turns=len(assistant_turns),
        session_length_minutes=round(duration, 2),
    )


INTERRUPTION_MARKER = "[Request interrupted by user"
INTERRUPTION_TEXT = INTERRUPTION_MARKER + "]"  # what Claude Code writes; Pi and Codex turns are made to match


def interruption_turn(timestamp: datetime) -> Turn:
    """The user turn a connector adds where its agent recorded an interruption
    in some other way, so the one marker check finds it."""
    return Turn(role="user", content=INTERRUPTION_TEXT, timestamp=timestamp, user_text=INTERRUPTION_TEXT)


def skill_call_name(skill: str | None) -> str:
    """How a skill call is recorded in `Turn.tool_names`: "Skill:<skill name>"."""
    return f"Skill:{skill}" if skill else "Skill"


def tool_call_turn(names: list[str], timestamp: datetime, model: str | None = None,
                   effort: str | None = None) -> Turn:
    """A placeholder for an agent message that only called tools. `fold_tool_calls` moves its names onto a real turn."""
    return Turn(role="assistant", content="", timestamp=timestamp, has_tool_call=True, tool_names=names,
                model=model, effort=effort)


def fold_tool_calls(turns: list[Turn]) -> list[Turn]:
    """Drop the `tool_call_turn` placeholders (in time order) and give their tool names to the
    agent turn before them, or the first one after if none comes before. Agents write tool
    calls as messages of their own with no text; without this their names would be lost.
    A placeholder's model goes to that turn only if the turn has none."""
    out: list[Turn] = []
    held: list[str] = []
    held_model: tuple[str | None, str | None] = (None, None)
    for t in turns:
        if t.role == "assistant" and not t.content:
            prev = next((o for o in reversed(out) if o.role == "assistant"), None)
            if prev is None:
                held += t.tool_names
                held_model = held_model if held_model[0] else (t.model, t.effort)
            else:
                prev.tool_names = prev.tool_names + t.tool_names
                prev.has_tool_call = True
                if prev.model is None:
                    prev.model, prev.effort = t.model, t.effort
            continue
        if held and t.role == "assistant":
            t.tool_names = held + t.tool_names
            if t.model is None:
                t.model, t.effort = held_model
            t.has_tool_call = True
            held, held_model = [], (None, None)
        out.append(t)
    return out
# Harness-injected user messages (notifications, command wrappers) — not human turns.
HARNESS_RE = re.compile(r"^\s*(<(task-notification|command-name|local-command|system-reminder|bash-)|Caveat:)")


def truncate_content(content: str, max_chars: int = 2000) -> str:
    """Keep content under limit to avoid blowing the synthesis context window."""
    if len(content) <= max_chars:
        return content
    return content[:max_chars] + f"… [truncated {len(content) - max_chars} chars]"


def sessions_on_day(sessions: Iterable[NormalizedSession], day: str) -> list[NormalizedSession]:
    """Each session that has turns on `day` (local time), cut to those turns."""
    return [cut for s in sessions if (cut := s.on_day(day))]
