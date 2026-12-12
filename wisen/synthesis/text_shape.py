"""
The length of the text the Synthesizer wrote, measured in code and logged in the
trace (plan step 7). It only measures: a long sentence is not retried or cut.
The prompt asks for sentences of 25 words or fewer, paragraphs of 60 words or
fewer, and no semicolons (wisen/synthesis/prompt.py).

A word is a run of characters between spaces. A sentence ends at . ! or ?
followed by a space. A paragraph ends at a blank line.
"""
import re

from wisen.synthesis.schema import ReflectionDraft


def _texts(draft: ReflectionDraft) -> dict[str, str]:
    """Every free-text field of the draft, by its path. Quotes are the user's words, so they are left out."""
    out: dict[str, str] = {}
    if draft.aha:
        out["aha.title"], out["aha.detail"] = draft.aha.title, draft.aha.detail
    for i, f in enumerate(draft.frictions):
        out[f"frictions[{i}].title"], out[f"frictions[{i}].detail"] = f.title, f.detail
    for i, q in enumerate(draft.core_questions):
        out[f"core_questions[{i}].question"], out[f"core_questions[{i}].why_now"] = q.question, q.why_now
    out["user_mood.summary"], out["agent_mood.summary"] = draft.user_mood.summary, draft.agent_mood.summary
    for i, h in enumerate(draft.harness_proposals):
        out[f"harness_proposals[{i}].reason"] = h.reason
        for name in ("scope_reason", "change"):
            if getattr(h, name):
                out[f"harness_proposals[{i}].{name}"] = getattr(h, name)
    return out


def measure(draft: ReflectionDraft) -> dict:
    """Per field: the words of the longest sentence, the words of the longest paragraph, the semicolons."""
    fields = {}
    for path, text in _texts(draft).items():
        sentences = [s for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
        paragraphs = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
        fields[path] = {
            "longest_sentence_words": max((len(s.split()) for s in sentences), default=0),
            "longest_paragraph_words": max((len(p.split()) for p in paragraphs), default=0),
            "semicolons": text.count(";"),
        }
    return {
        "fields": fields,
        "sentences_over_25_words": sum(f["longest_sentence_words"] > 25 for f in fields.values()),
        "paragraphs_over_60_words": sum(f["longest_paragraph_words"] > 60 for f in fields.values()),
        "semicolons": sum(f["semicolons"] for f in fields.values()),
    }
