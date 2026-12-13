"""
After a rule merges: deterministic checks only (plan step 13). No model job runs for a merged rule. Code reads
what the nightly run already wrote.

What the nightly run writes, and who writes it:

  friction chains       the Synthesizer links a friction to an earlier one by meaning; code checks the link
                        (wisen/synthesis/evidence.py `chain_frictions`). Each file proposal records the chain
                        of the friction it was made from (payload `chain_id`, wisen/synthesis/harness.py).
  watched situations    the Observer is given the merged rules to watch, each with the yes or no behavior check
                        that its replay locked (wisen/replay/tools.py `lock_behavior_check`). When the situation
                        comes up in a session it records the turn and its yes or no answer; code checks the turn
                        and the quote, and decides right or wrong from the check's `pass_answer`, which the
                        Observer never sees (wisen/synthesis/evidence.py `keep_verified_watched`).

  watched_rules        the watch list: one item for each locked check of a merged rule (the Observer's input)
"""
import json
import textwrap
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime

from wisen.gardener.drafts import change_lines
from wisen.store import SqliteStore

# The states of a proposal after its branch reached the default branch. `measuring`, `kept` and
# `revert_proposed` belong to the two-week field check that step 13 removed: no new proposal reaches them,
# and an old one keeps its state, so a rule in any of them is still watched.
MERGED_STATES = ("merged", "measuring", "kept", "revert_proposed")
RULE_CHARS = 600
WHY_CHARS = 300


@dataclass(frozen=True)
class Watch:
    """One yes or no check of a merged rule, as the Observer sees it, plus the answer that is right."""
    watch_id: str        # <first 8 characters of the proposal id>-<case id>: the Observer copies it back
    proposal_id: str
    target: str
    merged_on: str       # local date of the merge
    rule: str            # the lines that the proposal added and removed
    why: str             # the rationale of the proposal
    question: str        # the check that the replay agent locked
    pass_answer: str     # "yes" or "no": never shown to the Observer


def _rows(store: SqliteStore, sql: str, *params) -> list:
    with closing(store._connect()) as conn:
        return conn.execute(sql, (store.user_id, *params)).fetchall()


def merge_day(merged_at: str) -> str:
    """The local date of a merge time as the store keeps it (UTC): the nightly runs use local dates."""
    return datetime.fromisoformat(merged_at).astimezone().date().isoformat()


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def watched_rules(store: SqliteStore, day: str) -> list[Watch]:
    """The checks to watch on `day`: one for each targeted case of a merged rule's replay that has a locked
    check, for a rule merged before `day`. A rule whose replay locked no check is not watched: the card says so.
    A clean-cohort check is not the situation of the rule (it guards other work), so it is not watched."""
    rows = _rows(store, f"""
        SELECT p.id, p.target, p.payload, g.merged_at, r.report
        FROM proposals p
        JOIN proposal_git g ON g.proposal_id = p.id
        JOIN proposal_replays r ON r.proposal_id = p.id
        WHERE p.user_id = ? AND p.state IN ({', '.join('?' * len(MERGED_STATES))}) AND g.merged_at IS NOT NULL
        ORDER BY g.merged_at, p.id""", *MERGED_STATES)
    out = []
    for row in rows:
        merged_on = merge_day(row["merged_at"])
        if merged_on >= day:
            continue
        payload = json.loads(row["payload"])
        for case in json.loads(row["report"]).get("cases") or []:
            check = case.get("check")
            if case.get("cohort") == "targeted" and check:
                out.append(Watch(
                    watch_id=f"{row['id'][:8]}-{case['case_id']}", proposal_id=row["id"], target=row["target"],
                    merged_on=merged_on, rule=_clip(change_lines(payload.get("diff", "")), RULE_CHARS),
                    why=_clip(payload.get("rationale", ""), WHY_CHARS), question=check["question"],
                    pass_answer=check["pass_answer"]))
    return out


def format_watched(watches: list[Watch]) -> str:
    """The watch list as the Observer reads it, in the full-mode prompt and from the search tool. It holds the
    rule, why it was made and the check. It never holds the pass answer."""
    if not watches:
        return "No merged rule is on the watch list. Record no watched situation."
    blocks = []
    for w in watches:
        blocks.append("\n".join([
            f"watch_id: {w.watch_id}",
            f"  rule, in {w.target}, merged {w.merged_on}: {w.rule}",
            f"  why: {w.why}",
            f"  check: {w.question}"]))
    return textwrap.dedent("""\
        Each item is one yes or no check of a merged rule. Record an item only when its situation came up
        today.""") + "\n\n" + "\n\n".join(blocks)
