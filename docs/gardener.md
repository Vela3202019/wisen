# Harness proposals

The Synthesizer, the model that writes each day's reflection, also proposes
changes to the instructions your coding agents read. Code checks each proposal.
The ones that pass wait for your approval, and an approval becomes a git branch
you merge yourself.

This used to be a separate agent, the Gardener. It read only the recent
frictions, so its edits fitted those frictions and nothing else. The
Synthesizer sees the whole day and the past reflections, and one agent costs
less than two. The word "Gardener" now names the part that applies a
proposal and checks it after the merge: `wisen gardener list`, the applier, and the `wisen/gardener/`
branches.

## What the Synthesizer writes

`harness_proposals` in the reflection holds one item for each friction of the
day that is not resolved, and one for each key moment where you stated a rule
or found a root cause. The field `about` names the friction title or the key
moment quote. Each item says whether a change would help, and what the friction
cost. A rule costs one line on every turn, so the Synthesizer proposes it when
the friction cost more than that, or will cost it again. Code drops an item
about nothing real, and counts a friction with no item in the trace. An item
that wants a change has one of three targets:

- **A harness file.** An exact edit to a `CLAUDE.md`, an `AGENTS.md` or a skill
  file, with the reason the scope of that file fits, and dated evidence.
  Code turns it into a proposal (below).
- **The owner.** A change in how you work with your agents: how you word a
  request, when you step in, what you give up front. It has no file and no
  branch. The dashboard shows it, and the next night's reflection checks
  whether it happened (`yesterday_changes`).
- **The model.** Use a different model or effort setting for one kind of work.
  It is shown and followed up like an owner change.

The Synthesizer reads the files and the past proposals through three tools:

| Tool | Returns |
|---|---|
| `list_instruction_files_loaded` | The files each harness of the day's sessions reads, by project: Claude Code reads `CLAUDE.md`, Codex and opencode read `AGENTS.md`, plus skills. Missing files are marked. On the server, which holds no sessions, every uploaded file. |
| `read_instruction_file` | The current text of one file. |
| `list_past_file_proposals` | The past file proposals with what became of them: your rejection note, the merge date, the days on which a friction of its chain came back after the merge, and the lines changed. |

It also reads past reflections through `list_past_reflections`,
`search_past_reflections` and `read_past_reflection`; owner and model changes
are in their `harness_proposals`.

The prompt tells the Synthesizer what each file is for. The home `CLAUDE.md`
or `AGENTS.md` is read on every turn of every session, so it takes only rules
that hold for all your work. A repo's file takes only what every task there
needs, and a shared team repo only what every contributor needs. A skill is
read for one kind of task, so procedures go there. It also tells the
Synthesizer how to avoid fitting a change to one case: write the rule behind
the friction, prefer no change, read the file first, keep it small, and never
write a rule about wisen's own pipeline. Whether a friction is recurring or
severe is the model's judgment, stated in `reason`. Code does not count days,
so a severe problem does not wait for a second day.

## What code checks

Each item that asks for a change is checked completely, before anything is
stored. An item that fails is dropped and counted by reason in the trace
(`~/.wisen/synthesizer-traces/`). The reflection still saves.

- **Evidence.** Each quote must be in the reflection of the day it names. For
  today that is one of the day's key moments, or a quote of the reflection
  itself. For a past day it is a quote in that day's stored reflection.
- **For a file edit,** the same checks the Gardener's draft check made: the
  target is on the allow-list (`CLAUDE.md`, `AGENTS.md` and skill files only,
  never repo code, settings or MCP config), the old text appears exactly once,
  the change holds no secret, email address or absolute path, it is not the
  same change as one proposed before (in any state), and the file has no other
  open proposal. The allow-list is also checked again by the applier after
  approval, so a proposal naming any other path is refused even then.

The exact edit lives in the proposal's diff, once. The item kept in the
reflection has no old or new text.

## From proposal to branch

The loop is propose, approve, apply as a branch, replay, then code checks after the merge:

1. The synthesis job replays each passing edit against the cases mined from
   your history (when there are any), then records it as a proposal that
   carries the diff, a rationale and dated evidence quotes. It reaches you in
   the dashboard's approval inbox when paired, or through
   `wisen gardener list` when not. The proposals are recorded before the
   reflection is saved, so they arrive with the morning reflection.
2. You approve, reject with a note, or let it expire after 7 days. The note
   reaches the Synthesizer the next night through `list_past_file_proposals`.
