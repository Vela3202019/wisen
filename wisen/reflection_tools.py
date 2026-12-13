"""
The reflection-reading tools, one implementation for every agent that reads past
Reflections: the Synthesizer (wisen/synthesis/history_tools.py) and the chat agent
(wisen/chat/agent.py). Three tools over the `reflections` table of the store.

What each tool returns, and where it comes from. Every value was written by the
Synthesizer on a past night and saved by `agent.save_reflection`; the tools only
read and format it, no model is involved:

  list_past_reflections(before_date, limit)
      one line per past day, newest first: date, alignment score and label, the
      two mood labels, the aha title, the friction titles with their status and
      friction_id, the core questions (cut to QUESTION_CHARS), topics
  search_past_reflections(text)
      one line per field that contains `text`, newest first, up to HIT_CAP:
      date, field path, a snippet around the match
  read_past_reflection(date, fields)
      the named fields of one day's Reflection, as JSON

The one difference between agents is the date limit, `before`: the Synthesizer
gets the day it reflects on, and reads only days before it, so re-running an old
day never shows it its own future. Chat gets None and reads every day, the latest
included. A day that lacks a field returns the field's default, which is empty.
Stored Reflections of the old shape were converted once (wisen/synthesis/legacy.py),
so every day has the same fields.
"""
import json
import re
from datetime import date as Date

from wisen.synthesis.schema import Reflection

HIT_CAP = 20
LIST_CAP = 60
SNIPPET_CHARS = 200
QUESTION_CHARS = 120
# Every Reflection field but the date, which is the key. Fields an old document
# still holds but the model dropped are not in it, so they cannot be read.
READABLE_FIELDS = [name for name in Reflection.model_fields if name != "date"]
TOOL_NAMES = ("list_past_reflections", "search_past_reflections", "read_past_reflection")


