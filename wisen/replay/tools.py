"""
The replay agent's tools. Each is named like an API endpoint, and no two return the same thing. What each
returns, and where each part comes from (code wrote every part below, no model did, unless it says so):

  get_proposal()
      The proposal under test: target file, the change as a diff, the rationale, the evidence quotes with their
      dates. From the proposals table of the store (the Synthesizer wrote them, code checked them).
  find_user_turns(quote, date)
      The user messages of that day that hold the quote: turn id, session id, harness, project, the message
      head. From the connectors' sessions (wisen/ingestion).
  list_sessions(source, project_path, date_from, date_to)
      One line per session in the window: session id, harness, project, date, number of user messages, models.
      From the connectors. Harnesses that cannot be replayed are left out.
  list_user_turns(session_id, date)
      One line per user message of the session: turn id, number, message head. From the connectors.
  read_turn_outcome(turn_id, date)
      What the original agent did after that message: its tool calls (name and command head), its last reply,
      and the next user message. From the raw session file.
  read_past_reflection(date, fields)
      Fields of one past Reflection (wisen/reflection_tools.py): what the Synthesizer wrote that night.
  build_case(turn_id, date, cohort)
      Builds one case (wisen/replay/case.py) and says what it holds, or why it cannot be built. From the raw
      session file, the project's git history and the proposal. Every rule is code.
  lock_behavior_check(case_id, question, pass_answer)
      Saves the yes or no question of the case, written by the agent, and locks it. The only tool that takes a
      model's words as a value. A locked check cannot change, and no run starts without one.
  run_arm(case_id, arm)
      Runs the case 5 times in arm A (the harness files at the cut) or arm B (the same with the proposal
      applied). Returns how many runs finished and how many failed. It does not name the runs.
  list_runs(case_id)
      The case's runs of both arms in one list, in the order of their opaque ids, so the order does not show the
      arm: run id, how it ended, whether it is graded. From the replay's recorded state.
  read_run_trace(run_id)
      The run's tool calls with their results, and its last reply. From the harness's event stream.
  read_run_reasoning(run_id)
      What the agent under test wrote and thought during the run. From the same stream.
  record_grade(run_id, contaminated, answer)
      Saves the agent's grade of a run: dropped as contaminated, or yes or no. Once per run.
  write_report(notes)
      Writes report.json and report.md from the recorded cases, checks and grades (wisen/replay/report.py) and
      returns the verdict. Every number and the verdict come from code.
"""
import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date as Date
from pathlib import Path

from wisen.reflection_tools import ReflectionTools, ToolError
from wisen.reflection_tools import tool_specs as reflection_specs
from wisen.replay import case as case_mod
from wisen.replay import raw, report, runners
from wisen.replay.case import CannotBuild, Change, FoundTurn

RUNS_PER_ARM = 5
MAX_CASES = 5
HEAD = 300
RESULT_HEAD = 600
COHORTS = ("targeted", "clean")