3. An approval becomes a git branch (`wisen/gardener/<proposal id>`) on your
   laptop, and the proposal moves to `replaying` (see [The replay](#the-replay)).
4. When the replay ends, the card shows its verdict and the branch's diff. With
   a server it also has a **Push & create PR** button: the laptop pushes that
   one branch to the repo's remote and opens a pull request with the `gh` CLI
   (title, rationale and evidence in the description), and the card shows the
   link. wisen never pushes to, or merges into, a default branch; merging is
   yours.
5. After a merge, no model job runs. Code reads the nightly run's data and
   writes a card (see [After the merge](#after-the-merge)).

## After the merge

Wisen sets no timer and starts no job when you merge a rule. Each night two
model steps that run anyway write the data, and code reads it:

- **Friction chains.** Every friction has an id (`<date>-f<position>`) and a
  chain. When the Synthesizer writes a friction it searches the past
  reflections and says which earlier friction it continues, with a quote of it,
  or leaves it empty for a new one. Code checks that the id exists and that the
  quote is in that friction, and removes a link that fails. Each proposal records
  the chain of the friction it was made from.
- **Watched situations.** The Observer is given the merged rules, each with the
  yes or no behavior check that the rule's replay locked (full mode in its
  prompt, search mode through `list_merged_rules_to_watch`). When the situation
  comes up it records the turn, a quote and its answer. Code checks the turn
  and the quote, and counts the answer as right or wrong with the locked pass
  answer, which the Observer never sees. A rule whose replay locked no check is
  not watched, and its card says so.

Code runs three checks for each merged rule: a friction of its chain showed up
after the merge (the rule failed at least once); a later proposal was made for
the same chain (the loop reacted); and how often the watched situation came up,
right and wrong. The card reads "Came up N times since the merge: right A,
wrong B", or "Not enough data yet" until the situation has come up 5 times.
There is no fixed period. No linked friction with no watched situation means
"not enough data", never "fixed". The card shows an alarm line if corrections
per 100 turns rose by more than 25% (7-day medians). It is not a verdict.

If a friction comes back, `list_past_file_proposals` says so on the rule's
line, and the Synthesizer sharpens that rule instead of adding a second one.
Nothing is reverted automatically. The card is in `wisen gardener list` and, with
a server, in the dashboard's change log. Old stored frictions got an id and a
chain of their own in a store migration (the database was copied first); no link
was invented for them.

On a paired laptop in stage B the Observer runs on the laptop, so the laptop
builds the watch list from its own store (it applied, replayed and merged the
rule, so it holds the locked checks) and keeps the watched situations and the
pass answers at home. Checks 1 and 2 need every Reflection and every proposal,
and the server holds them (the laptop receives only some), so for a rule the
server drafted the server runs them, with the same code as a single laptop
(`after_merge.chain_checks`). The laptop sends check 3 as counts (right, wrong,
whether the rule is watched), the day of the merge and the alarm line, in an
`after_merge` packet; no text of a session, and the observation packet still has
no field for a watched situation. The server writes the card when the dashboard
reads it, so a Reflection that arrives later shows without a new packet. The
card says where each check ran: "ran on the server, on every day it holds; check
3 ran on the laptop" or, on a single laptop, "ran on this machine, on the days it
holds". If the server lacks a piece of data (no merge time, or the proposal
itself), checks 1 and 2 say "incomplete", never "no friction".

## The replay

Your approval is also the yes to test the change. The laptop starts a new Claude
Agent SDK session on your subscription (`ANTHROPIC_API_KEY` must not be set: a
replay never bills a key), with the [replay skill](../wisen/replay/SKILL.md) as its
only instructions and no setting, skill or hook of yours. The agent picks cases
from your history: the turns the proposal's evidence quotes (targeted) and 2 or 3
turns where the agent did well and nobody corrected it (clean). For each case it
writes one yes or no behavior check, which locks before any run. wisen builds the
case from the real session file:

- the session cut right before your message, every line as it is, with the system
  prompt and the model that the session recorded (no record, no case);
- a clone of the project's repo that holds only the history up to that moment, no
  ref, a remote that cannot be reached, plus the files the session had written;
- shims for outside tools (`gh`, `vercel`, `curl`, ...) that answer only what the
  original turn recorded for the same call; every other command runs for real
  inside the seal; `date` stands at the cut.

Each case then runs 5 times with the harness files as they were (arm A) and 5
times with the proposal applied (arm B), in the harness of the original session
(Claude Code or Pi) with its recorded model. Every shell call of the agent under
test is sealed: no network, writes only to the run's folder (macOS `sandbox-exec`;
elsewhere the replay says "could not test"). The agent grades each run (dropped as
contaminated, or yes or no); code counts the grades into `report.json` in
`~/.wisen/replays/<proposal id>/` and sets the verdict: **better**, **worse**,
**no change** or **could not test**. A cap bounds the runs per replay
(`[replay].max_runs`, 50). Only the verdict and the counts reach a paired server.
Owner and model proposals have no file and no branch, so they are not replayed.

Files outside any repo, such as `~/.claude/CLAUDE.md` and personal skills,
are tracked in a git repo wisen keeps for them (`~/.wisen/gardener/home.git`),
so a proposal there is a branch you merge like any other; it has no remote,
so there is no pull request for it. On a paired server in stage B the
Synthesizer runs on the server and drafts against the file snapshots your
laptops uploaded; the laptop whose file it is applies the approved change.
The design is in [plan/cloud-architecture.md](plan/cloud-architecture.md) §5
and the measurement side in [plan/eval-loop.md](plan/eval-loop.md).
