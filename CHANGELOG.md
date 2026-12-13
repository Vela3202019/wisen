# Changelog

All notable changes to wisen are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- After a rule merges, wisen runs no model job. Every friction has an id and a
  chain: the Synthesizer says which earlier friction it continues and code
  checks the link. The Observer gets the merged rules to watch, each with the
  yes or no check that its replay locked (full mode in its prompt, search mode
  through the new tool `list_merged_rules_to_watch`), and records when the
  situation came up. Code checks three things for each merged rule (a friction
  of its chain came back, a later proposal sharpened it, watched situations
  right and wrong) and writes its card: "came up N times since the merge: right
  A, wrong B", or "not enough data yet" until 5. `list_past_file_proposals`
  says when a friction came back after a rule. `wisen gardener list` and the
  dashboard's change log show the card. A store migration gives every old
  friction an id and a chain of its own, after a backup of the database. See
  [After the merge](docs/gardener.md#after-the-merge).
- A paired laptop (stage B) gives its Observer the watch list of merged rules
  and counts the watched situations into the rule's card, which goes to the
  server as before. The checks and the pass answers stay on the laptop.

### Removed

- `wisen eval weekly` (the weekly cumulative replay), `wisen eval field`,
  `wisen eval record-exposure` and the plugin's startup hook line for it, the
  two-week measure job and its revert proposal, and the two-week field
  comparison as a verdict. The corrections metric stays only as an alarm line on
  the card. Old proposals may still hold the states `measuring`, `kept` or
  `revert_proposed`.

- An approved file proposal is now replayed before you merge it. Approving makes
  the branch as before and moves the proposal to `replaying`; a replay agent (a
  new Claude Agent SDK session on your subscription, with the replay skill) picks
  moments from your past sessions, builds each from the real session file, and
  runs it 5 times with the old harness files and 5 times with the proposal, in the
  original harness (Claude Code or Pi) with the recorded model. Every shell call is
  sealed: no network, writes only to a scratch folder. The card shows the verdict
  (better, worse, no change, could not test) and the pass counts; merging stays
  yours. `[replay]` in the config sets the cap on runs and can turn it off. See
  [the replay](docs/gardener.md#the-replay).
- One Show proposals / Fold all proposals button hides the entire proposal list
  by default, keeping reflections near the top. The choice persists in the
  current tab; proposal notification links still open the right card.
- Dashboard proposal and pull-request cards fold, remembering their state in
  the current tab. Close card moves unwanted publish cards to the change log,
  with Reopen card to undo it; branches and GitHub pull requests stay untouched.

- A replay eval protocol for Gardener rules. `wisen eval freeze` pins the case
  and config versions; `paired` measures rule impact against a clean set;
  `weekly` checks retention and judge drift; `field` shows the promotion
  verdict alongside observational field evidence.
- Blind human labeling and failure analysis through `wisen eval`:
  `sample-replays`, `sample-turns`, `label-queue`, `label`, `calibrate`,
  `rejudge` and `failures`. See the [replay eval protocol](docs/replay-eval.md).

### Changed

- `list_past_reflections` also returns the core questions of each day (cut at
  120 characters), for the Synthesizer and the chat agent.
- A harness proposal can also start from a core question of the day: `about` may
  be the text of one, and every core question needs an item like a friction.
  Code counts a core question with no item in the trace and in the run line.
- A harness proposal can start from a key moment, not only a friction. The item
  field `friction` is now `about`: a friction title or words from a key moment.
  Every friction that is not resolved needs an item. Code drops an item about
  nothing real, and counts a friction with no item in the trace and in the run
  line. One cost rule replaces "prefer no change": a rule costs one line on
  every turn, so propose it when the friction cost more, or will cost again.
  A migration renames the field in stored Reflections, after a database backup.
- The Synthesizer proposes the harness changes, and the Gardener agent is gone.
  `harness_proposals` replaces `recommendations`: one item for each friction
  that recurs or hurts, with a yes or no and a reason. A change targets a file
  (an exact edit to a `CLAUDE.md`, `AGENTS.md` or skill file), the owner (a
  change in how you work) or the model. The Synthesizer reads the instruction
  files the day's sessions loaded and the past proposals through three new
  tools. Code checks each item (evidence, allow-list, old text once, no
  secret, not proposed before, one open proposal per file) and drops what
  fails; the file edits that pass become proposals, as before. The inbox,
  `wisen gardener list`, the applier, branch and PR, and the two-week
  measurement are unchanged. Stored Reflections are converted once, after a
  backup of the database: each old recommendation becomes an owner item with no
  evidence.
- `wisen gardener run` is removed, with the separate Gardener run and its
  `garden` and `gardener-resume` jobs: the proposals are steps of the synthesis
  job, recorded before the reflection is saved, so a day whose proposals failed
  is retried.
- The Reflection has fewer fields, each with one question: `aha` (the positive
  moment, empty when there was none), `frictions` (new, recurring or resolved,
  with the recurring days), `core_questions` (at most two, tracked across days),
  `yesterday_changes`, `user_mood`, `agent_mood`, `topics` and `recommendations`.
  `tldr`, `synthesis_context`, `insight`, `your_question`, `friction_points`,
  `friction_deltas`, `acted_on_recommendations`, `ignored_recommendations`,
  `mind_map_nodes` and `your_mood` are gone. The model gives `alignment_score`
  only; code sets `alignment_label` from fixed bands (0.85, 0.60 and 0.35).
- Every evidence field (the aha, each friction, each core question, both moods)
  has a `quote` and an `evidence_turn_id`. Code checks that the id is one of the
  day's key moments and that the quote is in it. A friction or core question that
  fails is dropped; the aha and the moods keep their text and lose the evidence.
  The counts go in the Synthesizer trace.
- Stored Reflections, and the result packets of a wisen server, are converted once
  to the new shape when the database opens (`wisen/synthesis/legacy.py`). Evidence
  ids are left empty for old days. A server that receives result packets from a
  laptop on an older version rejects them until the laptop updates.
- The Synthesizer prompt is written in simple English: per-field guidance moved
  into the field descriptions, the writing rules appear once, and the REM and
  neuroscience text is gone. The Observer prompt asks for aha moments.
- The dashboard header shows the titles of the aha, the top friction and the top
  recommendation; the briefing is gone. The chat agent no longer gets a
  `synthesis_context` and reads the reflection through its tools.
- The Synthesizer reads past Reflections through three tools (`list_past_reflections`,
  `search_past_reflections`, `read_past_reflection`) instead of a history block in
  its prompt, and each run saves a trace of its tool calls under
  `~/.wisen/synthesizer-traces/`. Code, not the model, copies
  `acted_on_recommendations` and `ignored_recommendations` from the observation.
- The chat agent reads past Reflections through the same three tools, replacing
  `get_reflection` and `list_reflections`; chat may also read the latest day. The
  list line now shows the two mood labels, and `read_past_reflection` takes
  `YYYY-MM-DD` dates and named fields.
- New Reflections no longer hold `mind_map_edges`, `agent_question`, `config_diffs`,
  `model_usage` or `seven_day_pattern`. Stored Reflections that hold them still load.
- The Observer is given each day's facts, counted by code: per session, the typed
  and agent turns, tool calls, rejections, interruptions, correction words, fast
  follow-ups, prompt length (first third against last), agent hedges and the tools
  and skills used; per day, commits against sessions per repo and the config files
  committed to git. Search mode gets them as `list_sessions` columns and the new
  `read_day_context` kinds `stats` and `config_diff`; full mode gets the session lines
  as one block. They are saved with the day's observation (`wisen observations`).
- The Observer prompt asks for judgment only. It no longer counts rejections, hedges,
  prompt length, tool use, commit volume or config changes (code gives those), no longer
  asks about "2-3 days ago" (it cannot see them), and defines the four correction kinds
  as the detectors do. The search Observer's tools are now `list_sessions`,
  `search_turns`, `read_session_turns` and `read_day_context`.
- Every key moment carries a `turn_id`. Code drops a key moment whose turn the Observer
  was not shown, or whose quote is not in that turn, and counts the drops in the
  Observer trace (now saved in full mode too). `model_usage_observed` and
  `config_changes_observed` are gone from the observation; the Synthesizer gets the
  config changes from the day's facts.

### Fixed

- Claude Code transcripts no longer count the `api-request-blob` copies of earlier
  messages as turns: they doubled tool calls and typed turns and gave a session an
  end time of "now".
- Pi tool output is no longer read as typed turns by the correction detectors, which
  over-counted fast follow-ups. The detector version is now `normalized-v3`.

## [0.3.1] - 2026-11-23

### Changed

- New logo: a sprout, used in the README, the dashboard icons, the
  walkthrough's favicon, the social preview and the README walkthrough GIF.
- The social preview keeps every agent name on one line.
- The demo labels sample approval commands, and the quickstart shows how to read a saved reflection.

### Fixed

- `wisen serve` names the required extra instead of crashing when FastAPI is missing.
- `wisen doctor` reports errors loading API models and shows how to install missing dependencies.
- The Claude Code SessionStart hook works when the plugin path contains spaces.

## [0.3.0] - 2026-11-20

### Added

- `wisen demo` prints a sample reflection and Gardener proposal in a second,
  with no model call and nothing read from your machine.
- `wisen doctor` lists the agent sessions wisen finds per source, whether the
  reflection's and the Gardener's models can run (and the fix when they
  cannot), and the command to run next.

### Fixed

- Installing no longer warns that `pydantic-ai` has no `openai` or
  `anthropic` extra: the package already includes those providers.
- `WISEN_ROOT_DIR` set in `.env` now applies to every agent's history, not
  only to sources read after the model settings load.
- A JSON export whose top level is an array is skipped instead of aborting
  the read.
- `openai-chat:` and `openai-responses:` models report a missing
  `OPENAI_API_KEY` instead of failing at the first call.

### Documentation

- The README starts with `uvx wisen demo` and a three-command quickstart; the
  walkthrough is published on GitHub Pages instead of a file to download.

### Changed

- `wisen synthesize` with no date uses the latest day with sessions in the
  past 14 days when yesterday has none, instead of skipping, and says so.
  With none at all it points at `wisen doctor` and `wisen demo`. It now
  prints how many sessions it reads per source and how long the run took.
- Chat and the Gardener run on your Claude Pro/Max subscription through the
  Claude Agent SDK (`claude-sdk:sonnet`) when no model is configured and
  `OPENAI_API_KEY` is unset, so a subscription alone covers the reflection,
  chat and the Gardener. A configured API model works as before. Evals stay
  on the API model. They skip with one line only when neither a key nor a
  logged-in `claude` CLI is available, and the Gardener's replay judges each
  draft on the same model, so a subscription alone also covers it. A stage-B
  server's chat uses `WISEN_CHAT_MODEL` when it is set, and otherwise the
  Gardener's model (a configured API model and its key, else the
  subscription), but only while its mailbox holds a single account: with
  more, chat, the Gardener and synthesis refuse
  `claude-sdk:`/`claude-cli:` even when they are configured, and need API
  models.

## 0.2.1 - 2026-11-12

Never tagged or published to PyPI; its changes first ship in 0.3.0.

### Changed

- Synthesis runs on your Claude Pro/Max subscription by default
  (`claude-cli:sonnet`, via the Claude Code CLI). Chat and the Gardener keep
  using `WISEN_MODEL`, and without its API key they skip with one line naming
  the key instead of failing.

## [0.2.0] - 2026-11-11

First release published to PyPI (`pipx install wisen`).

### Added

- Claude Code plugin and marketplace: session-start hint, `/wisen:proposals`,
  `/wisen:reflect` and `/wisen:setup`.
- `wisen gardener reset` returns failed proposals to the inbox.
- Hover and keyboard tooltips on the dashboard's hill charts.

### Fixed

- Plugin setup verifies without running a synthesis and never overwrites an
  existing config.
- The Gardener runs git at the work tree, so the applier guard ignores the
  worker's current directory.
- The worker uploads the subscription usage packet again, so the dashboard
  panel comes back.

### Changed

- Tags publish to PyPI through trusted publishing and create a GitHub Release.
- CI runs the full test suite with pytest on Python 3.11 and 3.12; pre-commit
  and Dependabot are set up.
- Security policy, code of conduct, changelog, issue and PR templates, and a
  README that leads with a demo.

## [0.1.0] - 2026-10-29

First release.

### Added

- Connectors for Claude Code, Codex, Cursor, opencode, Gemini CLI, Pi, generic
  exports and git commits, read into one session shape.
- Daily reflection synthesis (Observer and Synthesizer): moods, friction
  points, one insight and recommendations; quiet days are skipped.
- Chat agent that searches reflections, transcripts and configs before it
  answers, served over SSE by `wisen serve`.
- The Gardener: proposes small edits to `CLAUDE.md`, `AGENTS.md` and skill
  files as git branches you approve, then measures them and proposes a revert
  if things got worse.
- Local SQLite store (`~/.wisen/wisen.db`), replacing MongoDB, and a durable
  SQLite job engine.
- Optional self-hosted server: dashboard, approval inbox, device pairing, Web
  Push and a Telegram bot, fed only through a typed egress gate that masks
  secrets and caps text length.
- Voice briefing through LiveKit (`[voice]` extra).
- Any pydantic-ai model; synthesis can run on a Claude subscription through
  `claude -p`.
- `wisen` CLI: `synthesize`, `serve`, `export`, `eval`, `egress` and more.

[Unreleased]: https://github.com/Vela3202019/wisen/compare/v0.3.1...HEAD
[0.3.1]: https://github.com/Vela3202019/wisen/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Vela3202019/wisen/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Vela3202019/wisen/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Vela3202019/wisen/releases/tag/v0.1.0
