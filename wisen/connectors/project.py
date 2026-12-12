"""Which project a session belongs to: the git repo of its working directory."""
import subprocess
from functools import cache
from pathlib import Path


@cache
def repo_root(cwd: str) -> Path | None:
    """The main repo folder of a working directory; a worktree resolves to the
    repo it was made from. None when the folder is gone or not in a git repo."""
    if not cwd or not Path(cwd).is_dir():
        return None
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        return None
    if not out:
        return None
    common = Path(out)
    return common.parent if common.name == ".git" else common   # a bare repo is its own root


def repo_name(cwd: str) -> str:
    """The repo's folder name; the working directory's own last name when it
    is not in a repo (or is gone)."""
    root = repo_root(cwd)
    return root.name.removesuffix(".git") if root else Path(cwd).name
