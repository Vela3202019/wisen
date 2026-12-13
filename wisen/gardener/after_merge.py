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
  status               the three checks for one merged rule, from the store:
                         1. a friction of the rule's chain showed up after the merge: the rule failed at least once
                         2. a later proposal was made for the same chain: the loop reacted
                         3. the watched situations since the merge: how many came up, right and wrong
  card                 the text of the card for a status. "No linked friction" with no watched situation is
                       "not enough data", never "fixed". Until a situation has come up ENOUGH times the card
                       says "not enough data yet". There is no fixed period.

The general metrics of the old two-week field check stay only as an alarm: when corrections per 100 turns rose
clearly since the merge, the card says so. It is not a verdict, and nothing is reverted by code.
"""
import json
import statistics
import textwrap
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from wisen.gardener.drafts import change_lines
from wisen.store import SqliteStore

# The states of a proposal after its branch reached the default branch. `measuring`, `kept` and
# `revert_proposed` belong to the two-week field check that step 13 removed: no new proposal reaches them,
# and an old one keeps its state, so a rule in any of them is still watched.
MERGED_STATES = ("merged", "measuring", "kept", "revert_proposed")
ENOUGH = 5            # times a situation must come up before the card shows right and wrong
ALARM_RISE = 0.25     # corrections per 100 turns up by more than this, medians of 7 days, is "clearly"
ALARM_DAYS = 28       # the alarm is for a rule that merged this recently: later, other changes explain a trend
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


# ── the three checks ──────────────────────────────────────────────────────────

@dataclass
class Status:
    proposal_id: str
    merged_on: str
    chain_id: str | None            # None: the proposal was made before chains existed, or named no friction
    watched: bool                   # the replay locked at least one targeted check
    chain_days: list[str]           # check 1: days after the merge with a friction of the chain
    later_proposals: list[str]      # check 2: proposals made after the merge for the same chain
    right: int                      # check 3
    wrong: int
    alarm: str | None               # corrections clearly up since the merge, or None


def checks_of(report: dict | None) -> dict[str, dict]:
    """The locked checks of the targeted cases of a replay report, by case id."""
    return {c["case_id"]: c["check"] for c in (report or {}).get("cases") or []
            if c.get("cohort") == "targeted" and c.get("check")}


def chain_days(store: SqliteStore) -> dict[str, list[str]]:
    """Every day on which a friction of each chain happened, oldest first (from the stored Reflections). A
    resolved friction did not happen that day, so it does not count."""
    days: dict[str, list[str]] = {}
    for row in _rows(store, "SELECT date, doc FROM reflections WHERE user_id = ? ORDER BY date"):
        for f in json.loads(row["doc"]).get("frictions") or []:
            if f.get("chain_id") and f.get("status") != "resolved":
                days.setdefault(f["chain_id"], []).append(row["date"])
    return days


def came_back(days: dict[str, list[str]], chain_id: str | None, merged_on: str) -> list[str]:
    """The days after the merge on which a friction of the chain showed up."""
    return sorted({d for d in days.get(chain_id, []) if d > merged_on}) if chain_id else []


def _alarm(store: SqliteStore, merged_on: str) -> str | None:
    """Corrections per 100 turns, the median of the last 7 days against the 7 days before the merge. Only when
    the last 7 days all come after the merge and end within ALARM_DAYS of it. No alarm when a window has no data
    or the earlier median is 0."""
    docs = {r["date"]: json.loads(r["doc"]) for r in _rows(store, "SELECT date, doc FROM daily_metrics WHERE user_id = ?")}
    if not docs:
        return None
    last = date.fromisoformat(max(docs))
    first_after = last - timedelta(days=6)
    merged = date.fromisoformat(merged_on)
    if first_after <= merged or (last - merged).days > ALARM_DAYS:
        return None

    def median(first: date, end: date) -> float | None:
        values = [d["corrections_per_100_turns"] for day, d in docs.items()
                  if first.isoformat() <= day <= end.isoformat() and d.get("corrections_per_100_turns") is not None]
        return statistics.median(values) if values else None

    before, after = median(merged - timedelta(days=7), merged - timedelta(days=1)), median(first_after, last)
    if not before or after is None or (after - before) / before <= ALARM_RISE:
        return None
    return f"Alarm: corrections per 100 turns rose from {before:g} to {after:g} since the merge."


def merged_proposals(store: SqliteStore) -> list:
    return _rows(store, f"""
        SELECT p.id, p.target, p.payload, p.created_at, g.merged_at, r.report
        FROM proposals p JOIN proposal_git g ON g.proposal_id = p.id
        LEFT JOIN proposal_replays r ON r.proposal_id = p.id
        WHERE p.user_id = ? AND p.state IN ({', '.join('?' * len(MERGED_STATES))}) AND g.merged_at IS NOT NULL
        ORDER BY g.merged_at""", *MERGED_STATES)


def status(store: SqliteStore, row, days: dict[str, list[str]] | None = None) -> Status:
    """The three checks for one row of `merged_proposals`. `days` is `chain_days(store)`, read once for many rows."""
    pid, merged_on = row["id"], merge_day(row["merged_at"])
    chain_id = json.loads(row["payload"]).get("chain_id")
    checks = checks_of(json.loads(row["report"]) if row["report"] else None)
    right = wrong = 0
    for obs in _rows(store, "SELECT observation FROM observations WHERE user_id = ? AND date > ?", merged_on):
        for w in json.loads(obs["observation"]).get("watched_situations") or []:
            prefix, _, case_id = w["watch_id"].partition("-")
            if prefix == pid[:8] and case_id in checks:
                if w["answer"] == checks[case_id]["pass_answer"]:
                    right += 1
                else:
                    wrong += 1
    later = [r["id"] for r in _rows(
        store, "SELECT id, payload FROM proposals WHERE user_id = ? AND created_at > ? AND id != ?",
        row["merged_at"], pid) if chain_id and json.loads(r["payload"]).get("chain_id") == chain_id]
    return Status(pid, merged_on, chain_id, bool(checks),
                  came_back(chain_days(store) if days is None else days, chain_id, merged_on),
                  later, right, wrong, _alarm(store, merged_on))


def card(st: Status) -> str:
    """The text of the card for a merged rule."""
    came_up = st.right + st.wrong
    if not st.watched:
        lines = ["Not watched: its replay locked no behavior check, so wisen cannot count when the situation comes up."]
    elif came_up >= ENOUGH:
        lines = [f"Came up {came_up} times since the merge: right {st.right}, wrong {st.wrong}."]
    else:
        lines = [f"Not enough data yet: the situation came up {came_up} of {ENOUGH} times since the merge."]
    if st.chain_id is None:
        lines.append("No friction chain was recorded for this rule.")
    elif st.chain_days:
        lines.append(f"A friction of its chain came back on {len(st.chain_days)} day(s) after the merge, "
                     f"the last on {st.chain_days[-1]}. The rule failed at least once.")
    else:
        lines.append("No friction of its chain has come back since the merge."
                     + ("" if st.watched and came_up >= ENOUGH else " That does not show that the rule works: not enough data."))
    if st.later_proposals:
        lines.append(f"{len(st.later_proposals)} later proposal(s) were made for the same friction chain.")
    if st.alarm:
        lines.append(st.alarm)
    return " ".join(lines)


def cards(store: SqliteStore) -> dict[str, str]:
    """The card text of every merged rule, by proposal id."""
    days = chain_days(store)
    return {r["id"]: card(status(store, r, days)) for r in merged_proposals(store)}
