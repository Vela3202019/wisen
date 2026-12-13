"""
A stand-in for the replay agent, for the tests of the proposal flow that are not about the replay itself. With it
an approval runs the whole way (branch, `replaying`, the replay job) without a model call, a sandbox or a scratch
folder in the owner's home. `install` must run before any test drains a job engine (a direct run of a test script
has no other guard: replay is on unless the environment says otherwise).
"""
import hashlib
import os
from pathlib import Path

from wisen.replay import job, report


def install(tmp: Path) -> None:
    os.environ["WISEN_REPLAY"] = "true"   # tests/conftest.py switches replay off for every pytest run
    os.environ["WISEN_REPLAY_DIR"] = str(tmp / "replays")
    os.environ.pop("ANTHROPIC_API_KEY", None)

    async def fake_agent(replay) -> dict:
        replay.written = report.could_not_test(replay.proposal_id, "no_report", "fake replay agent in a test")
        return {}

    job.run_agent = fake_agent


async def applied(proposals, proposal_id: str, request_id: str, actor: str):
    """approved -> replaying -> applied, the two moves that one `approved -> applied` was before the replay step."""
    await proposals.transition(proposal_id, "approved", "replaying", request_id=request_id, actor=actor)
    token = hashlib.sha256(request_id.encode()).hexdigest()[:32]
    return await proposals.transition(proposal_id, "replaying", "applied", request_id=f"replayed:{token}",
                                      actor="replay")
