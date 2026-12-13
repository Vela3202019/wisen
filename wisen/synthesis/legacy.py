"""
The one-time conversion of a stored Reflection from the old shape to the new one
(wisen/synthesis/schema.py), run by a store migration (wisen/store.py), so every
reader sees one shape.

What maps, and from where. All of it is copied by code; no model is involved:

  aha                  insight (title is its first 8 words, detail is all of it)
  frictions            friction_points: kind, title and detail from `type` and `description`,
                       quote from `evidence`. status comes from the friction_delta with the same
                       description (persisting is now recurring); with no such delta it is `new`
  core_questions       your_question: one item, first seen on the day of the document, status new
  yesterday_changes    acted_on_recommendations (happened) and ignored_recommendations (not)
  user_mood            your_mood (quote from `evidence`)
  agent_mood           agent_mood (quote from `evidence`)
  topics               mind_map_nodes
  alignment_label      the score bands of schema.BANDS
  harness_proposals    recommendations (second conversion, plan step 9): each one becomes one item with
                       needs_change true, target owner, `change` from `action`, `reason` from `reason`.
                       A recommendation never named an exact edit of a file, so it cannot be a file item,
                       and it named no model change. Its old target (claude-md, agents-md, mcp-config,
                       prompt-style, workflow) is counted in the stats and then dropped.

A fourth stage renames the field `friction` of every harness proposal to `about`, because an item may now
start from a key moment. The value is copied as it is.

What has no source stays empty. On every converted proposal `about` is "" and `evidence` is []
(a recommendation named no friction and quoted nothing; nothing is invented). `evidence_turn_id` is ""
on every converted item (an id is never invented for an old day), `recurring_days` is empty,
`why_now` is "". Plan step 13 gives every friction without one an id and a chain of its own
(`friction_id` is `<date>-f<position>`, `chain_id` the same, no link to another friction). A friction_delta that matches no friction_point is left out, and so are `tldr`,
`synthesis_context` and the fields dropped before (mind_map_edges, agent_question, config_diffs,
model_usage, seven_day_pattern). The date is unchanged.
"""
from collections import Counter

from wisen.synthesis.schema import label_for_score

REMOVED = (
    "tldr", "synthesis_context", "insight", "your_question", "friction_points", "friction_deltas",
    "acted_on_recommendations", "ignored_recommendations", "mind_map_nodes", "your_mood",
    "mind_map_edges", "agent_question", "config_diffs", "model_usage", "seven_day_pattern",
)
TITLE_WORDS = 8


def _title(text: str) -> str:
    words = text.split()
    return " ".join(words[:TITLE_WORDS]) + ("…" if len(words) > TITLE_WORDS else "")


def _mood(old: dict) -> dict:
    return {"label": old.get("label"), "summary": old.get("summary", ""),
            "quote": old.get("evidence", ""), "evidence_turn_id": ""}


def is_old(doc: dict) -> bool:
    return (any(key in doc for key in REMOVED) or "recommendations" in doc
            or any(not f.get("friction_id") for f in doc.get("frictions") or [])
            or any("friction" in h for h in doc.get("harness_proposals") or []))


def convert(doc: dict, stats: Counter | None = None) -> dict:
    """The document in the new shape. A document already in it is returned as it is."""
    if not is_old(doc):
        return doc
    stats = Counter() if stats is None else stats
    out = _fields(doc, stats) if any(key in doc for key in REMOVED) else dict(doc)
    if "recommendations" in out:
        out["harness_proposals"] = _proposals(out.pop("recommendations") or [], stats)
    if any(not f.get("friction_id") for f in out.get("frictions") or []):
        out["frictions"] = _chain_ids(out, stats)
    if any("friction" in h for h in out.get("harness_proposals") or []):
        out["harness_proposals"] = _about(out["harness_proposals"], stats)
    stats["docs"] += 1
    return out