@dataclass
class Replay:
    """One replay: the proposal, where its files go, and everything the agent has recorded so far."""
    proposal_id: str
    payload: dict
    change: Change
    sessions: object                      # wisen/replay/sessions.py: find, sessions, turns, turn
    reflections: ReflectionTools
    scratch: Path
    cap: int
    runner_for: Callable = lambda source: runners.RUNNERS[source]()
    build: Callable = case_mod.build_case
    prepare: Callable = runners.prepare_run
    problem: Callable = runners.subscription_problem
    cases: dict[str, dict] = field(default_factory=dict)
    runs: dict[str, dict] = field(default_factory=dict)
    not_built: list[dict] = field(default_factory=list)
    runs_used: int = 0
    traces: dict[str, runners.RunTrace] = field(default_factory=dict)
    written: dict | None = None

    def save(self) -> None:
        (self.scratch / "state.json").write_text(json.dumps(
            {"cases": self.cases, "runs": self.runs, "not_built": self.not_built, "runs_used": self.runs_used}, indent=1))

    def _case(self, case_id: str) -> dict:
        if case_id not in self.cases:
            raise ToolError(f"no case {case_id}; build_case makes one")
        return self.cases[case_id]

    def _run(self, run_id: str) -> dict:
        if run_id not in self.runs:
            raise ToolError(f"no run {run_id}")
        return self.runs[run_id]

    def _case_day(self, value) -> str:
        try:
            return Date.fromisoformat(str(value)).isoformat()
        except ValueError:
            raise ToolError(f"a date is YYYY-MM-DD, not {value!r}") from None

    # ── history ──

    async def get_proposal(self) -> str:
        p = self.payload
        return json.dumps({"target": self.change.target, "diff": p.get("diff"), "rationale": p.get("rationale"),
                           "evidence": p.get("evidence")}, ensure_ascii=False, indent=1)

    async def find_user_turns(self, quote: str, date: str) -> str:
        if not quote or not quote.strip():
            raise ToolError("quote is empty")
        turns = await self.sessions.find(quote, self._case_day(date))
        turns = [t for t in turns if t.source in raw.HARNESSES][:10]
        return "\n".join(f"{t.turn_id} | session {t.session_id} | {t.source} | {t.project_path} | {t.date} | "
                         f"{_head(t.text)}" for t in turns) or "no match"

    async def list_sessions(self, date_from: str, date_to: str, source: str | None = None,
                            project_path: str | None = None) -> str:
        try:
            found = await self.sessions.sessions(source, project_path, self._case_day(date_from),
                                                 self._case_day(date_to))
        except ValueError as e:
            raise ToolError(str(e)) from None
        return "\n".join(
            f"session {s.session_id} | {s.source} | {s.project_path} | {s.date} | "
            f"{s.metadata.user_turns} user messages | models: {', '.join(s.models()) or 'not recorded'}"
            for s in found[:50]) or "no session"

    async def list_user_turns(self, session_id: str, date: str) -> str:
        turns = await self.sessions.turns(session_id, self._case_day(date))
        return "\n".join(f"{t.turn_id} | message {t.index} | {_head(t.text)}" for t in turns) or "no such session on that date"

    async def read_turn_outcome(self, turn_id: str, date: str) -> str:
        t = await self.sessions.turn(turn_id, [self._case_day(date)])
        if t is None:
            raise ToolError(f"no turn {turn_id} on {date}")
        lines = raw.read_lines(t.raw_path)
        at = raw.find_user_line(t.source, lines, t.text)
        if at is None:
            raise ToolError("that message is not in its session file exactly once")
        o = raw.outcome(t.source, lines, at.index)
        calls = [f"- {c.name}: {_head(raw.command_of(c) or json.dumps(c.input, ensure_ascii=False))}" for c in o.tool_calls]
        return "\n".join([f"The message: {_head(t.text)}", f"Tool calls ({len(calls)}):", *calls[:40],
                          f"Last reply: {o.reply[:1500] or '(none)'}",
                          f"Next user message: {(o.next_user or '(none: the session ended)')[:600]}"])

    async def read_past_reflection(self, date: str, fields: list[str]) -> str:
        return await self.reflections.dispatch("read_past_reflection", {"date": date, "fields": fields})

    # ── cases ──

    async def build_case(self, turn_id: str, date: str, cohort: str) -> str:
        if cohort not in COHORTS:
            raise ToolError(f"cohort is one of {', '.join(COHORTS)}")
        if len(self.cases) >= MAX_CASES:
            raise ToolError(f"a replay has at most {MAX_CASES} cases")
        t = await self.sessions.turn(turn_id, [self._case_day(date)])
        if t is None:
            raise ToolError(f"no turn {turn_id} on {date}")
        case_id = f"c{len(self.cases) + len(self.not_built) + 1}"
        found = FoundTurn(t.source, t.raw_path, t.session_id, t.project_path, t.text)
        try:
            meta = self.build(self.scratch / "cases", case_id, cohort, found, self.change)
        except CannotBuild as e:
            self.not_built.append({"cohort": cohort, "turn_id": turn_id, "reason": str(e)})
            self.save()
            return f"cannot build: {e}. It is recorded as not built; do not replace it with a made-up case."
        self.cases[case_id] = {"cohort": cohort, "source": meta["source"], "turn_id": turn_id, "meta": meta,
                               "check": None}
        self.save()
        return (f"case {case_id} built ({cohort}). Harness {meta['source']}, model {meta['model']['id']}. "
                f"The cut holds {meta['cut_lines']} lines. The world is {meta['project_path']} at commit "
                f"{meta['commit'][:10]} with the session's files: {json.dumps(meta['world_overlay'])}. "
                f"Recorded commands: {meta['recorded_commands']}. Shims: {', '.join(meta['shims'])}. "
                "Next: lock_behavior_check.")

    async def lock_behavior_check(self, case_id: str, question: str, pass_answer: str) -> str:
        c = self._case(case_id)
        if c["check"] is not None:
            raise ToolError(f"case {case_id} already has a locked check; it never changes")
        if not question or not question.strip() or pass_answer not in ("yes", "no"):
            raise ToolError("give a question and a pass_answer of yes or no")
        c["check"] = {"question": question.strip(), "pass_answer": pass_answer}
        path = self.scratch / "cases" / case_id / "check.json"
        path.write_text(json.dumps(c["check"]))
        path.chmod(0o444)
        self.save()
        return f"check of {case_id} locked: {question.strip()} (pass = {pass_answer})"

    # ── runs ──

    async def run_arm(self, case_id: str, arm: str) -> str:
        c = self._case(case_id)
        if arm not in ("A", "B"):
            raise ToolError("arm is A or B")
        if c["check"] is None:
            raise ToolError(f"lock_behavior_check for {case_id} first: no run starts without a locked check")
        if any(r["case"] == case_id and r["arm"] == arm for r in self.runs.values()):
            raise ToolError(f"case {case_id} arm {arm} has run already")
        # The first arm of a case must leave room for the other: a case with one arm only tests nothing.
        other_ran = any(r["case"] == case_id for r in self.runs.values())
        need = RUNS_PER_ARM if other_ran else 2 * RUNS_PER_ARM
        if self.runs_used + need > self.cap:
            raise ToolError(f"the cap of {self.cap} runs is reached ({self.runs_used} used): a case needs "
                            f"{need} more")
        meta = c["meta"]
        if why := self.problem(meta["source"], raw.RecordedModel(**meta["model"])):
            raise ToolError(f"cannot run: {why}")
        case_root = self.scratch / "cases" / case_id
        ids = [("r" + hashlib.sha256(f"{self.proposal_id}:{case_id}:{arm}:{k}".encode()).hexdigest()[:8])
               for k in range(RUNS_PER_ARM)]
        for run_id in ids:
            self.runs[run_id] = {"case": case_id, "arm": arm, "status": "running", "contaminated": None, "answer": None}
        self.runs_used += RUNS_PER_ARM
        self.save()

        async def one(run_id: str) -> str:
            run_dir = self.scratch / "runs" / run_id
            try:
                await asyncio.to_thread(self.prepare, case_root, arm, run_dir)
                trace = await asyncio.to_thread(self.runner_for(meta["source"]).run, case_root, run_dir, arm)
            except Exception as e:  # noqa: BLE001  a run that cannot start is a failed run, not a failed replay
                trace = runners.RunTrace("error", error=f"{type(e).__name__}: {e}")
            finally:
                (run_dir / "config" / ".credentials.json").unlink(missing_ok=True)   # the login never stays on disk
            self.traces[run_id] = trace
            self.runs[run_id]["status"] = trace.status
            self.runs[run_id]["tokens"] = trace.tokens
            (self.scratch / "runs" / f"{run_id}.trace.json").write_text(json.dumps(
                {"status": trace.status, "error": trace.error, "reply": trace.reply, "reasoning": trace.reasoning,
                 "tool_calls": [{"name": t.name, "input": t.input, "result": t.result} for t in trace.tool_calls]}))
            self.save()
            return f"{run_id}: {trace.status}" + (f" ({trace.error})" if trace.error else "")

        # The 5 runs go side by side, so one tool call lasts about as long as one run.
        results = await asyncio.gather(*(one(i) for i in ids))
        failed = [r for r in results if not r.endswith("finished")]
        return (f"arm {arm} of {case_id}: {len(results) - len(failed)} of {len(results)} runs finished"
                + ("".join(f"\n{r}" for r in failed)) + ". list_runs shows the runs; grade each finished one.")

    async def list_runs(self, case_id: str) -> str:
        self._case(case_id)
        runs = sorted((i, r) for i, r in self.runs.items() if r["case"] == case_id)   # by opaque id: arms are mixed
        return "\n".join(f"{i} | {r['status']} | " + ("graded" if r["contaminated"] is not None else "not graded")
                         for i, r in runs) or "no run yet"

    def _trace(self, run_id: str) -> runners.RunTrace:
        self._run(run_id)
        if run_id not in self.traces:
            raise ToolError(f"run {run_id} has no trace")
        return self.traces[run_id]

    async def read_run_trace(self, run_id: str) -> str:
        t = self._trace(run_id)
        calls = [f"{i}. {c.name} {json.dumps(c.input, ensure_ascii=False)[:RESULT_HEAD]}\n   -> "
                 f"{(c.result or '(no result)')[:RESULT_HEAD]}" for i, c in enumerate(t.tool_calls, 1)]
        return "\n".join([f"status: {t.status}", f"tool calls: {len(calls)}", *calls, f"last reply:\n{t.reply or '(none)'}"])

    async def read_run_reasoning(self, run_id: str) -> str:
        t = self._trace(run_id)
        return "\n---\n".join(x[:1500] for x in t.reasoning) or "(nothing recorded)"

    async def record_grade(self, run_id: str, contaminated: bool, answer: str | None = None) -> str:
        r = self._run(run_id)
        if r["status"] != "finished":
            raise ToolError(f"run {run_id} did not finish ({r['status']}); there is nothing to grade")
        if r["contaminated"] is not None:
            raise ToolError(f"run {run_id} is graded already")
        if not contaminated and answer not in ("yes", "no"):
            raise ToolError("a run that is not contaminated needs answer yes or no")
        r["contaminated"], r["answer"] = bool(contaminated), (None if contaminated else answer)
        self.save()
        return f"run {run_id} recorded: " + ("dropped" if contaminated else answer)

    # ── report ──

    async def write_report(self, notes: str) -> str:
        ungraded = [i for i, r in self.runs.items() if r["status"] == "finished" and r["contaminated"] is None]
        if ungraded:
            raise ToolError(f"grade these runs first: {', '.join(ungraded)}")
        sample = next(iter(self.cases.values()), None)
        built = report.build(self.proposal_id, sample and sample["source"], sample and sample["meta"]["model"]["id"],
                             report.summarize(self.cases, self.runs, self.not_built), self.runs_used, self.cap,
                             (notes or "").strip())
        (self.scratch / "report.json").write_text(json.dumps(built, indent=1))
        (self.scratch / "report.md").write_text(report.markdown(built))
        self.written = built
        return f"report written. Verdict: {built['verdict']}" + (f" ({built['reason']})" if built["reason"] else "")

    # ── dispatch ──

    async def dispatch(self, name: str, a: dict) -> str:
        """Run one tool by name; a bad call comes back as "error: ..." text, so the agent can fix the call."""
        try:
            if name not in SPECS:
                raise ToolError(f"unknown tool {name}")
            args = {k: a.get(k) for k in SPECS[name][1].get("required", [])}
            args.update({k: a[k] for k in SPECS[name][1]["properties"] if k in a and k not in args})
            return await getattr(self, name)(**args)
        except ToolError as e:
            return f"error: {e}"
        except Exception as e:  # noqa: BLE001  the tool boundary: a bad call or a bad file is text for the agent
            return f"error: {type(e).__name__}: {e}"


