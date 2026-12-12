"""
Optional user config at ~/.wisen/config.toml. Environment variables always win
over the file; the file wins over built-in defaults. See config.example.toml
in the repo root for all keys.
"""
import os
import sys
import tomllib
from functools import lru_cache
from pathlib import Path

from dotenv import dotenv_values, find_dotenv

CONFIG_PATH = Path.home() / ".wisen" / "config.toml"


@lru_cache(maxsize=1)
def _config() -> dict:
    try:
        return tomllib.loads(CONFIG_PATH.read_text())
    except OSError:
        return {}
    except tomllib.TOMLDecodeError as e:
        print(f"wisen: ignoring invalid {CONFIG_PATH}: {e}", file=sys.stderr)
        return {}


@lru_cache(maxsize=1)
def _dotenv() -> dict:
    """`.env` values, read without touching os.environ: connectors fix their
    history paths at import, before anything calls load_dotenv()."""
    return dotenv_values(find_dotenv())


def get(section: str, key: str, env_var: str, default: str = "") -> str:
    env = (os.getenv(env_var) or _dotenv().get(env_var) or "").strip()
    if env:
        return env
    return str(_config().get(section, {}).get(key, "")).strip() or default


def root() -> Path:
    """Base dir containing the agents' dot-dirs (.claude, .codex, …).

    Defaults to the home dir; point it at a synced copy of another machine's
    dotfiles to run wisen against that machine's history.
    """
    return Path(get("paths", "root_dir", "WISEN_ROOT_DIR", "~")).expanduser()


OBSERVER_MODES = ("full", "search")


def observer_mode() -> str:
    """How the Observer reads the day: `full` puts the sessions in the context
    window, `search` lets the agent explore them through tools
    (wisen/synthesis/search_observer.py)."""
    mode = get("model", "observer_mode", "WISEN_OBSERVER_MODE", "full").lower()
    if mode not in OBSERVER_MODES:
        raise ValueError(f"observer_mode is {mode!r}; use one of {', '.join(OBSERVER_MODES)}")
    return mode


def cli_cwd() -> Path:
    """Where wisen runs its own `claude -p` calls (synthesis on a Claude
    subscription). Claude Code records every run under its working directory,
    so the Claude Code connector leaves this one out: wisen never reflects on
    its own runs."""
    return Path("~/.wisen/claude-cli").expanduser()
