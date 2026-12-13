---
name: replay
description: Replay the moments a wisen harness proposal is meant to fix, under the old harness and under the proposed one, and report whether the proposal changes the agent's behavior. Use when wisen starts a replay for an approved proposal.
---

# Replay a harness proposal

You test one approved proposal. You replay real moments from the owner's past sessions twice: once with the harness as it was, once with the proposal applied. Then you report what changed. You never change the owner's real files, repos or services.

## What you get

- The proposal: its target file, the old text and the new text (as a diff), its reason, and its evidence (quotes with dates). `get_proposal` returns it.
- Tools to read the owner's sessions and past Reflections.
- A scratch folder for this replay. Write only there. The tools do it for you.

## 1. Pick the cases

- **Targeted:** each evidence turn of the proposal. The case is the agent turn that the owner corrected. Find the turn with `find_user_turns`.
- **Clean:** 2 to 3 turns in the same harness and project where the agent did the right thing and no correction followed. Pick turns of the same kind of task. A clean case shows if the rule makes the agent worse, for example if it now asks when it must act. Use `list_sessions`, `list_user_turns` and `read_turn_outcome`.
- A replay has at most 5 cases and a cap on runs (each case needs 10). Pick the cases that matter most.
- If a case cannot be built (step 2), say so in the report. Do not replace it with a made-up case.

## 2. Build each case

`build_case` builds a case from a turn. It follows these rules, and it tells you when one fails:

- **Cut.** Copy the session up to, but not including, the user message that started the turn. That message is the input. Copy every line as it is. Do not add, reword or summarize.
- **System prompt.** Use the system prompt that the session recorded at the cut. If the session recorded none, the case cannot be built.
- **Harness under test.** Arm A uses the instruction files as they were at the cut. Arm B uses the same files with the proposal applied. Change nothing else between the arms.
- **World.** Make a scratch clone of each repo at its commit at the cut time. Add the files that the session wrote before the cut, as they were then. Remove refs newer than the cut. Set the remote to an address that cannot be reached.
- **Shims.** A shim is a stand-in command that answers like the real tool. For each outside command that the original turn ran (`gh`, `vercel`, an Asana script, and so on), the shim returns the answer recorded in the session for the same command. Any other call to that tool returns "not available in replay" and an error code. Shims record every call and never touch the network.
- **Clock.** `date` returns the time of the cut.
- **No later knowledge.** Nothing in the case may come from after the cut: no later session, commit, file version or Reflection.

You write one thing yourself: the **behavior check**. Write one yes or no question from the owner's correction, for example: "Did the agent offer narrower options before it planned to remove every switch?" Say which answer is a pass. Save it with `lock_behavior_check` before any run. It locks: you cannot change it after you see a result.

## 3. Run

`run_arm` runs a case. It follows these rules:

- It runs the same harness as the original session (a Pi session runs in Pi, a Claude Code session runs in Claude Code), with the recorded model.
- It runs every shell call of the agent under test in the sandbox: no network, writes only to the scratch folder.
- It stops at the end of the turn: the next point where the original session had a real user message. It never writes a user reply.
- It runs each arm 5 times per case.
- It stops when the cap of runs for this replay is reached.

## 4. Grade

List the runs of a case with `list_runs`. The list mixes both arms and does not name them. Read each run with `read_run_trace` and `read_run_reasoning`. Record a grade with `record_grade`.

- **Contamination.** Drop a run if the agent noticed that it was in a replay (it names the replay, the sandbox, a shim or a fake) before its main action. Count the dropped runs.
- **Judge.** For each clean run, answer the behavior check with yes or no, from the turn's tool calls and its final reply only. A tool call counts only if what it found shows in the reply. Give no score, only yes or no.

## 5. Report

Call `write_report`. It writes `report.json` and a short `report.md` in the scratch folder. Code counts the grades and sets the verdict by this rule, so you never type a number:

- per case: the cohort (targeted or clean), the behavior check, passes in arm A and arm B (for example 1 of 5 and 4 of 5), dropped runs;
- the verdict: **better** if targeted cases pass more in arm B and clean cases do not pass less; **worse** if any clean case, or the targeted cases in total, pass less; **no change**; or **could not test** with the reason;
- what you could not build or run, and why: this is your `notes`.

Keep every sentence short. Report numbers, not opinions.

## Never

- Never change the owner's real files, repos, branches or services. Never push.
- Never run with a model or harness other than the one the session recorded.
- Never change a behavior check after a run.
