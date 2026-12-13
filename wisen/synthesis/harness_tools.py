"""
The Synthesizer's harness tools (plan step 9): the instruction files that the day's sessions loaded,
one file's text, and the file proposals of the past. They sit beside the three past-Reflection tools
(wisen/reflection_tools.py), and no two tools return the same thing. All three are read-only and
answer from code, no model is involved.

What each tool returns, and where each part comes from:

  list_instruction_files_loaded()
      One block per harness that ran today (claude-code, codex, opencode). Each block lists the files
      that the harness reads: its home files, then per project the project files, as <project>:<path>
      targets, and skills with their name and whether the day used them. A file that the harness
      reads and that does not exist is marked missing.
        harness and project   code, from the day's sessions (DayFacts.sessions: source and project)
        file names            code, from LocalFiles or SnapshotFiles (wisen/gardener/targets.py): the
                              repos' default branches and the home dir on a laptop, the uploaded
                              snapshots on the server
        which harness reads   a fixed table in this file: Claude Code reads CLAUDE.md, Codex and
                              opencode read AGENTS.md
        "used today"          code, from the skills of DayFacts
      The server holds no sessions. There the tool says so and lists every uploaded file by harness.

  read_instruction_file(target)
      The current text of one file that wisen may change (the allow-list of targets.py), as
      <project>:<path>. Source: the same file view. On the server the text is redacted.

  list_past_file_proposals(limit)
      The file changes that code turned into proposals before, newest first: file, date, state, the
      owner's decision and note, the merge date, the days on which a friction of the chain that the
      rule was made for came back after the merge (code: wisen/gardener/after_merge.py), the
      rationale and the lines added and removed. Source: the proposal tables of the store (written by wisen/gardener/loop.py
      and the approval, merge and measure steps). It holds no owner or model changes: those are items
      of `harness_proposals`, and `read_past_reflection` reads them.
"""
import asyncio

from wisen.gardener.drafts import describe
from wisen.gardener.git import GitError
from wisen.gardener.targets import HOME, Refused
from wisen.reflection_tools import ToolError

MAX_READ = 20_000
PAST_CAP = 50
# What each harness reads, by the name of its session source: the file name, the home file, the skill root.
HARNESSES = {
    "claude-code": ("CLAUDE.md", ".claude/CLAUDE.md", ".claude/skills/"),
    "codex": ("AGENTS.md", ".codex/AGENTS.md", ".agents/skills/"),
    "opencode": ("AGENTS.md", ".config/opencode/AGENTS.md", ".agents/skills/"),
}
TOOL_NAMES = ("list_instruction_files_loaded", "read_instruction_file", "list_past_file_proposals")


def _split(target: str) -> tuple[str, str]:
    alias, _, path = target.partition(":")
    return alias, path


def _skill(path: str, root: str) -> str | None:
    """The skill name of a path inside a skill root, or None."""
    marker = "/" + root
    at = ("/" + path).find(marker)
    return ("/" + path)[at + len(marker):].split("/")[0] if at >= 0 else None


