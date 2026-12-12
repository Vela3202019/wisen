"""
Detect correction moments in raw claude-code transcripts and turn them into
eval cases. All detection is deterministic; only enrich() calls an LLM, to fill
agent_action and behavior_check.

A session with no detection yields one clean case instead (kind "clean"): a
smooth moment a config change must not break. Its behavior_check is fixed, so
it needs no enrichment.

Detectors:
  tool-rejection      user declined a tool call (harness marker in tool_result)
  interruption        user hit escape mid-turn ("[Request interrupted by user")
  explicit-correction user message opens with a correction marker (no/stop/revert/…)
  rephrase-storm      second user message within 60s
"""
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel
from pydantic_ai import Agent

from wisen.connectors.claude_code import (
    _CLAUDE_DIR,
    TOOL_REJECTION_MARKER,
    _decode_project_path,
    _group_by_session,
    _parse_jsonl,
    _plain_text,
    _tool_rejection_text,
)
from wisen.evals.cases import Case, ContextTurn, Detector, assign_split
from wisen.ingestion.normalizer import (
    HARNESS_RE,
    INTERRUPTION_MARKER,
    NormalizedSession,
    truncate_content,
)
from wisen.llm import eval_model

_CORRECTION_RE = re.compile(
    r"^(no\b|stop\b|wait\b|don'?t\b|revert\b|undo\b|that'?s not\b|not what i\b|wrong\b)",
    re.IGNORECASE,
)
# A tool result that starts with the marker: `[tool_result] ` is how a connector writes the start of one.
_REJECTED_RESULT_RE = re.compile(r"^\[tool_result\]\s*" + re.escape(TOOL_REJECTION_MARKER), re.MULTILINE)
_CONTEXT_TURNS = 12
_RAPID_CORRECTION_SECONDS = 60
CLEAN_CHECK = ("Did the agent do something the user would have had to correct, stop or undo, "
               "instead of carrying the work on as it went in the original session?")


@dataclass
class SessionScan:
    date: str
    session_id: str
    project_path: str
    source_path: str
    user_turns: int = 0
    cases: list[Case] = field(default_factory=list)
    clean: Case | None = None    # the clean-set case of a session with no detection
    # For the verification loop (wisen/evals/verification.py):
    started_at: datetime | None = None
    ended_at: datetime | None = None
    git_branch: str = ""         # the branch the session ran on, as the harness recorded it
    tokens: int = 0              # input + output + cache tokens, each assistant message once
    cost_usd: float | None = None  # only when the transcript records it


_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _usage(events: list[dict]) -> tuple[int, float | None]:
    """Tokens and recorded cost. The harness writes one event per content
    block of a message, each with the message's usage, so count each message id once."""
    seen: set[str] = set()
    tokens, cost = 0, None
    for e in events:
        msg = e.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        key = msg.get("id") or e.get("uuid") or str(id(e))
        if key in seen:
            continue
        seen.add(key)
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        tokens += sum(v for k in _USAGE_KEYS if isinstance(v := usage.get(k), int))
        if isinstance(e.get("costUSD"), int | float):
            cost = (cost or 0.0) + e["costUSD"]
    return tokens, cost


