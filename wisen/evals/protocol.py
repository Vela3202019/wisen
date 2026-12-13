"""Persist promotion evidence: the replay gate of a proposal."""
import json
from datetime import UTC, datetime
from pathlib import Path

from wisen.evals.manifest import (
    Manifest,
    _private_open,
    require_claude_target,
)
from wisen.gardener.applier import git_row
from wisen.store import SqliteStore


def write_report(path: Path, report: dict) -> None:
    with open(path, "x", encoding="utf-8", opener=_private_open) as output:
        json.dump(report, output, indent=2)


def summary(report: dict) -> dict:
    return {key: value for key, value in report.items() if key != "case_results"}


def record_gate(store: SqliteStore, manifest: Manifest, report: dict) -> dict:
    applied = git_row(store, manifest.proposal_id)
    if report.get("holdout") or report.get("manifest") != manifest.digest() or applied is None:
        raise ValueError("the gate requires a non-holdout report for an applied proposal")
    require_claude_target(applied["path"], home=bool(applied["git_dir"]))
    if manifest.proposed.blob != applied["new_blob"] or any(entry.cumulative_project_files for entry in manifest.cases):
        raise ValueError("the gate requires the proposal's frozen Git variant, not a cumulative check")
    meets = report["meets_rule"]
    decision = "promote" if meets is True else "hold" if meets is False else "insufficient_evidence"
    at = datetime.now(UTC).isoformat()
    gate = {"decision": decision, "at": at, **summary(report)}
    with store.transaction() as conn:
        conn.execute("""
            INSERT INTO proposal_measures (proposal_id, user_id, verdict, reason, result, at, replay_gate)
            VALUES (?, ?, 'pending', '', '{}', ?, ?)
            ON CONFLICT (proposal_id) DO UPDATE SET replay_gate=excluded.replay_gate
            WHERE proposal_measures.user_id=excluded.user_id
        """, (manifest.proposal_id, store.user_id, at, json.dumps(gate)))
    return gate