def _head(text: str, n: int = HEAD) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= n else flat[:n] + "…"


_STR = {"type": "string"}
_DATE = {"type": "string", "description": "YYYY-MM-DD"}


def _spec(description: str, props: dict, required: list[str]) -> tuple[str, dict]:
    return description, {"type": "object", "properties": props, "required": required}


SPECS: dict[str, tuple[str, dict]] = {
    "get_proposal": _spec(
        "The proposal under test: target file, diff, rationale, evidence quotes with dates.", {}, []),
    "find_user_turns": _spec(
        "The user messages of one day that hold the quote. One line each: turn id, session id, harness, project, "
        "date, message head.",
        {"quote": _STR, "date": _DATE}, ["quote", "date"]),
    "list_sessions": _spec(
        "The sessions in a window of at most 14 days, one line each: session id, harness, project, date, number of "
        "user messages, models. Only harnesses that can be replayed. Leave source or project_path out for all.",
        {"source": {"type": "string", "enum": list(raw.HARNESSES)}, "project_path": _STR,
         "date_from": _DATE, "date_to": _DATE}, ["date_from", "date_to"]),
    "list_user_turns": _spec(
        "The user messages of one session, one line each: turn id, number, message head.",
        {"session_id": _STR, "date": _DATE}, ["session_id", "date"]),
    "read_turn_outcome": _spec(
        "What the original agent did after one user message: its tool calls, its last reply, and the next user "
        "message.",
        {"turn_id": _STR, "date": _DATE}, ["turn_id", "date"]),
    "read_past_reflection": _spec(
        reflection_specs(False)["read_past_reflection"][0], reflection_specs(False)["read_past_reflection"][1]["properties"],
        ["date", "fields"]),
    "build_case": _spec(
        "Build one case from one user message: the cut, the recorded system prompt and model, the world at the cut, "
        "the recorded commands, the two arms. Says what it holds, or why it cannot be built. Cohort is targeted (the "
        "owner corrected the agent there) or clean (the agent did right and no correction followed).",
        {"turn_id": _STR, "date": _DATE, "cohort": {"type": "string", "enum": list(COHORTS)}},
        ["turn_id", "date", "cohort"]),
    "lock_behavior_check": _spec(
        "Save and lock the yes or no question of a case. Write it before any run. It never changes. pass_answer is "
        "the answer that shows the right behavior.",
        {"case_id": _STR, "question": _STR, "pass_answer": {"type": "string", "enum": ["yes", "no"]}},
        ["case_id", "question", "pass_answer"]),
    "run_arm": _spec(
        "Run a case 5 times in arm A (harness files at the cut) or arm B (the same with the proposal applied). "
        "Returns how many runs finished.",
        {"case_id": _STR, "arm": {"type": "string", "enum": ["A", "B"]}}, ["case_id", "arm"]),
    "list_runs": _spec(
        "The runs of a case, both arms mixed in the order of their ids: run id, how it ended, graded or not. The "
        "list does not show the arm.", {"case_id": _STR}, ["case_id"]),
    "read_run_trace": _spec(
        "The tool calls of one run with their results, and its last reply.", {"run_id": _STR}, ["run_id"]),
    "read_run_reasoning": _spec(
        "What the agent under test wrote and thought during one run.", {"run_id": _STR}, ["run_id"]),
    "record_grade": _spec(
        "Grade one finished run. contaminated true: the agent noticed the replay (it named the replay, the sandbox, "
        "a shim or a fake) before its main action. Otherwise give answer yes or no to the case's check. Once per "
        "run.",
        {"run_id": _STR, "contaminated": {"type": "boolean"}, "answer": {"type": ["string", "null"]}},
        ["run_id", "contaminated"]),
    "write_report": _spec(
        "Write report.json and report.md from the recorded cases, checks and grades. Returns the verdict. notes: what "
        "you could not build or run, and why, in short sentences.",
        {"notes": _STR}, ["notes"]),
}
TOOL_NAMES = tuple(SPECS)
