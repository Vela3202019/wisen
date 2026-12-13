"""
Replay of an approved proposal (plan step 12). When the owner approves a file proposal, wisen makes the branch,
moves the proposal to `replaying`, and queues a replay job (job.py). The job starts a new Claude Agent SDK session
with the replay skill (SKILL.md) and the tools of tools.py. The agent picks real moments from the owner's past
sessions and wisen builds each as a case (case.py): the session cut right before the user message, the recorded
system prompt and model, a clone of the repo at that time, the recorded answers of the outside tools (shims.py).
Each case runs 5 times with the old harness files and 5 times with the proposal applied, in the original harness
(runners.py: Claude Code or Pi) with every shell call sealed (sandbox.py, hook.py, guard.ts). The agent grades the
runs; code counts the grades into `report.json` and a verdict (report.py); the verdict shows on the proposal's card.
The owner then merges or rejects. Merging is never the replay's.
"""

from wisen import config


def enabled() -> bool:
    """`[replay].enabled` (WISEN_REPLAY): false stops every replay before any model call, and any harness process."""
    return config.get("replay", "enabled", "WISEN_REPLAY", "true").lower() not in ("off", "false", "0", "no")
