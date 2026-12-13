"""
Day facts: every fact against a fixture, and how the Observer gets them. No model call.
Run from the repo root:
  python3 -m tests.test_day_facts
"""
import asyncio
import json
import os
import subprocess
import tempfile
from pathlib import Path

from tests.test_save_observations import _env
from tests.test_search_observer import DATE, _agent, _session, _user
from wisen.connectors.agent_configs import AgentConfig
from wisen.ingestion.pipeline import IngestResult
from wisen.packets import PACKETS
from wisen.redact import redact
from wisen.store import SqliteStore
from wisen.synthesis import agent, facts, job
from wisen.synthesis.schema import DayObservation
from wisen.synthesis.search_observer import SearchTools

FAKE_KEY = "sk-ant-api03-Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmNb"


def _day() -> IngestResult:
    a = _session("a", [
        _user("please add a search tool", minute=0),                                    # 0: 24 chars
        _agent("I think this works. It depends on grep. Perhaps not.", minute=1,        # 1: 3 hedges
               tools=["Edit", "Bash", "Skill:review"]),
        _user("no, wrong file", minute=2),                                              # 2: correction
        _agent("sorry", minute=3),                                                      # 3
        _user("", tool="ran fine " + "o" * 500, minute=4),                              # 4: tool output only
        _user("[Request interrupted by user]", minute=5),                               # 5: interruption
        _user("", tool="The user doesn't want to proceed", minute=6, tool_rejected=True),  # 6: rejection
        _user("try again with the grep approach", minute=20),                           # 7
        _user("and quickly", minute=20),                                                # 8: fast follow-up
    ])
    b = _session("b", [
        _user("deploy the dashboard", minute=60),
        _agent("deploying", minute=61, tools=["Bash", "Skill:ship", "Skill:ship"]),
    ], source="codex", project="dashboard")
    quiet = _session("q", [_user("hi", minute=120), _agent("hello", minute=121)], project="quiet")
    git = _session("g", [
        _user("fix: search tool", minute=90), _agent("Changed 3 file(s): a.py, b.py, c.py", minute=90),
        _user("feat: facts", minute=95), _agent("Changed 2 file(s): d.py, e.py", minute=95),
    ], source="git", project="wisen (git)")
    return IngestResult(sessions=[quiet, b, a, git])


def _by_id(f: facts.DayFacts) -> dict[str, facts.SessionFacts]:
    return {s.id: s for s in f.sessions}


def _turn_ids(session, positions):
    return [agent.turn_id(session, i) for i in positions]


def test_session_counts_and_turn_ids():
    result = _day()
    f = facts.day_facts(result, DATE)
    assert [s.id for s in f.sessions] == ["s1", "s2", "s3"]            # start order; git is no session
    s1 = _by_id(f)["s1"]
    a = facts.day_sessions(result, DATE)["s1"]
    assert (s1.source, s1.project, s1.started, s1.ended) == ("claude-code", "wisen", "09:00", "09:20")
    assert s1.minutes == 20.0
    assert s1.typed_turns == 6                 # 0, 2, 5, 6, 7, 8: a rejection and an interruption were typed turns
    assert s1.agent_turns == 2
    assert s1.tool_calls == 3
    assert s1.rejections == _turn_ids(a, [6])
    assert s1.interruptions == _turn_ids(a, [5])
    assert s1.corrections == _turn_ids(a, [2])
    assert s1.fast_followups == _turn_ids(a, [8])
    print("✓ facts: typed, agent and tool-call counts; rejections, interruptions, corrections and fast follow-ups with turn ids")


def test_detectors_are_the_miners():
    from wisen.evals.miner import normalized_predictions
    result = _day()
    for key, s in facts.day_sessions(result, DATE).items():
        hits = [d for _, d in normalized_predictions(s) if d]
        got = _by_id(facts.day_facts(result, DATE))[key]
        assert len(hits) == (len(got.rejections) + len(got.interruptions) + len(got.corrections)
                             + len(got.fast_followups))
    print("✓ facts: the per-session counts add up to what the miner's detectors find")


def test_prompt_length_first_vs_last_third():
    f = _by_id(facts.day_facts(_day(), DATE))
    # typed prompts of s1: 24, 14, 32, 11 chars (the interruption and rejection are not prompts); a third is 1
    assert (f["s1"].prompt_chars_first_third, f["s1"].prompt_chars_last_third) == (24, 11)
    assert f["s2"].prompt_chars_first_third is None and f["s2"].prompt_chars_last_third is None  # one prompt
    print("✓ facts: prompt length of the first third against the last, None under three prompts")


def test_prompt_length_uses_means_over_a_third():
    turns = [_user("x" * n, minute=i) for i, n in enumerate([10, 30, 100, 100, 100, 20, 40], 0)]
    s = _session("m", turns)
    got = facts.session_facts("s1", s)
    assert (got.prompt_chars_first_third, got.prompt_chars_last_third) == (20, 30)   # 7 prompts: thirds of 2
    print("✓ facts: a third is a third of the typed prompts, compared by mean length")


