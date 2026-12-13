"""
The report of one replay, `report.json`, and its verdict. Code writes both from the cases, the locked checks and
the grades that the replay agent recorded, so a number in the report is a count of recorded grades and the
verdict follows the rule of the skill (wisen/replay/SKILL.md, step 5): the agent never types a number.

  verdict   better        targeted cases pass more in arm B, and no clean case passes less
            worse         a clean case passes less in arm B
            no change     neither
            could not test  no targeted case could be built and graded, or the replay did not finish

A case counts for the verdict only when both of its arms have at least one graded run.
"""
VERDICTS = ("better", "worse", "no change", "could not test")
# Why a replay could not test, as a code: the code is what leaves the laptop, the detail stays in report.json.
REASONS = ("key_set", "replay_off", "no_sandbox", "file_unreadable", "agent_failed", "no_report", "no_targeted_case")


def _arm(runs: list[dict], check: dict) -> dict:
    graded = [r for r in runs if r["answer"] is not None]
    return {"runs": len(runs), "failed": sum(r["status"] != "finished" for r in runs),
            "dropped": sum(bool(r["contaminated"]) for r in runs),
            "graded": len(graded), "passes": sum(r["answer"] == check["pass_answer"] for r in graded)}


def _rate(arm: dict) -> float | None:
    return arm["passes"] / arm["graded"] if arm["graded"] else None


def summarize(cases: dict[str, dict], runs: dict[str, dict], not_built: list[dict]) -> dict:
    """The per-case numbers, from the recorded runs. A case that was built but has no locked check has no runs."""
    out = []
    for case_id, c in cases.items():
        by_arm = {a: [r for r in runs.values() if r["case"] == case_id and r["arm"] == a] for a in ("A", "B")}
        out.append({"case_id": case_id, "cohort": c["cohort"], "check": c.get("check"),
                    "arm_a": _arm(by_arm["A"], c["check"]) if c.get("check") else None,
                    "arm_b": _arm(by_arm["B"], c["check"]) if c.get("check") else None})
    return {"cases": out, "not_built": not_built}


def verdict(summary: dict) -> tuple[str, str | None, str | None]:
    """(verdict, reason code, reason detail). The reason is set for `could not test`."""
    both = [c for c in summary["cases"] if c["arm_a"] and c["arm_b"] and c["arm_a"]["graded"] and c["arm_b"]["graded"]]
    targeted = [c for c in both if c["cohort"] == "targeted"]
    clean = [c for c in both if c["cohort"] == "clean"]
    if not targeted:
        why = "; ".join(f"{n['cohort']}: {n['reason']}" for n in summary["not_built"]) or "no case was graded"
        return "could not test", "no_targeted_case", f"no targeted case was built and graded ({why})"
    gain = sum(_rate(c["arm_b"]) - _rate(c["arm_a"]) for c in targeted)
    if gain < 0 or any(_rate(c["arm_b"]) < _rate(c["arm_a"]) for c in clean):
        return "worse", None, None
    return ("better" if gain > 0 else "no change"), None, None


def build(proposal_id: str, harness: str | None, model: str | None, summary: dict, runs_used: int, cap: int,
          notes: str) -> dict:
    v, code, reason = verdict(summary)
    if v != "could not test" and not any(c["cohort"] == "clean" and c["arm_a"] and c["arm_b"] and c["arm_a"]["graded"]
                                         and c["arm_b"]["graded"] for c in summary["cases"]):
        notes = (notes + "\n" if notes else "") + ("No clean case was graded, so a rule that makes the agent worse "
                                                    "elsewhere cannot show here.")
    return {"proposal_id": proposal_id, "verdict": v, "reason_code": code, "reason": reason, "harness": harness,
            "model": model, **summary, "runs_used": runs_used, "cap": cap, "notes": notes}


def could_not_test(proposal_id: str, code: str, detail: str, runs_used: int = 0, cap: int = 0) -> dict:
    assert code in REASONS, code
    return {"proposal_id": proposal_id, "verdict": "could not test", "reason_code": code, "reason": detail,
            "harness": None, "model": None, "cases": [], "not_built": [], "runs_used": runs_used, "cap": cap,
            "notes": ""}


def markdown(report: dict) -> str:
    lines = [f"# Replay of proposal {report['proposal_id']}", "", f"Verdict: **{report['verdict']}**"]
    if report["reason"]:
        lines.append(f"Reason: {report['reason']}")
    lines += ["", f"Harness: {report['harness']}, model: {report['model']}. Runs used: {report['runs_used']} of {report['cap']}.", ""]
    for c in report["cases"]:
        if not c["check"]:
            lines.append(f"- {c['cohort']} case {c['case_id']}: built, no run")
            continue
        a, b = c["arm_a"], c["arm_b"]
        lines.append(f"- {c['cohort']} case {c['case_id']}: {c['check']['question']} "
                     f"(pass = {c['check']['pass_answer']}). A: {a['passes']} of {a['graded']}, "
                     f"B: {b['passes']} of {b['graded']}. Dropped: {a['dropped']} and {b['dropped']}.")
    lines += [f"- not built, {n['cohort']}: {n['reason']}" for n in report["not_built"]]
    if report["notes"]:
        lines += ["", report["notes"]]
    return "\n".join(lines) + "\n"


def card(report: dict) -> dict:
    """What the proposal card shows and what leaves the machine: the verdict, a reason code and the counts, no text of
    the owner's sessions and no local path (wisen/packets.py, CloudReplay)."""
    def pair(arm):
        return [arm["passes"], arm["graded"]] if arm else [0, 0]

    return {"verdict": report["verdict"], "reason": report["reason_code"],
            "cases": [{"cohort": c["cohort"], "a": pair(c["arm_a"]), "b": pair(c["arm_b"]),
                       "dropped": (c["arm_a"]["dropped"] + c["arm_b"]["dropped"]) if c["arm_a"] else 0}
                      for c in report["cases"]],
            "not_built": len(report["not_built"]), "runs_used": report["runs_used"]}
