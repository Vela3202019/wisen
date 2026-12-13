"""
The check of one proposed edit to an instruction file, and the draft it makes.

The Synthesizer writes the edit (`old_text`, `new_text`, wisen/synthesis/schema.py).
Code checks it here, completely (Rule 2 of the harness design): a target is on the
allow-list, `old_text` appears once, the diff holds no secret, email address or
absolute path, the same change was not proposed before, and the file has no open
proposal. A refused edit raises `DraftRefused` with a short `code`, which the
Synthesizer's trace counts (wisen/synthesis/harness.py).

The files are read through `LocalFiles` (this machine's repos and home dir) or
`SnapshotFiles` (the server: the text that laptops uploaded), both in
wisen/gardener/targets.py. What happens to a draft after this check (the replay,
the proposal, the approval, the branch) is wisen/gardener/loop.py.
"""
from pydantic import BaseModel

from wisen.gardener.git import GitError
from wisen.gardener.targets import LocalFiles, Refused, SnapshotFiles
from wisen.redact import PLACEHOLDERS, redact

MAX_DIFF = 20_000   # the proposal packet's cap on a diff (wisen/packets.py)


class DraftRefused(Exception):
    """The edit failed a check. `code` names the check, for the trace."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Draft(BaseModel):
    """A checked edit, ready to become a proposal."""
    target: str
    diff: str
    base_blob: str | None
    rationale: str
    evidence: list[str]
    current: str | None
    proposed: str
    device_id: str | None = None   # drafted from this laptop's snapshot (the server): it applies it
    chain_id: str | None = None    # the friction chain that the proposal is made from (wisen/synthesis/harness.py)


def change_lines(diff: str) -> str:
    """What a diff adds and removes, without the headers and hunk positions, so
    two diffs of one change compare equal however the file moved around it."""
    return "\n".join(line for line in diff.splitlines()
                     if line[:1] in "+-" and not line.startswith(("+++", "---")))


def describe(p: dict) -> str:
    """One past proposal, for the model: what it was, and what became of it."""
    what = p["state"]
    if p["decision"] == "rejected":
        what += f"; the owner's note: {p['note'] or '(none)'}"
    if p["merged_at"]:
        what += f"; merged {p['merged_at'][:10]}"
    if p.get("came_back"):
        what += f"; the friction came back after this rule, on {', '.join(p['came_back'])}"
    lines = [f"- {p['target']} ({p['created_at'][:10]}): {what}",
             f"  rationale: {p['payload'].get('rationale', '')}"]
    lines += [f"  {line}" for line in change_lines(p["payload"].get("diff", "")).splitlines()]
    return "\n".join(lines)


def draft_edit(files: LocalFiles | SnapshotFiles, open_targets: set[str],
               proposed: dict[tuple[str, str], dict], target: str, old_text: str, new_text: str,
               rationale: str, evidence: list[str]) -> Draft:
    """The draft of one edit, or `DraftRefused`. `open_targets` holds the files that already have a
    proposal waiting or being applied, and gains this one: a second edit to it in the same run is
    refused. `proposed` holds every past change by file and changed lines (wisen/gardener/loop.py)."""
    try:
        t = files.open(target)
        current = t.current()
    except Refused as e:
        raise DraftRefused("target_refused", str(e)) from None
    except (GitError, OSError, UnicodeDecodeError) as e:
        raise DraftRefused("file_unreadable", f"could not read {target}: {e}") from None
    if t.name in open_targets:
        raise DraftRefused("file_has_open_proposal", f"{t.name} already has a proposal waiting or being applied")
    if old_text:
        if current is None:
            raise DraftRefused("old_text_not_once", f"{t.name} does not exist; use an empty old_text to create it")
        if current.count(old_text) != 1:
            raise DraftRefused("old_text_not_once", f"old_text must appear exactly once in {t.name}; "
                                                    f"it appears {current.count(old_text)} times")
        text = current.replace(old_text, new_text, 1)
    else:
        if current is not None:
            raise DraftRefused("old_text_not_once", f"{t.name} exists; give the old_text to replace")
        text = new_text
    if text == current:
        raise DraftRefused("no_change", "the change changes nothing")
    try:
        diff = t.diff(current, text)
        blob = t.base_blob(current)
    except GitError as e:
        raise DraftRefused("diff_failed", f"could not build the diff: {e}") from None
    if redact(diff) != diff:
        raise DraftRefused("secret_or_path", "the change holds a secret, an email address or an absolute path")
    added = "\n".join(line for line in change_lines(diff).splitlines() if line.startswith("+"))
    if isinstance(files, SnapshotFiles) and (held := [p for p in PLACEHOLDERS if p in added]):
        # The server reads files redacted; a changed line holding a
        # placeholder would write it over the real value.
        raise DraftRefused("placeholder", f"a line the change writes holds {', '.join(held)}, a placeholder "
                                          "for text that the server cannot see")
    if p := proposed.get((t.name, change_lines(diff))):
        raise DraftRefused("same_change_before", f"this same change to {t.name} was already proposed on "
                                                 f"{p['created_at'][:10]} ({p['state']})")
    if len(diff) > MAX_DIFF:
        raise DraftRefused("too_large", f"the change is over {MAX_DIFF} characters as a diff")
    open_targets.add(t.name)
    return Draft(target=t.name, diff=diff, base_blob=blob, rationale=rationale, evidence=evidence,
                 current=current, proposed=text, device_id=t.device_id)