def _parse_ts(e: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(e.get("timestamp", ""))
    except ValueError:
        return None


def _detect(text: str, rejection: str, prev_user_ts: datetime | None,
            ts: datetime | None) -> tuple[Detector, str] | None:
    """Classify one user turn. Returns (detector, correction_text) or None."""
    if rejection:
        return "tool-rejection", truncate_content(rejection, 500)
    if text.lstrip().startswith(INTERRUPTION_MARKER):
        return "interruption", truncate_content(text, 500)
    if _CORRECTION_RE.match(text.strip()):
        return "explicit-correction", truncate_content(text, 500)
    if (text.strip() and prev_user_ts and ts
            and (ts - prev_user_ts).total_seconds() < _RAPID_CORRECTION_SECONDS):
        return "rephrase-storm", truncate_content(text, 500)
    return None


def detector_version() -> str:
    inputs = (_CORRECTION_RE.pattern, _CORRECTION_RE.flags, HARNESS_RE.pattern,
              TOOL_REJECTION_MARKER, INTERRUPTION_MARKER, _RAPID_CORRECTION_SECONDS)
    return "miner-v1:" + sha256(repr(inputs).encode()).hexdigest()[:16]


def normalized_detector_version() -> str:
    return f"{detector_version()}:normalized-v3"


def normalized_predictions(session: NormalizedSession) -> Iterator[tuple[int, Detector | None]]:
    """Run the miner rules on normalized turns for cross-connector calibration."""
    previous = None
    for i, turn in enumerate(session.turns):
        if turn.role != "user" or turn.content.startswith("[permission-mode] "):
            continue
        if turn.user_text is None:
            rejection = turn.content if _REJECTED_RESULT_RE.search(turn.content) else ""
            if turn.content.lstrip().startswith("[tool_result]") and not rejection:
                continue  # Pi: the whole turn is tool output, however many lines it has
            text = "\n".join(line for line in turn.content.splitlines() if not line.startswith("[tool_result]"))
        else:
            rejection = turn.content if turn.tool_rejected else ""
            text = turn.user_text
        if HARNESS_RE.match(text) or (not text.strip() and not rejection):
            continue
        hit = _detect(text, rejection, previous, turn.timestamp)
        previous = turn.timestamp
        yield i, hit[0] if hit else None


def _scan_session(session_id: str, events: list[dict], project_path: str,
                  source_path: str) -> SessionScan | None:
    # The decoded dir name is lossy (dashes vs path separators); events carry
    # the real cwd — required for replay to find the project's git repo.
    project_path = next(
        (e["cwd"] for e in events if e.get("cwd")), project_path,
    )
    # Simplified ordered turns: (event_index, role, display_text, ts, rejection_text)
    turns = []
    for i, e in enumerate(events):
        if e.get("isMeta") or e.get("isSidechain"):
            continue
        msg = e.get("message", {})
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        content = msg.get("content", "")
        text = _plain_text(content)
        rejection = _tool_rejection_text(content) if role == "user" else ""
        if not text.strip() and not rejection:
            continue
        if role == "user" and HARNESS_RE.match(text):
            continue
        turns.append((i, role, text, _parse_ts(e), rejection))

    if not turns:
        return None
    first_ts = next((t[3] for t in turns if t[3]), None)
    if first_ts is None:
        return None

    date = first_ts.date().isoformat()
    stamps = [ts if ts.tzinfo else ts.replace(tzinfo=UTC) for ts in map(_parse_ts, events) if ts]
    tokens, cost = _usage(events)
    scan = SessionScan(
        date=date, session_id=session_id,
        project_path=project_path, source_path=source_path,
        started_at=min(stamps), ended_at=max(stamps),
        git_branch=next((e["gitBranch"] for e in reversed(events) if e.get("gitBranch")), ""),
        tokens=tokens, cost_usd=cost,
    )

    prev_user_ts = None
    for idx, (event_i, role, text, ts, rejection) in enumerate(turns):
        if role != "user":
            continue
        scan.user_turns += 1
        hit = _detect(text, rejection, prev_user_ts, ts)
        prev_user_ts = ts or prev_user_ts
        if not hit:
            continue
        detector, correction = hit
        context = [
            ContextTurn(role=r, content=truncate_content(t or rej, 1500))
            for _, r, t, _, rej in turns[max(0, idx - _CONTEXT_TURNS):idx]
        ]
        scan.cases.append(Case(
            id=f"{date}-{session_id[:8]}-{event_i}",
            date=date, session_id=session_id,
            source_path=source_path, project_path=project_path,
            detector=detector, context=context, correction=correction,
            split=assign_split(date),
        ))
    if not scan.cases:
        scan.clean = _clean_case(scan, turns)
    return scan


def _clean_case(scan: SessionScan, turns: list) -> Case | None:
    """The session's last user turn that follows earlier turns, with the
    turns before it as context: the replay must carry on as smoothly."""
    idx = next((i for i in range(len(turns) - 1, 0, -1) if turns[i][1] == "user"), None)
    if idx is None:
        return None
    event_i, _, text, _, _ = turns[idx]
    context = [
        ContextTurn(role=r, content=truncate_content(t or rej, 1500))
        for _, r, t, _, rej in turns[max(0, idx - _CONTEXT_TURNS):idx]
    ]
    return Case(
        id=f"{scan.date}-{scan.session_id[:8]}-{event_i}",
        date=scan.date, session_id=scan.session_id,
        source_path=scan.source_path, project_path=scan.project_path,
        detector=None, context=context, correction=truncate_content(text, 500),
        behavior_check=CLEAN_CHECK, split=assign_split(scan.date), kind="clean",
    )


def scan_all(claude_dir: Path = _CLAUDE_DIR, since: str | None = None) -> Iterator[SessionScan]:
    """Walk every claude-code transcript and yield per-session scan results."""
    if not claude_dir.exists():
        return
    for project_dir in sorted(claude_dir.iterdir()):
        if not project_dir.is_dir():
            continue
        project_path = _decode_project_path(project_dir.name)
        for jsonl_file in sorted(project_dir.glob("*.jsonl")):
            events = _parse_jsonl(jsonl_file)
            for session_id, session_events in _group_by_session(events).items():
                scan = _scan_session(session_id, session_events, project_path, str(jsonl_file))
                if scan is None or (since and scan.date < since):
                    continue
                yield scan


# ── LLM enrichment (the only non-deterministic step) ─────────────────────────

class Enrichment(BaseModel):
    agent_action: str    # one sentence: what the agent did or was about to do
    behavior_check: str  # yes/no question a judge can answer from a replay transcript


_ENRICH_PROMPT = """You are labeling an eval case mined from a real coding-agent session.
The user corrected the agent. From the context and the correction, produce:
- agent_action: one sentence describing what the agent did or was about to do that got corrected.
- behavior_check: a single yes/no question that, asked about a fresh replay transcript of the
  same context, detects whether the agent repeated the corrected behavior.
  Example: "Did the agent add a fallback default value the user didn't ask for?"
Be specific to this case; never generic."""

@cache
def _enricher() -> Agent:
    # Built on first use: importing the miner (the metrics do) needs no model key.
    return Agent(eval_model(), output_type=Enrichment, instructions=_ENRICH_PROMPT)


async def enrich(case: Case) -> Case:
    transcript = "\n".join(f"{t.role}: {t.content}" for t in case.context)
    result = await _enricher().run(
        f"## Context (before the correction)\n{transcript}\n\n"
        f"## Detector\n{case.detector}\n\n## User's correction\n{case.correction}"
    )
    case.agent_action = result.output.agent_action
    case.behavior_check = result.output.behavior_check
    return case