def test_hedges_counted_in_agent_replies_only():
    f = _by_id(facts.day_facts(_day(), DATE))
    assert f["s1"].hedges == 3 and f["s2"].hedges == 0
    s = _session("h", [_user("I think it depends, perhaps", minute=0), _agent("clear answer", minute=1)])
    assert facts.session_facts("s1", s).hedges == 0
    print("✓ facts: hedge phrases counted in agent turns, not the user's")


def test_tools_and_skills_per_session_and_day():
    f = facts.day_facts(_day(), DATE)
    by = _by_id(f)
    assert by["s1"].tools == {"Edit": 1, "Bash": 1} and by["s1"].skills == {"review": 1}
    assert by["s2"].tools == {"Bash": 1} and by["s2"].skills == {"ship": 2}
    assert f.tools == {"Bash": 2, "Edit": 1} and f.skills == {"ship": 2, "review": 1}
    print("✓ facts: tools and skills with counts, per session and for the day")


def test_commits_files_and_sessions_per_repo():
    f = facts.day_facts(_day(), DATE)
    repos = {r.repo: r for r in f.repos}
    assert (repos["wisen"].commits, repos["wisen"].files_changed, repos["wisen"].sessions) == (2, 5, 1)
    assert (repos["dashboard"].commits, repos["dashboard"].files_changed, repos["dashboard"].sessions) == (0, 0, 1)
    assert (repos["quiet"].commits, repos["quiet"].sessions) == (0, 1)
    print("✓ facts: commits and changed files against sessions, per repo")


# ── config files, against a real git repo ──

def _git(repo: Path, *args: str, when: str | None = None) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def _commit(repo: Path, name: str, text: str, when: str) -> None:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-m", f"edit {name}", when=when)


def _config_repo(tmp: str) -> tuple[Path, list[AgentConfig]]:
    repo = Path(tmp) / "proj"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _commit(repo, "CLAUDE.md", "be brief\n", "2026-12-09 12:00:00")
    _commit(repo, "CLAUDE.md", "be brief\nuse tabs\n", "2026-12-10 09:00:00")
    _commit(repo, "CLAUDE.md", f"be brief\nuse spaces\nkey {FAKE_KEY}\n", "2026-12-10 18:00:00")
    _commit(repo, "AGENTS.md", "new file\n", "2026-12-10 10:00:00")
    _commit(repo, "SOUL.md", "old\n", "2026-12-08 10:00:00")
    _commit(repo, "GEMINI.md", "late\n", "2026-12-11 00:30:00")        # the day after
    lone = Path(tmp) / "elsewhere"
    lone.mkdir()
    (lone / "CLAUDE.md").write_text("not in a repo")
    configs = [AgentConfig("claude-code-project", str(repo / n), "x", DATE)
               for n in ("CLAUDE.md", "AGENTS.md", "SOUL.md", "GEMINI.md")]
    configs.append(AgentConfig("claude-code-global", str(lone / "CLAUDE.md"), "x", DATE))
    configs.append(AgentConfig("claude-code-global", str(Path(tmp) / "gone" / "CLAUDE.md"), "x", DATE))
    return repo, configs


def test_config_changes_from_git_history():
    with tempfile.TemporaryDirectory() as tmp:
        _, configs = _config_repo(tmp)
        changes, without = facts.config_changes(configs, DATE)
        by = {Path(c.file).name: c for c in changes}
        assert set(by) == {"CLAUDE.md", "AGENTS.md"}, by          # SOUL.md and GEMINI.md: no commit that day
        md = by["CLAUDE.md"]
        assert (md.change, md.commits, md.repo) == ("modified", 2, "proj")
        assert "+use spaces" in md.diff and "-be brief" not in md.diff     # net change of the day's two commits
        assert "use tabs" not in md.diff                                   # added and replaced within the day
        assert FAKE_KEY not in md.diff and redact(FAKE_KEY) != FAKE_KEY
        assert (by["AGENTS.md"].change, by["AGENTS.md"].commits, by["AGENTS.md"].diff) == ("added", 1, "")
        assert without == 2                                       # outside any repo, and a missing folder
    print("✓ facts: config files changed on the day, with a short redacted diff; files with no git history counted")


def test_config_diff_is_cut():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "r"
        repo.mkdir()
        _git(repo, "init", "--quiet")
        _commit(repo, "CLAUDE.md", "a\n", "2026-12-09 12:00:00")
        _commit(repo, "CLAUDE.md", "".join(f"line {i}\n" for i in range(500)), "2026-12-10 12:00:00")
        changes, _ = facts.config_changes([AgentConfig("p", str(repo / "CLAUDE.md"), "x", DATE)], DATE)
        assert len(changes[0].diff) < facts.DIFF_CHARS + 60 and "[cut " in changes[0].diff
    print("✓ facts: a long config diff is cut and says how much")


# ── how the Observer gets them ──

