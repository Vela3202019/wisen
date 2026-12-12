"""
What happens to a proposal to change an instruction file, under human approval. The
Synthesizer writes the edit (wisen/synthesis/harness.py checks it); wisen may change only
CLAUDE.md, AGENTS.md and skill files, always as a git branch you merge
(docs/plan/cloud-architecture.md §5).

  drafts.py   the check of one proposed edit, and the draft it makes
  targets.py  the allow-list, and where each file lives (wisen's home repo too)
  git.py      git plumbing that never touches your checkout
  applier.py  approved proposal -> one commit on one branch; merge detection
  loop.py     the replay, the recording of proposals, and the durable jobs: apply, measure
"""
