"""
`wisen demo`: what a day with wisen looks like, in a few seconds, with no model
call and nothing read from this machine. The day below is made up; its shape
is the real Reflection and the real file proposal (`wisen gardener list`).
"""
import textwrap

from wisen.synthesis.schema import Reflection

SAMPLE_REFLECTION = {
    "date": "2026-07-20",
    "aha": {
        "title": "One CLAUDE.md line beats four chat corrections",
        "detail": "You fixed the same habit four times this week. Each fix lasted one session, "
                  "because none of them reached CLAUDE.md.",
        "quote": "stop writing summary comments",
        "evidence_turn_id": "9c41d07ab2e35f10",
    },
    "frictions": [{
        "kind": "missing-skill",
        "title": "Summary comments removed by hand again",
        "detail": "You removed agent-written summary comments in 3 of today's 4 Claude Code sessions.",
        "quote": "stop writing summary comments",
        "evidence_turn_id": "9c41d07ab2e35f10",
        "status": "recurring",
        "recurring_days": ["2026-07-17", "2026-07-18", "2026-07-19"],
        "friction_id": "2026-07-20-f1",
        "chain_id": "2026-07-17-f1",
        "continues_friction_id": "2026-07-19-f1",
        "continues_friction_quote": "stop writing summary comments",
    }],
    "core_questions": [{
        "question": "Why does the agent keep doing something I already said no to?",
        "why_now": "The same correction came back in 3 sessions today.",
        "first_seen": "2026-07-17",
        "status": "continuing",
        "quote": "again: no summary comments above functions",
        "evidence_turn_id": "4be7a1c93d02f685",
    }],
    "yesterday_changes": [],
    "user_mood": {
        "label": "iterating",
        "summary": "Steady progress on the billing API, slowed by the same correction over and over.",
        "quote": "again: no summary comments above functions",
        "evidence_turn_id": "4be7a1c93d02f685",
    },
    "agent_mood": {
        "label": "confident",
        "summary": "Fast and willing, but it forgets corrections between sessions.",
        "quote": "Added a summary comment to 6 of the 9 functions",
        "evidence_turn_id": "e02d6f8a17b94c35",
    },
    "topics": [
        {"topic": "billing API", "weight": 0.9, "is_new": False},
        {"topic": "code comments", "weight": 0.6, "is_new": True},
        {"topic": "flaky tests", "weight": 0.4, "is_new": False},
    ],
    "alignment_score": 0.62,
    "alignment_label": "mild-friction",
    "harness_proposals": [{
        "friction": "Summary comments removed by hand again",
        "needs_change": True,
        "reason": "The friction shows on four days. A rule in CLAUDE.md reaches every session, and a correction in chat reaches one.",
        "target": "file",
        "target_file": "billing:CLAUDE.md",
        "scope_reason": "Every task in this repo writes functions, so every turn needs the rule.",
        "evidence": [{"date": "2026-07-20", "quote": "stop writing summary comments"}],
    }, {
        "friction": "Summary comments removed by hand again",
        "needs_change": True,
        "reason": "You give the rule in chat after the agent has started, so it applies to one session only.",
        "target": "owner",
        "change": "Give the style rules in the first message of a session.",
        "evidence": [{"date": "2026-07-20", "quote": "again: no summary comments above functions"}],
    }],
}

SAMPLE_PROPOSAL = {
    "id": "3f9a2c1d84b7e05a6cd91f2b7e4a8c63",
    "target": "~/code/billing/CLAUDE.md",
    "rationale": "You removed summary comments by hand on four days; one line here "
                 "makes every session follow it.",
    "eval_summary": "Replay on 4 eval and 6 clean-set cases: pass rate 25% → 100%; clean set "
                    "100% → 100%. Meets the accept rule (pass rate rises, clean set holds): yes.",
    "diff": (
        "--- a/CLAUDE.md\n"
        "+++ b/CLAUDE.md\n"
        "@@ -3,3 +3,4 @@\n"
        " ## Style\n"
        " - Prefer small, focused functions.\n"
        " - Run `pnpm test` before you say a change is done.\n"
        "+- Don't add summary comments above functions.\n"
    ),
}


def _wrap(text: str, indent: str = "    ") -> str:
    return textwrap.fill(text, width=88, initial_indent=indent, subsequent_indent=indent)


def render() -> str:
    r = Reflection.model_validate(SAMPLE_REFLECTION)
    p = SAMPLE_PROPOSAL
    friction = r.frictions[0]
    file_item, owner_item = r.harness_proposals
    lines = [
        "wisen demo: a sample day. No model calls, nothing read from your machine.",
        "",
        f"1. The reflection  ({r.date}; `wisen synthesize`)",
        "",
        f"  You     {r.user_mood.label}",
        _wrap(r.user_mood.summary),
        f"  Agent   {r.agent_mood.label}",
        _wrap(r.agent_mood.summary),
        f"  Alignment {r.alignment_score:.2f} ({r.alignment_label})",
        "",
        "  Aha",
        _wrap(f"{r.aha.title}. {r.aha.detail}"),
        f"  Friction ({friction.kind}, {friction.status})",
        _wrap(f"{friction.detail} \"{friction.quote}\""),
        f"  Harness proposal (file {file_item.target_file})",
        _wrap(file_item.reason),
        f"  Harness proposal ({owner_item.target}: a change in how you work)",
        _wrap(owner_item.change),
        "",
        "2. The file proposal that code made from it  (`wisen gardener list`)",
        "",
        f"  {p['id']}  proposed  {p['target']}",
        _wrap(p["rationale"]),
        _wrap(p["eval_summary"]),
        "",
        *(f"    {line}" for line in p["diff"].splitlines()),
        "",
        "3. You decide",
        "",
        "  Example commands only; this demo does not create a proposal.",
        f"  wisen gardener approve {p['id']}",
        "      makes a git branch with the change; you merge it when you choose",
        f"  wisen gardener reject {p['id']} --note \"why\"",
        "      the note reaches the Synthesizer's next run",
        "",
        "Try it on your own sessions:",
        "  wisen doctor       what wisen finds on this machine, and the next command to run",
        "  wisen synthesize   your latest day's reflection (needs `claude` logged in, or an API key)",
    ]
    return "\n".join(lines)


def main() -> None:
    print(render())