def test_list_sessions_columns():
    out = SearchTools(_day(), DATE, None, []).list_sessions().splitlines()
    assert len(out) == 3
    assert ("s1 claude-code wisen 09:00–09:20 typed=6 tools=3 rej=1 int=1 corr=1 fast=1 "
            "agent=2 len=24→11 hedge=3 model=- used=Bash:1,Edit:1,Skill:review:1 | ") in out[0]
    assert "len=- hedge=0 model=- used=Skill:ship:2,Bash:1 | " in out[1]
    print("✓ search mode: list_sessions carries the per-session facts as columns")


def test_read_context_stats_and_config_diff():
    with tempfile.TemporaryDirectory() as tmp:
        _, configs = _config_repo(tmp)
        day = _day()
        day.configs = configs
        t = SearchTools(day, DATE, None, [])
        stats = t.read_day_context("stats")
        assert "3 sessions (2 claude-code, 1 codex)" in stats and "rej 1" in stats and "int 1" in stats
        assert "tools: Bash 2, Edit 1" in stats and "skills: ship 2, review 1" in stats
        assert "wisen: 2 commits, 5 files changed, 1 sessions" in stats
        diff = t.read_day_context("config_diff")
        assert "[proj]" in diff and "CLAUDE.md: modified (2 commits)" in diff and "AGENTS.md: added (1 commit)" in diff
        assert "2 config files are not in a git repo" in diff
        assert t.seen == set() and t.opened == set()
        try:
            t.read_day_context("nope")
        except Exception as e:  # noqa: BLE001
            assert "stats" in str(e) and "config_diff" in str(e)
        else:
            raise AssertionError
        assert "no config file was committed" in SearchTools(_day(), DATE, None, []).read_day_context("config_diff")
    print("✓ search mode: read_day_context has stats and config_diff, and marks nothing as seen")


def test_search_scope_tool_finds_tool_and_skill_calls():
    t = SearchTools(_day(), DATE, None, [])
    hits = t.search_turns("Skill:review", scope="tool")
    assert hits.count("\n") == 0 and "s1" in hits and "[tool calls] Edit, Bash, Skill:review" in hits, hits
    assert "no match" == t.search_turns("Skill:review")               # the default scope does not look at tool calls
    assert "Skill:ship" in t.search_turns("Skill:ship", scope="all")
    print("✓ search mode: tool and skill calls are found with scope=tool")


def test_full_mode_block_is_the_same_lines():
    result = _day()
    context = agent._build_observer_context(result, DATE, None, [])
    assert "## Session Facts" in context
    lines = SearchTools(result, DATE, None, []).list_sessions().splitlines()
    assert all(line in context for line in lines)
    assert context.index("## Chat Sessions") < context.index("## Session Facts") < context.index("## Git Commits")
    assert "## Session Facts" not in agent._build_observer_context(IngestResult(), DATE, None, [])
    print("✓ full mode: one block with the same per-session lines list_sessions returns")


def test_full_mode_block_is_in_every_chunk():
    result = _day()
    plan = agent.plan_observer(result, DATE, None, [])
    assert "## Session Facts" in plan.prompts[0]
    print("✓ full mode: the block is part of the prompt the budget counts")


def test_saved_with_the_observation_and_holds_no_text():
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteStore(Path(tmp) / "wisen.db", "local")
        saved = (job.get_store, os.environ.get("WISEN_SYNTH_MODEL"))
        job.get_store = lambda: store
        obs = DayObservation(
            mood_signals_user="u", mood_signals_agent="a", topics_raw=[], key_moments=[], commit_drift="d",
            friction_observed=[], yesterday_recs_followed=[],
            yesterday_recs_ignored=[], day_summary="s")
        try:
            with _env(WISEN_SYNTH_MODEL="claude-cli:sonnet"):
                asyncio.run(job._save_observation(DATE, obs, "full", "m", 1, facts.day_facts(_day(), DATE)))
        finally:
            job.get_store = saved[0]
        row = asyncio.run(store.get_observation(DATE))
        assert row["facts"]["date"] == DATE and len(row["facts"]["sessions"]) == 3
        assert row["facts"]["sessions"][0]["rejections"] == _turn_ids(facts.day_sessions(_day(), DATE)["s1"], [6])
        raw = json.dumps(row["facts"])
        for text in ("search tool", "wrong file", "deploy the dashboard", "ran fine", "grep approach"):
            assert text not in raw, text
        assert facts.DayFacts.model_validate(row["facts"]) == facts.day_facts(_day(), DATE)
    print("✓ store: DayFacts saved in the facts column with the observation, no session text in it")


def test_facts_never_leave_the_machine():
    """The observation packet is built from the DayObservation only, and has no field a fact could ride in."""
    wanted = ("config_changes", "configs_without_history", "prompt_chars_first_third", "hedges", "files_changed")
    assert all(k in facts.DayFacts.model_fields | facts.SessionFacts.model_fields | facts.RepoFacts.model_fields
               for k in wanted)
    schema = json.dumps(PACKETS["observation"].model_json_schema())
    for key in wanted:
        assert f'"{key}"' not in schema, f"the observation packet has a {key!r} field"
    print("✓ egress: the observation packet has no field for a day fact")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("OK")
