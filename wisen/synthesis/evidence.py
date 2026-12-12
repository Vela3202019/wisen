"""
The evidence check on the Observer's key moments.

A key moment names a turn (`turn_id`) and quotes it. Code keeps the moment only
if the Observer was shown that turn, and the quote is in the turn's text. The
turns are in memory only while the Observer runs, so the check runs in the
Observer step. The model can lose or invent ids when its context is long or
compacted; the record must not hold an address that leads nowhere.

Two checks, both complete (Rule 2): an id is in a set, and a string is in a text.
Whether the quote supports the claim is a meaning check and is not made here.
"""
import re

from wisen.ingestion.pipeline import IngestResult
from wisen.synthesis import agent as full_agent
from wisen.synthesis import facts
from wisen.synthesis.schema import DayObservation

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})
_ID_MARKER = re.compile(r"\[user-turn-id (\w+)\]")


def _even(text: str) -> str:
    """Whitespace, curly quotes and letter case evened out."""
    return re.sub(r"\s+", " ", text.translate(_QUOTES)).strip().casefold()


def quote_in_text(quote: str, text: str) -> bool:
    """Is `quote` in `text`? A `…` in the quote skips text: each part between
    them must be found, in order."""
    parts = [_even(p) for p in quote.split("…")]
    parts = [p for p in parts if p]
    if not parts:
        return False
    text = _even(text)
    at = 0
    for part in parts:
        found = text.find(part, at)
        if found < 0:
            return False
        at = found + len(part)
    return True


def turn_texts(result: IngestResult, date: str) -> dict[str, str]:
    """The text of every turn of the day's sessions, by turn id."""
    return {full_agent.turn_id(s, i): t.content
            for s in facts.day_sessions(result, date).values() for i, t in enumerate(s.turns)}


def shown_ids(prompt: str) -> set[str]:
    """The turn ids a full-mode Observer prompt shows."""
    return set(_ID_MARKER.findall(prompt))


def keep_verified(observation: DayObservation, texts: dict[str, str], shown: set[str]) -> int:
    """Drop the key moments whose turn was not shown to the Observer, or whose
    quote is not in that turn. Returns how many were dropped."""
    kept = [m for m in observation.key_moments
            if m.turn_id in shown and m.turn_id in texts and quote_in_text(m.quote, texts[m.turn_id])]
    dropped = len(observation.key_moments) - len(kept)
    observation.key_moments = kept
    return dropped