def _chain_ids(doc: dict, stats: Counter) -> list[dict]:
    """Plan step 13: every friction gets an id, `<date>-f<position>`, and starts its own chain. An old
    friction was never linked to another, and a link is never invented for it."""
    frictions = []
    for position, f in enumerate(doc["frictions"], 1):
        friction_id = f.get("friction_id") or f"{doc['date']}-f{position}"
        frictions.append({**f, "friction_id": friction_id, "chain_id": f.get("chain_id") or friction_id,
                          "continues_friction_id": f.get("continues_friction_id", ""),
                          "continues_friction_quote": f.get("continues_friction_quote", "")})
        stats["friction_ids"] += 1
    return frictions


def _about(items: list[dict], stats: Counter) -> list[dict]:
    """The item field `friction` is now `about`: a friction title or a key-moment quote. The value is unchanged."""
    stats["harness_proposals_about"] += len(items)
    return [{("about" if key == "friction" else key): value for key, value in h.items()} for h in items]


def _proposals(recommendations: list[dict], stats: Counter) -> list[dict]:
    """One owner item for each recommendation that has an action."""
    items = []
    for r in recommendations:
        stats[f"recommendation_{r.get('target')}"] += 1
        if not (r.get("action") or "").strip():
            stats["recommendations_left_out"] += 1
            continue
        items.append({"about": "", "needs_change": True, "reason": r.get("reason", ""), "target": "owner",
                      "change": r["action"], "evidence": []})
    stats["harness_proposals"] += len(items)
    return items


def _fields(doc: dict, stats: Counter) -> dict:
    """The conversion of plan step 7: the fields that were renamed, merged or removed."""
    out = {k: v for k, v in doc.items() if k not in REMOVED}

    if insight := (doc.get("insight") or "").strip():
        out["aha"] = {"title": _title(insight), "detail": insight, "quote": "", "evidence_turn_id": ""}
        stats["aha"] += 1
    else:
        out["aha"] = None

    deltas = {d.get("description", "").strip().casefold(): d.get("status")
              for d in doc.get("friction_deltas") or []}
    frictions = []
    for point in doc.get("friction_points") or []:
        text = point.get("description", "")
        status = deltas.get(text.strip().casefold())
        stats["status_from_delta" if status else "status_new_no_delta"] += 1
        frictions.append({
            "kind": point.get("type"), "title": _title(text), "detail": text,
            "quote": point.get("evidence", ""), "evidence_turn_id": "",
            "status": "recurring" if status == "persisting" else status or "new", "recurring_days": [],
        })
    out["frictions"] = frictions
    stats["frictions"] += len(frictions)
    stats["deltas_left_out"] += len(deltas) - sum(
        1 for f in frictions if f["detail"].strip().casefold() in deltas)

    question = doc.get("your_question") or {}
    out["core_questions"] = [{
        "question": question["question"], "why_now": "", "first_seen": doc["date"], "status": "new",
        "quote": question.get("evidence", ""), "evidence_turn_id": "",
    }] if question.get("question") else []
    stats["core_questions"] += len(out["core_questions"])

    out["yesterday_changes"] = (
        [{"change": c, "happened": True} for c in doc.get("acted_on_recommendations") or []]
        + [{"change": c, "happened": False} for c in doc.get("ignored_recommendations") or []])
    stats["yesterday_changes"] += len(out["yesterday_changes"])

    if "your_mood" in doc:
        out["user_mood"] = _mood(doc["your_mood"])
    if "agent_mood" in doc:
        out["agent_mood"] = _mood(doc["agent_mood"])

    out["topics"] = [{"topic": n["topic"], "weight": n["weight"], "is_new": n["is_new"]}
                     for n in doc.get("mind_map_nodes") or []]
    stats["topics"] += len(out["topics"])

    if isinstance(doc.get("alignment_score"), int | float):
        out["alignment_label"] = label_for_score(doc["alignment_score"])
    return out