class HarnessTools:
    """The three tools. `loads` is the (harness, project) pairs of the day's sessions, or None when the
    sessions are not known (the server). `skills_used` is the names of the skills the day used."""

    def __init__(self, files, store, loads: list[tuple[str, str]] | None, skills_used: set[str]):
        self.files = files
        self.store = store
        self.loads = loads
        self.skills_used = skills_used
        self.files_read: set[str] = set()

    # ── list_instruction_files_loaded ──

    def _lines(self, harness: str, projects: list[str], known: set[str], editable: set[str]) -> list[str]:
        name, home_file, skills = HARNESSES[harness]

        def entry(target: str, path: str) -> str:
            skill = _skill(path, skills)
            if skill is None:
                return f"    {target}"
            return f"    {target} (skill {skill}{', used today' if skill in self.skills_used else ''})"

        out = [harness, "  home files, read in every project:"]
        home = [t for t in sorted(known) if _split(t)[0] == HOME
                and (_split(t)[1] == home_file or _skill(_split(t)[1], skills) is not None)]
        out += [entry(t, _split(t)[1]) for t in home]
        if f"{HOME}:{home_file}" not in known:
            out.append(f"    missing: {HOME}:{home_file}")
        for project in projects:
            if project not in editable:
                out.append(f"  project {project}: not a repo that wisen can change")
                continue
            out.append(f"  project {project}:")
            found = [t for t in sorted(known) if _split(t)[0] == project
                     and (_split(t)[1].rsplit("/", 1)[-1] == name or _skill(_split(t)[1], skills) is not None)]
            out += [entry(t, _split(t)[1]) for t in found]
            if f"{project}:{name}" not in known:
                out.append(f"    missing: {project}:{name}")
        return out

    async def list_instruction_files_loaded(self) -> str:
        try:
            known = set(await asyncio.to_thread(self.files.list))
            editable = await asyncio.to_thread(self.files.projects)
        except (GitError, OSError) as e:
            raise ToolError(f"could not list the files: {e}") from None
        if self.loads is None:
            projects = sorted(editable)
            blocks = []
            for harness in HARNESSES:
                lines = self._lines(harness, projects, known, editable)
                if any(line.startswith("    ") and not line.lstrip().startswith("missing:") for line in lines):
                    blocks.append(lines)
            head = ("The server holds no sessions, so it does not know which projects ran today. "
                    "This lists every file that the laptops uploaded, by harness. "
                    "A harness with no uploaded file is left out.")
        else:
            blocks, other = [], []
            for harness in dict.fromkeys(h for h, _ in self.loads):
                projects = list(dict.fromkeys(p for h, p in self.loads if h == harness))
                if harness in HARNESSES:
                    blocks.append(self._lines(harness, projects, known, editable))
                else:
                    other.append(f"{harness} (projects: {', '.join(projects)})")
            head = "Harnesses that ran today and the files that each reads."
            if other:
                head += " No file that wisen may change is known for: " + "; ".join(other) + "."
        if not blocks:
            return head + "\nNo harness with such a file."
        return head + "\n" + "\n".join("\n".join(b) for b in blocks)

    # ── read_instruction_file ──

    async def read_instruction_file(self, target: str) -> str:
        try:
            text = await asyncio.to_thread(lambda: self.files.open(str(target)).current())
        except Refused as e:
            raise ToolError(str(e)) from None
        except (GitError, OSError, UnicodeDecodeError) as e:
            raise ToolError(f"could not read {target}: {e}") from None
        self.files_read.add(str(target))
        if text is None:
            return f"{target} does not exist yet."
        return text if len(text) <= MAX_READ else text[:MAX_READ] + "\n[… cut]"

    # ── list_past_file_proposals ──

    async def list_past_file_proposals(self, limit: int) -> str:
        from wisen.gardener import after_merge, loop

        if not isinstance(limit, int) or not 1 <= limit <= PAST_CAP:
            raise ToolError(f"limit must be a whole number from 1 to {PAST_CAP}")
        past = await asyncio.to_thread(loop.past_outcomes, self.store, limit)
        days = await asyncio.to_thread(after_merge.chain_days, self.store)
        for p in past:   # code only: the days after the merge with a friction of the chain that the rule was made for
            p["came_back"] = (after_merge.came_back(days, p["payload"].get("chain_id"), after_merge.merge_day(p["merged_at"]))
                              if p["merged_at"] else [])
        return "\n".join(describe(p) for p in past) or "No past file proposals."

    # ── dispatch ──

    async def dispatch(self, name: str, a: dict) -> str:
        if name == "list_instruction_files_loaded":
            return await self.list_instruction_files_loaded()
        if name == "read_instruction_file":
            return await self.read_instruction_file(a.get("target", ""))
        if name == "list_past_file_proposals":
            return await self.list_past_file_proposals(a.get("limit"))
        raise ToolError(f"unknown tool {name}")


def tool_specs() -> dict:
    """name → (description, JSON schema), for every runner."""
    return {
        "list_instruction_files_loaded": (
            ("The instruction files that the harnesses of today's sessions read, as <project>:<path>. "
             "One block for each harness: Claude Code reads CLAUDE.md files, Codex and opencode read AGENTS.md "
             "files. Each block lists the home files, then the project files and the skills of each project "
             "that ran today. A file that the harness reads and that does not exist is marked missing."),
            {"type": "object", "properties": {}}),
        "read_instruction_file": (
            ("The current text of one instruction file, from list_instruction_files_loaded. "
             "Read a file before you propose an edit to it."),
            {"type": "object", "properties": {"target": {"type": "string", "description": "<project>:<path>"}},
             "required": ["target"]}),
        "list_past_file_proposals": (
            (f"The past proposals to change an instruction file, newest first, up to {PAST_CAP}. "
             "Each one holds the file, the date and the state. "
             "It holds the note of the user if rejected and the merge date. "
             "It holds the days on which a friction of the same chain came back after the rule merged. "
             "It also holds the rationale and the lines added and removed. "
             "It has no owner changes and no model changes. Read those with read_past_reflection (harness_proposals)."),
            {"type": "object", "properties": {"limit": {"type": "integer", "description": f"1 to {PAST_CAP}"}},
             "required": ["limit"]}),
    }
