"""Each turn counts on the day it happened, in the local time zone (tests/__init__.py pins
America/Los_Angeles): a session that crosses midnight appears on each day it has turns, cut to
that day's turns, with the ids of its turns unchanged."""
from datetime import UTC, datetime

from wisen.ingestion.normalizer import (
    NormalizedSession,
    Turn,
    compute_metadata,
    local_day,
)
from wisen.ingestion.pipeline import IngestResult
from wisen.synthesis import agent, evidence, facts


def _t(role: str, text: str, at: str) -> Turn:
    ts = datetime.fromisoformat(at)
    return Turn(role=role, content=text, timestamp=ts, user_text=text if role == "user" else None)


def _session(sid: str, turns: list[Turn], source: str = "claude-code") -> NormalizedSession:
    return NormalizedSession(session_id=sid, source=source, project_path="/p", project_name="p",
                             started_at=turns[0].timestamp, ended_at=turns[-1].timestamp, turns=turns,
                             metadata=compute_metadata(turns), raw_source_path="x")


# 2026-12-08T07:30Z is 23:30 on 12-07 in Pacific; 12-08T08:30Z is 00:30 on 12-08.
CROSSING = _session("cross", [
    _t("user", "late one", "2026-12-08T07:00:00+00:00"),       # 12-07 23:00
    _t("assistant", "ok", "2026-12-08T07:30:00+00:00"),        # 12-07 23:30
    _t("user", "after midnight", "2026-12-08T08:30:00+00:00"),  # 12-08 00:30
    _t("assistant", "done", "2026-12-08T09:00:00+00:00"),      # 12-08 01:00
])
# Past 00:00 UTC but still 12-07 in Pacific: the old UTC date said 12-08.
UTC_NEXT_DAY = _session("utc", [
    _t("user", "evening", "2026-12-08T03:00:00+00:00"),        # 12-07 19:00
    _t("assistant", "yes", "2026-12-08T03:10:00+00:00"),
])
# The turn the lead named: 20:33Z is 12:33 on 12-08 in Pacific.
NOON = _session("noon", [_t("user", "for the feature flags", "2026-12-08T20:33:06+00:00")])


def _result(*sessions):
    return IngestResult(sessions=list(sessions))


def test_local_day_is_not_the_utc_day():
    assert local_day(datetime(2026, 12, 8, 3, 0, tzinfo=UTC)) == "2026-12-07"
    assert local_day(datetime(2026, 12, 8, 20, 33, tzinfo=UTC)) == "2026-12-08"
    assert local_day(datetime.fromisoformat("2026-12-08T23:59:00")) == "2026-12-08"   # no zone: local already


def test_session_over_midnight_is_on_both_days_with_each_days_turns():
    assert CROSSING.days() == ["2026-12-07", "2026-12-08"] and CROSSING.date == "2026-12-07"
    first, second = CROSSING.on_day("2026-12-07"), CROSSING.on_day("2026-12-08")
    assert [t.content for t in first.turns] == ["late one", "ok"]
    assert [t.content for t in second.turns] == ["after midnight", "done"]
    assert first.session_id == second.session_id == "cross"
    assert second.started_at.isoformat() == "2026-12-08T08:30:00+00:00" and second.date == "2026-12-08"
    assert second.metadata.total_turns == 2 and second.metadata.session_length_minutes == 30
    assert first.metadata.session_length_minutes == 30
    assert CROSSING.on_day("2026-12-09") is None
    assert UTC_NEXT_DAY.on_day("2026-12-07") is UTC_NEXT_DAY and UTC_NEXT_DAY.on_day("2026-12-08") is None


def test_turn_ids_do_not_change_when_a_session_is_cut():
    second = CROSSING.on_day("2026-12-08")
    assert second.turn_offset == 2
    assert [agent.turn_id(second, i) for i in range(2)] == [agent.turn_id(CROSSING, i) for i in (2, 3)]
    assert agent.turn_id(CROSSING.on_day("2026-12-07"), 1) == agent.turn_id(CROSSING, 1)
    again = second.on_day("2026-12-08")
    assert again is second   # cutting a cut to the same day changes nothing


def test_every_day_caller_uses_the_cut():
    result = _result(CROSSING, UTC_NEXT_DAY, NOON)
    day7, day8 = "2026-12-07", "2026-12-08"
    assert {s.session_id for s in result.day_sessions(day7)} == {"cross", "utc"}
    assert {s.session_id for s in result.day_sessions(day8)} == {"cross", "noon"}
    # the day's facts count that day's turns only
    assert sum(s.typed_turns for s in facts.day_facts(result, day8).sessions) == 2   # "after midnight", "for the feature flags"
    assert sum(s.typed_turns for s in facts.day_facts(result, day7).sessions) == 2   # "late one", "evening"
    # the evidence check can find the turn on the day it happened and not on the other
    tid = agent.turn_id(CROSSING, 2)
    assert tid in evidence.turn_texts(result, day8) and tid not in evidence.turn_texts(result, day7)
    # the Observer's prompt for 12-08 shows the second half only, under the whole session's turn ids
    context = agent._build_observer_context(result, day8, None, [])
    assert "after midnight" in context and "late one" not in context
    assert f"[user-turn-id {tid}]" in context


def test_git_commits_count_on_their_local_day():
    commit = _session("git:r:x", [_t("user", "fix thing", "2026-12-08T03:00:00+00:00")], source="git")
    result = _result(commit)
    assert result.day_commits("2026-12-07") and not result.day_commits("2026-12-08")
    assert not result.day_sessions("2026-12-07")
