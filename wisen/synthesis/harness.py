"""
The check of the Synthesizer's `harness_proposals` (plan step 9), and what becomes of the items that pass.

The model writes one item for each friction of the day, one for each core question, and one for each key
moment that holds a rule or a root cause (wisen/synthesis/schema.py). Code checks the set and each item, completely (Rule 2 of the
harness design). An item that fails is dropped, counted by reason in the trace, and the Reflection still
saves. No day count is made here: what a friction cost, and whether it recurs, is the judgment of the model,
stated in `reason`.

  every item        `about` is the title of a friction of the day, the text of a core question of the day, or
                    words from a key moment of the day. An item about nothing real is dropped
                    (`about_not_found`).
  coverage          every friction that is not resolved has an item. A friction with no item is counted in
                    the trace (`frictions_without_item`). The Reflection saves: the count is the signal.
                    It counts the silence of the model. An item that a later check drops still answered its
                    friction, and `dropped_by_reason` has it. The friction checks run first
                    (wisen/synthesis/evidence.py), so an item about a friction that failed them is dropped too.
                    Every core question has an item in the same way (`core_questions_without_item`).

  all "yes" items   the shape is complete for its target, and it has evidence: each quote is in a
                    quote of the day it names. For today, that is a key moment of the Observer or
                    a quote of the Reflection draft. For a past day, a quote of that day's stored
                    Reflection.
  target "file"     the edit passes the Gardener's draft check (wisen/gardener/drafts.py): the target is
                    on the allow-list, `old_text` appears once, no secret, email address or absolute
                    path, not the same change as before, and no other open proposal for the file.
                    The item becomes a `Draft`, and later a proposal (wisen/gardener/loop.py).
  target owner or   no file and no branch. The item stays in the Reflection. The dashboard shows it, and
  model             `yesterday_changes` follows it up the next night.

An item with needs_change false is kept as it is: "no change" is an answer, and its reason is the record.

The exact edit lives in the proposal's diff, once (Rule 1). The kept item of a file change has no
`old_text` and no `new_text`.
"""
import asyncio
from collections import Counter

from pydantic import BaseModel

from wisen.gardener.drafts import Draft, DraftRefused, draft_edit
from wisen.gardener.targets import LocalFiles, SnapshotFiles
from wisen.reflection_tools import _leaves
from wisen.synthesis.evidence import even_out, quote_in_text
from wisen.synthesis.schema import (
    HarnessProposal,
    KeyMoment,
    Reflection,
    ReflectionDraft,
)

MAX_EVIDENCE = 5   # quotes kept for one item; the prompt asks for one to three

class Synthesis(BaseModel):
    """What the Synthesizer step returns: the Reflection, and the checked file edits that
    become proposals. The drafts are not part of the Reflection."""
    reflection: Reflection
    drafts: list[Draft]


class Checked(BaseModel):
    kept: list[HarnessProposal]
    drafts: list[Draft]
    counts: dict


def _quotes(value, prefix: str = "") -> list[str]:
    """The text of every `quote` field inside a Reflection or a part of it."""
    return [text for path, text in _leaves(value, prefix) if path.endswith(".quote") and text]


def _shape_problem(item: HarnessProposal) -> str | None:
    """The reason the item is not complete for its target, or None."""
    if item.target is None:
        return "bad_shape"
    if item.target == "file":
        if not (item.target_file and item.scope_reason and item.new_text):
            return "bad_shape"
    elif not item.change:
        return "bad_shape"
    return None if item.evidence else "no_evidence"


def _normalized(item: HarnessProposal) -> HarnessProposal:
    """The item without the fields its target does not use, and with at most MAX_EVIDENCE quotes."""
    if not item.needs_change:
        return HarnessProposal(about=item.about, needs_change=False, reason=item.reason)
    item = item.model_copy(update={"evidence": item.evidence[:MAX_EVIDENCE]})
    if item.target == "file":
        return item.model_copy(update={"change": None})
    return item.model_copy(update={"target_file": None, "scope_reason": None, "old_text": None, "new_text": None})


async def check(draft: ReflectionDraft, key_moments: list[KeyMoment], store, files: LocalFiles | SnapshotFiles,
                date: str, chains: dict[str, str]) -> Checked:
    """Check every item of `draft.harness_proposals`. `store` gives the past Reflections that evidence
    may quote and the proposals made before. `files` is where the edit is drafted. `chains` is the chain
    of each of today's frictions by title (wisen/synthesis/evidence.py `chain_frictions`): the chain of the
    friction that an item names goes into the draft, so the proposal records it when it is made."""
    from wisen.gardener import (
        loop,  # loop imports the replay runner; the checks need it only here
    )

    today = [m.quote for m in key_moments] + _quotes(draft.model_dump(exclude={"harness_proposals"}))
    past: dict[str, list[str]] = {}
    for day in {e.date for h in draft.harness_proposals if h.needs_change for e in h.evidence if e.date < date}:
        doc = await store.get_reflection(day)
        past[day] = _quotes(doc) if doc else []
    open_targets = await asyncio.to_thread(loop.open_targets, store)
    proposed = await asyncio.to_thread(loop.proposed_changes, store)

    by_title = {even_out(title): chain_id for title, chain_id in chains.items()}   # whitespace and case evened out
    titles = {even_out(f.title) for f in draft.frictions}
    open_titles = {even_out(f.title) for f in draft.frictions if f.status != "resolved"}
    questions = {even_out(q.question) for q in draft.core_questions}
    moments = [m.quote for m in key_moments]
    answered: set[str] = set()
    answered_questions: set[str] = set()
    kept, drafts, dropped, dropped_chain = [], [], Counter(), 0
    for item in draft.harness_proposals:
        item = _normalized(item)
        if even_out(item.about) in titles:
            answered.add(even_out(item.about))
        elif even_out(item.about) in questions:
            answered_questions.add(even_out(item.about))
        elif not any(quote_in_text(item.about, q) for q in moments):
            dropped["about_not_found"] += 1
            continue
        if not item.needs_change:
            kept.append(item)
            continue
        if code := _shape_problem(item):
            dropped[code] += 1
            continue
        pool = {e.date: (today if e.date == date else past.get(e.date, [])) for e in item.evidence}
        if not all(any(quote_in_text(e.quote, q) for q in pool[e.date]) for e in item.evidence):
            dropped["evidence_not_found"] += 1
            continue
        if item.target == "file":
            try:
                made = draft_edit(files, open_targets, proposed, item.target_file, item.old_text or "",
                                  item.new_text, f"{item.reason} {item.scope_reason}",
                                  [f"{e.date}: {e.quote}" for e in item.evidence])
            except DraftRefused as e:
                dropped[e.code] += 1
                continue
            made.chain_id = by_title.get(even_out(item.about))
            if made.chain_id is None:
                dropped_chain += 1   # the item is about a key moment or a core question: no chain to watch
            drafts.append(made)
            item = item.model_copy(update={"old_text": None, "new_text": None})
        kept.append(item)
    counts = {
        "considered": len(draft.harness_proposals),
        "frictions_without_item": len(open_titles - answered),
        "core_questions_without_item": len(questions - answered_questions),
        "no_change": sum(not h.needs_change for h in kept),
        "kept": {t: sum(h.needs_change and h.target == t for h in kept) for t in ("file", "owner", "model")},
        "dropped": sum(dropped.values()),
        "dropped_by_reason": dict(dropped),
        "file_items_without_chain": dropped_chain,
    }
    return Checked(kept=kept, drafts=drafts, counts=counts)
