# Wisen API

FastAPI backend that ingests coding-agent session history (Claude Code, Codex, Gemini CLI, Cursor, opencode, Pi), synthesizes daily "reflections", and answers questions about them via a chat agent.

## Run

```bash
pip install -e ".[server,dev]"                   # editable install; `wisen` CLI entry point
wisen serve --reload                             # API on :8000 (or: uvicorn wisen.main:app --reload)
```

Tests live in `tests/` and run as scripts from the repo root: `python3 -m tests.test_search` (also `test_ingest`, `test_sources`, `test_synthesis`, `test_evals`, `test_harness_proposals`, `test_replay`). The egress canary belongs in that default set: if it is missing, adding it is part of the privacy change, and a change may only claim the privacy guarantee still holds once the canary has actually been run — a green unit test for the code you touched is not enough.

## Model config

`wisen/llm.py` resolves the pydantic-ai model string from `WISEN_MODEL` (env/`.env`) or `[model].model` in `~/.wisen/config.toml` (default `openai:gpt-5.6-terra`). Supported: `openai:*` (OPENAI_API_KEY), `google:*` (GEMINI_API_KEY), `deepseek:*` (DEEPSEEK_API_KEY), `anthropic:*` (ANTHROPIC_API_KEY). Evals use it. Chat and the proposal replay use `agent_model_name()`: the configured model, or with none configured and no OPENAI_API_KEY, the Claude subscription through the Claude Agent SDK (`claude-sdk:sonnet`, `wisen/claude_sdk.py`). Synthesis defaults to `claude -p` on a Claude subscription (`WISEN_SYNTH_MODEL=claude-cli:sonnet`, `wisen/synthesis/claude_cli.py`); `WISEN_SYNTH_MODEL=api` runs it on the `WISEN_MODEL` API model. Env vars always override the config file (`wisen/config.py`). The Synthesizer proposes harness changes (`harness_proposals`, `wisen/synthesis/harness.py`); `wisen/gardener/` applies and measures them.

## Layout

All package code lives under `wisen/`:

- `wisen/main.py` — FastAPI app: `/synthesize` (background job), `/reflections`, `/chat` (SSE)
- `wisen/cli.py` — `wisen` entry point: `synthesize`, `serve`, `export`, `eval <args>`
- `wisen/ingestion/` — pulls sessions from each agent's on-disk history
- `wisen/connectors/` — per-agent parsers + `agent_configs.py` (harness/config file enumeration)
- `wisen/synthesis/` — daily reflection synthesis agent
- `wisen/chat/` — chat agent (`agent.py`) + history/config search tools (`search.py`)
- `wisen/replay/` — replay of an approved proposal: the replay skill (SKILL.md), its tools, the sealed runs of Claude Code and Pi
- `wisen/voice/` — LiveKit token endpoint (`[voice]` extra; lazily imported)
- `wisen/dashboard/` — the server's installable web app (reflections, approval inbox, Web Push service worker), served by `wisen cloud serve` (`wisen/cloud/`) from packets the laptop's `wisen worker` uploads
- `scripts/` — thin wrappers for launchd jobs; must stay runnable by system python (they bootstrap `sys.path` themselves)

## Conventions

- An approved proposal moves approved -> replaying -> applied; the replay never writes outside its scratch folder and never runs on an API key.
- Search tools are grep-first (find candidate files with `grep -ril`, then parse) — keep new sources on that pattern for speed.
- Session sources live under the user's home dir (`~/.claude/projects`, `~/.codex/sessions`, etc.); connectors must tolerate missing dirs and malformed lines silently.
