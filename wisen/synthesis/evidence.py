"""
The evidence check on the Observer's key moments.

A key moment names a turn (`turn_id`) and quotes it. Code keeps the moment only
if the Observer was shown that turn, and the quote is in the turn's text. The
turns are in memory only while the Observer runs, so the check runs in the
Observer step. The model can lose or invent ids when its context is long or
compacted; the record must not hold an address that leads nowhere.

Two checks, both complete (Rule 2): an id is in a set, and a string is in a text.
Whether the quote supports the claim is a meaning check and is not made here.

The Reflection gets the same check one step later (`keep_verified_reflection`):
every evidence field names one of today's key moments and quotes it.

Two more checks, both complete, belong to the after-merge checks (plan step 13):

  keep_verified_watched   a watched situation names a rule that the Observer was given to watch, a turn it
                          was shown, and a quote that is in that turn.
  chain_frictions         a friction that says it continues an earlier friction names an id that a past
                          Reflection holds, and quotes that earlier friction. The link is the model's
                          judgment of meaning. Code never links two frictions by words, and never invents a
                          link: a link that fails the check is removed, and the friction starts its own chain.
"""
import re

from wisen.ingestion.pipeline import IngestResult
from wisen.synthesis import agent as full_agent
from wisen.synthesis import facts
from wisen.synthesis.schema import (
    CoreQuestion,
    DayObservation,
    Friction,
    KeyMoment,
    ReflectionDraft,
    StoredFriction,
)

MAX_CORE_QUESTIONS = 2

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})
_ID_MARKER = re.compile(r"\[user-turn-id (\w+)\]")


def even_out(text: str) -> str:
    """Whitespace, curly quotes and letter case evened out."""
    return re.sub(r"\s+", " ", text.translate(_QUOTES)).strip().casefold()


def quote_in_text(quote: str, text: str) -> bool:
    """Is `quote` in `text`? A `…` in the quote skips text: each part between
    them must be found, in order."""
    parts = [even_out(p) for p in quote.split("…")]
    parts = [p for p in parts if p]
    if not parts:
        return False
    text = even_out(text)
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


def keep_verified_watched(observation: DayObservation, texts: dict[str, str], shown: set[str],
                          watch_ids: set[str]) -> int:
    """Drop the watched situations whose watch_id was not in the list given to the Observer, whose turn was
    not shown to it, or whose quote is not in that turn. A turn counts once for one check. Returns how many
    were dropped."""
    kept, seen = [], set()
    for w in observation.watched_situations:
        key = (w.watch_id, w.turn_id)
        if (key not in seen and w.watch_id in watch_ids and w.turn_id in shown and w.turn_id in texts
                and quote_in_text(w.quote, texts[w.turn_id])):
            kept.append(w)
            seen.add(key)
    dropped = len(observation.watched_situations) - len(kept)
    observation.watched_situations = kept
    return dropped


def _supported(item, moments: list[KeyMoment]) -> bool:
    """Is the item's id one of the key moments, and its quote in that moment's quote?"""
    return any(m.turn_id == item.evidence_turn_id and quote_in_text(item.quote, m.quote) for m in moments)


def keep_verified_reflection(draft: ReflectionDraft, moments: list[KeyMoment]) -> dict:
    """Check the evidence of every evidence field of the draft against today's key moments.
    A friction or a core question that fails is dropped, except a resolved friction: the problem
    did not happen today, so there may be no today moment to quote. It is kept and loses its quote
    and id. The aha and the two moods keep their text and lose their quote and id. Core questions
    past the cap are dropped. Returns the counts, for the trace."""
    frictions, resolved_without_evidence = [], 0
    for f in draft.frictions:
        if _supported(f, moments):
            frictions.append(f)
        elif f.status == "resolved":
            f.quote = f.evidence_turn_id = ""
            frictions.append(f)
            resolved_without_evidence += 1
    questions = [q for q in draft.core_questions if _supported(q, moments)]
    counts = {
        "frictions_dropped": len(draft.frictions) - len(frictions),
        "core_questions_dropped": len(draft.core_questions) - len(questions),
        "resolved_frictions_kept_without_evidence": resolved_without_evidence,
        "evidence_removed": [],
    }
    draft.frictions = frictions
    over: list[CoreQuestion] = questions[MAX_CORE_QUESTIONS:]
    draft.core_questions = questions[:MAX_CORE_QUESTIONS]
    counts["core_questions_over_cap"] = len(over)
    for name in ("aha", "user_mood", "agent_mood"):
        item = getattr(draft, name)
        if item is not None and not _supported(item, moments):
            item.quote = item.evidence_turn_id = ""
            counts["evidence_removed"].append(name)
    counts["frictions_kept"] = len(draft.frictions)
    counts["core_questions_kept"] = len(draft.core_questions)
    return counts


def _earlier_text(friction: dict) -> list[str]:
    return [friction.get(k) or "" for k in ("title", "detail", "quote")]


async def chain_frictions(frictions: list[Friction], store, date: str) -> tuple[list[StoredFriction], dict]:
    """Give each friction its id, `<date>-f<position>`, and its chain.

    A friction that names an earlier friction joins that friction's chain when the earlier id is in a
    Reflection before `date` and the quote is in that earlier friction's title, detail or quote. Otherwise
    its link is removed and it starts its own chain. A valid link on a friction of status new makes the status
    recurring: an earlier friction exists. Returns the stored frictions and the counts, for the trace."""
    earlier = {f["friction_id"]: f
               for doc in await store.list_reflections(before=date)
               for f in doc.get("frictions") or [] if f.get("friction_id")}
    out, linked, removed = [], 0, 0
    for position, f in enumerate(frictions, 1):
        friction_id = f"{date}-f{position}"
        update = {"friction_id": friction_id, "chain_id": friction_id}
        if f.continues_friction_id.strip():
            found = earlier.get(f.continues_friction_id.strip())
            if found and any(quote_in_text(f.continues_friction_quote, t) for t in _earlier_text(found)):
                update.update(chain_id=found["chain_id"], continues_friction_id=found["friction_id"],
                              status="recurring" if f.status == "new" else f.status)
                linked += 1
            else:
                update.update(continues_friction_id="", continues_friction_quote="")
                removed += 1
        else:
            update["continues_friction_quote"] = ""
        out.append(StoredFriction(**{**f.model_dump(), **update}))
    return out, {"links_kept": linked, "links_removed": removed,
                 "chains_started": len(out) - linked}
