<div align="center">

<img src="https://raw.githubusercontent.com/Vela3202019/wisen/main/docs/assets/logo.svg" width="112" height="112" alt="wisen logo: a sprout with a small leaf and a larger one">

# wisen

*makes your coding agents wiser every day*

**Your repeated corrections become changes to `CLAUDE.md`, `AGENTS.md` and skills.
wisen tests each change on your own past sessions before you merge it.**

Harness, not weights: the model stays the same.

<sub>[Full walkthrough](https://vela3202019.github.io/wisen/)</sub>

```bash
uvx wisen demo          # a sample day; no model call, no key, no history read
```

[![CI](https://github.com/Vela3202019/wisen/actions/workflows/ci.yml/badge.svg)](https://github.com/Vela3202019/wisen/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/Vela3202019/wisen/blob/main/LICENSE) [![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://github.com/Vela3202019/wisen/blob/main/pyproject.toml) [![Built with pydantic-ai](https://img.shields.io/badge/built%20with-pydantic--ai-E92063.svg)](https://ai.pydantic.dev)

<a href="https://claude.com/claude-code" title="Claude Code"><img src="https://raw.githubusercontent.com/Vela3202019/wisen/main/docs/assets/agents/claude-code.svg" width="28" height="28" alt="Claude Code"></a>
<a href="https://openai.com/codex/" title="Codex"><img src="https://raw.githubusercontent.com/Vela3202019/wisen/main/docs/assets/agents/codex.svg" width="28" height="28" alt="Codex"></a>
<a href="https://cursor.com" title="Cursor"><img src="https://raw.githubusercontent.com/Vela3202019/wisen/main/docs/assets/agents/cursor.svg" width="28" height="28" alt="Cursor"></a>
<a href="https://github.com/google-gemini/gemini-cli" title="Gemini CLI"><img src="https://raw.githubusercontent.com/Vela3202019/wisen/main/docs/assets/agents/gemini-cli.svg" width="28" height="28" alt="Gemini CLI"></a>
<a href="https://opencode.ai" title="opencode"><img src="https://raw.githubusercontent.com/Vela3202019/wisen/main/docs/assets/agents/opencode.svg" width="28" height="28" alt="opencode"></a>
<a href="https://pi.dev" title="Pi"><img src="https://raw.githubusercontent.com/Vela3202019/wisen/main/docs/assets/agents/pi.svg" width="28" height="28" alt="Pi"></a>

</div>

---

## The loop

A *harness* is what an agent reads every turn: `CLAUDE.md`, `AGENTS.md`, skills.
wisen changes only these files.

**1. Read.** Eight sources (Claude Code, Codex, Cursor, opencode, Gemini CLI, Pi,
generic exports, git commits), read in place. wisen never copies a transcript.

**2. Observe.** Code counts the facts. The Observer, a model, picks the moments
that mattered. Code drops a moment whose quote is not in its turn.

**3. Propose.** The Synthesizer reads past reflections and your instruction
files through tools. It proposes one small change: to a file, to you, or to the model.
Code checks every quote and edit first.

**4. Replay**, after you approve. A sealed run of the old and the new harness, 5 times each,
on a real past moment. The card says better, worse, no change or could not test.
It writes nothing outside its scratch folder and never uses an API key
([details](https://github.com/Vela3202019/wisen/blob/main/docs/gardener.md#the-replay)).

**5. Track**, after you merge. No model job runs. Code checks whether the friction came back
and how often the rule held. The card says "not enough data yet" until the situation came up 5 times.
wisen reverts nothing ([details](https://github.com/Vela3202019/wisen/blob/main/docs/gardener.md#after-the-merge)).

The full pipeline and a map of the code: [docs/how-it-works.md](https://github.com/Vela3202019/wisen/blob/main/docs/how-it-works.md).

## Quickstart

```bash
uv tool install wisen          # or: pipx install wisen (Python 3.11+)
wisen doctor                   # sessions found, model checks, and what to run next
```

If `wisen` is not on your PATH, run `uv tool update-shell` (or `pipx ensurepath`)
and open a new terminal.

Run the `wisen synthesize` command that `doctor` prints. Without a date it tries yesterday,
then the latest day with sessions in the past 14 days. To read the saved reflection, run
`wisen export ./reflections` and open `./reflections/YYYY-MM-DD.json`.

**Cost.** Synthesis and chat run on your Claude Pro/Max subscription at no extra cost when the
[`claude`](https://claude.com/claude-code) CLI is installed and logged in (chat uses OpenAI when
`OPENAI_API_KEY` is set; `wisen doctor` shows which). To use an API key, set `WISEN_SYNTH_MODEL=api`
and `WISEN_MODEL` (for example `openai:gpt-5.6-terra` with `OPENAI_API_KEY`).
[Configuration](https://github.com/Vela3202019/wisen/blob/main/docs/configuration.md) has both routes.

`wisen serve` starts the API and chat on `:8000` (needs `uv tool install "wisen[server]"`).
All commands and extras: [docs/commands.md](https://github.com/Vela3202019/wisen/blob/main/docs/commands.md).

Or paste this into Claude Code or Codex:

```text
Install wisen from PyPI and set it up for me. In Claude Code, install the plugin with
`claude plugin marketplace add Vela3202019/wisen` and `claude plugin install wisen@vela`,
then run /wisen:setup. In any other agent, run `uv tool install wisen`, then `wisen doctor`.
Run `wisen demo` and show me the output. Then print the `wisen synthesize` command that
`wisen doctor` suggests and wait: do not run it until I say so, because it makes model calls
on my subscription or my API key. Never approve or merge a proposal for me.
```

## Also in the box

- **Chat** that searches your reflections, transcripts and configs ([docs/chat.md](https://github.com/Vela3202019/wisen/blob/main/docs/chat.md)), and voice chat (`[voice]` extra).
- **Your own server**, optional: a phone dashboard, push notifications, an approval inbox and a Telegram bot. It never sees a transcript ([docs/server.md](https://github.com/Vela3202019/wisen/blob/main/docs/server.md)).
- **No database server.** One SQLite file, `~/.wisen/wisen.db`.

## Claude Code plugin

```bash
claude plugin marketplace add Vela3202019/wisen
claude plugin install wisen@vela
```

Install the CLI first (see [Quickstart](#quickstart)). The plugin adds:

- **A session-start line** when proposals wait or approved branches are not merged. Nothing otherwise.
- **`/wisen:proposals`**: the approval inbox in chat. It approves or rejects only the proposal you name.
- **`/wisen:reflect`**: runs or reads a day's reflection.
- **`/wisen:setup`**: installs and configures the CLI.

The plugin is the `plugin/` directory; the marketplace is `.claude-plugin/marketplace.json`.
`claude plugin validate .` checks both.

## Privacy

- **Stays on your machine:** raw transcripts, git history, agent configs, your API keys and the SQLite file
  (it holds each day's Observer notes, with short quotes).
- **Goes to the model provider you pick:** excerpts of the day's sessions (what you typed up to
  4,000 characters, agent text 1,000, tool output 200), up to 20 config files, commit messages and
  chat search results. By default this goes to Anthropic under your own Claude account.
  With an API model it goes to that provider. Voice sends your speech to Google's Gemini.
- **Goes to your own server, if you pair one:** derived results, which can quote short pieces of your sessions. In stage B it also gets the
  Observer's notes and the text of files wisen may change. Never raw transcripts or tool output.
  One egress gate checks a typed schema, masks secrets and caps text length.
  `wisen egress` shows what left today.

Limits, packet types and every network call: [docs/privacy.md](https://github.com/Vela3202019/wisen/blob/main/docs/privacy.md).

## Status

A personal project under active development. Expect the schema and CLI to move.

- **Run live:** the nightly reflection (Read, Observe, Synthesizer) on my own sessions, on a Claude subscription.
- **Proved offline** (faked models and sessions, not a real run): the harness proposals and their checks;
  the replay (it has never had a real run; the sandbox is real); the after-merge checks; the egress gate,
  the server and the Telegram bot.
- **Not measured:** whether a merged change makes an agent better. wisen shows the replay verdict and
  the after-merge counts. It claims no result and publishes no benchmark.
- **Planned:** a local model for the Observer, a friction measure that needs no model,
  and correction detectors for Cursor, Gemini CLI and opencode.

Plans: [docs/plan/](https://github.com/Vela3202019/wisen/tree/main/docs/plan/).

## Docs and contributing

[Configuration](https://github.com/Vela3202019/wisen/blob/main/docs/configuration.md) ·
[Commands](https://github.com/Vela3202019/wisen/blob/main/docs/commands.md) ·
[How it works](https://github.com/Vela3202019/wisen/blob/main/docs/how-it-works.md) ·
[Chat](https://github.com/Vela3202019/wisen/blob/main/docs/chat.md) ·
[Harness proposals](https://github.com/Vela3202019/wisen/blob/main/docs/gardener.md) ·
[Server](https://github.com/Vela3202019/wisen/blob/main/docs/server.md) (setup: [deploy/README.md](https://github.com/Vela3202019/wisen/blob/main/deploy/README.md)) ·
[Privacy](https://github.com/Vela3202019/wisen/blob/main/docs/privacy.md) ·
[Development](https://github.com/Vela3202019/wisen/blob/main/docs/development.md)

Dev setup, offline tests and how to add a connector: [CONTRIBUTING.md](https://github.com/Vela3202019/wisen/blob/main/CONTRIBUTING.md).
Also: [Code of Conduct](https://github.com/Vela3202019/wisen/blob/main/CODE_OF_CONDUCT.md), [SECURITY.md](https://github.com/Vela3202019/wisen/blob/main/SECURITY.md), [CHANGELOG.md](https://github.com/Vela3202019/wisen/blob/main/CHANGELOG.md),
[good first issues](https://github.com/Vela3202019/wisen/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22).
If wisen is useful, give it a star.

## License

[MIT](https://github.com/Vela3202019/wisen/blob/main/LICENSE)