class ToolError(Exception):
    """A bad tool call, answered to the model as text so it can fix the call."""


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _cut(text: str, limit: int) -> str:
    text = _flat(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _leaves(value, path: str):
    """(path, text) of every string inside a field value."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _leaves(v, f"{path}[{i}]")


def _day_line(d: dict) -> str:
    frictions = " / ".join(f"{f['title']} ({f['status']}, {f.get('friction_id')})"
                           for f in d.get("frictions") or []) or "none"
    questions = " / ".join(_cut(q["question"], QUESTION_CHARS) for q in d.get("core_questions") or []) or "none"
    return (f"{d['date']} {d.get('alignment_score')} {d.get('alignment_label')} | "
            f"moods: you {(d.get('user_mood') or {}).get('label')}, agent {(d.get('agent_mood') or {}).get('label')} | "
            f"aha: {(d.get('aha') or {}).get('title', 'none')} | frictions: {frictions} | "
            f"core questions: {questions} | "
            f"topics: {', '.join(n['topic'] for n in d.get('topics') or [])}")


class ReflectionTools:
    """The three tools over one store. `before` is the date limit: only days
    strictly before it are readable; None means every day."""

    def __init__(self, store, before: str | None = None):
        self.store = store
        self.before = before
        self.days_read: set[str] = set()   # days opened with read_past_reflection

    def _day(self, value, name: str) -> str:
        try:
            return Date.fromisoformat(str(value)).isoformat()
        except ValueError:
            raise ToolError(f"{name} must be a date as YYYY-MM-DD, not {value!r}") from None

    # ── list_past_reflections ──

    async def list_past_reflections(self, before_date: str | None, limit: int) -> str:
        before = self.before
        if before_date is not None:
            asked = self._day(before_date, "before_date")
            before = asked if before is None else min(asked, before)
        if not isinstance(limit, int) or not 1 <= limit <= LIST_CAP:
            raise ToolError(f"limit must be a whole number from 1 to {LIST_CAP}")
        docs = await self.store.list_reflections(limit=limit, before=before)
        lines = [_day_line(d) for d in docs]
        return "\n".join(lines) or (f"no reflection before {before}" if before else "no reflection")

    # ── search_past_reflections ──

    async def search_past_reflections(self, text: str) -> str:
        if not text or not text.strip():
            raise ToolError("text is empty")
        needle = text.strip().lower()
        hits = []
        for d in await self.store.list_reflections(before=self.before):
            for name in READABLE_FIELDS:
                for path, value in _leaves(d.get(name), name):
                    if (at := value.lower().find(needle)) >= 0:
                        hits.append((d["date"], path, value, at))
                        break                      # one hit per field
        lines = []
        for day, path, value, at in hits[:HIT_CAP]:
            pad = max(0, (SNIPPET_CHARS - len(needle)) // 2)
            lo, hi = max(0, at - pad), min(len(value), at + len(needle) + pad)
            lines.append(f"{day} {path}: " + ("…" if lo else "") + _flat(value[lo:hi]) + ("…" if hi < len(value) else ""))
        if len(hits) > HIT_CAP:
            lines.append(f"{len(hits) - HIT_CAP} more, narrow the text")
        return "\n".join(lines) or "no match"

    # ── read_past_reflection ──

    async def read_past_reflection(self, date: str, fields: list[str]) -> str:
        day = self._day(date, "date")
        if self.before is not None and day >= self.before:
            raise ToolError(f"date must be before {self.before}")
        if not isinstance(fields, list) or not fields:
            raise ToolError("fields must be a list of field names")
        if bad := [f for f in fields if f not in READABLE_FIELDS]:
            raise ToolError(f"unknown fields {bad}; fields are {', '.join(READABLE_FIELDS)}")
        doc = await self.store.get_reflection(day)
        if doc is None:
            raise ToolError(f"no reflection for {day}; list_past_reflections shows the days that have one")
        self.days_read.add(day)
        out = {"date": day}
        for name in fields:
            if name in doc:
                out[name] = doc[name]
            else:                                   # a field the day lacks: its default (empty)
                info = Reflection.model_fields[name]
                out[name] = None if info.is_required() else info.get_default(call_default_factory=True)
        return json.dumps(out, ensure_ascii=False, indent=1)

    # ── dispatch ──

    async def dispatch(self, name: str, a: dict) -> str:
        """Run one tool by name; a bad call comes back as "error: ..." text."""
        try:
            if name == "list_past_reflections":
                return await self.list_past_reflections(a.get("before_date"), a.get("limit"))
            if name == "search_past_reflections":
                return await self.search_past_reflections(a.get("text", ""))
            if name == "read_past_reflection":
                return await self.read_past_reflection(a.get("date"), a.get("fields"))
            raise ToolError(f"unknown tool {name}")
        except ToolError as e:
            return f"error: {e}"


def tool_specs(limited: bool) -> dict:
    """name → (description, JSON schema), for every runner. `limited` is whether
    the agent has a date limit: the descriptions say so, or say nothing."""
    cap = " Only days before the day you reflect on." if limited else ""
    return {
        "list_past_reflections": (
            ("One line per past day, newest first. Each line holds: date, alignment score and label, "
             "the two mood labels, aha title, friction titles with status and friction_id, core questions, topics." + cap), {
                "type": "object", "properties": {
                    "before_date": {"type": "string", "description":
                                    "YYYY-MM-DD: only days strictly earlier" + ("" if limited else "; leave out for the latest days")},
                    "limit": {"type": "integer", "description": f"how many days, 1 to {LIST_CAP}"}},
                "required": ["before_date", "limit"] if limited else ["limit"]}),
        "search_past_reflections": (
            ("The past days whose Reflection text contains the text (case-insensitive, not a regex). One line per "
             f"matching field, newest first, up to {HIT_CAP}: date, field, a snippet." + cap), {
                "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}),
        "read_past_reflection": (
            ("The named fields of one past day's Reflection, as JSON. A field that the day lacks comes back "
             "empty."), {
                "type": "object", "properties": {
                    "date": {"type": "string", "description": "YYYY-MM-DD" + (", before the day you reflect on" if limited else "")},
                    "fields": {"type": "array", "items": {"type": "string", "enum": READABLE_FIELDS}}},
                "required": ["date", "fields"]}),
    }
