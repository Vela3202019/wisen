"""
Raw session files, read for a replay. The connectors (wisen/connectors/) turn a session into text turns; a
replay needs the file itself: the exact line where a user message sits (the cut), the system prompt and the
model the session recorded before that line, and what the original agent did in the turn.

Two formats, one reader each (the same two harnesses the replay can run, wisen/replay/runners.py):

  claude-code  ~/.claude/projects/<project>/<session>.jsonl. A user message is a `user` line whose content is
               text and that is not a harness note. The system prompt is the last `prompt_snapshot`
               attachment, the model the last assistant message's `message.model`.
  pi           ~/.pi/agent/sessions/<project>/<time>_<id>.jsonl. A user message is a `message` line with
               role `user`. The system prompt is the `system` message's `sections` (in recorded order), the
               model the last `model_change`, the effort the last `thinking_level_change`.

A session of any other harness cannot be replayed: `UnsupportedHarness`.
"""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from wisen.ingestion.normalizer import HARNESS_RE, INTERRUPTION_MARKER

HARNESSES = ("claude-code", "pi")


def _even(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


class UnsupportedHarness(ValueError):
    pass


@dataclass
class UserLine:
    index: int          # the line number in the file, from 0
    text: str
    timestamp: str


@dataclass
class RecordedModel:
    id: str
    provider: str | None = None   # Pi names it; Claude Code does not
    effort: str | None = None     # Pi's thinking level


@dataclass
class ToolCall:
    name: str
    input: dict
    result: str | None = None


@dataclass
class Outcome:
    """What the original agent did between a user message and the next real one."""
    tool_calls: list[ToolCall] = field(default_factory=list)
    reply: str = ""
    next_user: str | None = None


def check_harness(source: str) -> None:
    if source not in HARNESSES:
        raise UnsupportedHarness(f"a {source} session cannot be replayed (only {', '.join(HARNESSES)})")


def read_lines(path: str) -> list[str]:
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read().splitlines()


def _parse(line: str) -> dict:
    """One line as a dict; a line that is not JSON, or not an object, or whose `message` or `attachment` is not an
    object, is read as an empty one (connectors skip malformed lines silently)."""
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        return {}
    if not isinstance(d, dict):
        return {}
    return {k: ({} if k in ("message", "attachment") and not isinstance(v, dict) else v) for k, v in d.items()}


def _blocks(content) -> list[dict]:
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(c.get("text", "") for c in _blocks(content) if c.get("type") == "text")


def _user_text(source: str, d: dict) -> str | None:
    """The text of a real user message on this line, or None when the line is something else."""
    if source == "claude-code":
        if d.get("type") != "user" or d.get("isMeta") or d.get("isSidechain"):
            return None
        content = d.get("message", {}).get("content")
        if any(c.get("type") == "tool_result" for c in _blocks(content)):
            return None
    else:
        m = d.get("message", {})
        if d.get("type") != "message" or m.get("role") != "user":
            return None
        content = m.get("content")
    text = _text_of(content).strip()
    return None if not text or HARNESS_RE.match(text) else text


def user_lines(source: str, lines: list[str]) -> list[UserLine]:
    check_harness(source)
    out = []
    for i, line in enumerate(lines):
        d = _parse(line)
        text = _user_text(source, d)
        if text is not None:
            out.append(UserLine(i, text, str(d.get("timestamp", ""))))
    return out


def find_user_line(source: str, lines: list[str], text: str) -> UserLine | None:
    """The user message whose text begins as `text` does (turn texts may be cut short). None when no
    line, or more than one line, matches: a cut at a guess is not a cut."""
    head = _even(text)[:150]
    found = [u for u in user_lines(source, lines) if _even(u.text).startswith(head)]
    return found[0] if len(found) == 1 else None


def session_id(source: str, lines: list[str], path: str) -> str:
    """The id the harness resumes the session by: Claude Code names the file after it, Pi writes it in the first line."""
    if source == "claude-code":
        return Path(path).stem
    return next((d["id"] for line in lines[:5] if (d := _parse(line)).get("type") == "session" and d.get("id")),
                Path(path).stem)


def cut(lines: list[str], index: int) -> list[str]:
    """The session up to, but not including, line `index`: every line as it is."""
    return lines[:index]


def system_prompt(source: str, lines: list[str]) -> str | None:
    """The system prompt as the session recorded it in `lines`, or None when it recorded none."""
    check_harness(source)
    found = None
    for line in lines:
        d = _parse(line)
        if source == "claude-code":
            att = d.get("attachment") or {}
            if d.get("type") == "attachment" and att.get("type") == "prompt_snapshot" and att.get("systemPrompt"):
                found = "\n\n".join(p for p in att["systemPrompt"] if isinstance(p, str) and p)
        else:
            m = d.get("message") or {}
            if d.get("type") == "message" and m.get("role") == "system" and isinstance(m.get("sections"), dict):
                found = "\n\n".join(v for v in m["sections"].values() if isinstance(v, str) and v)
    return found or None


def model(source: str, lines: list[str]) -> RecordedModel | None:
    """The model the session used last in `lines`, or None when it named none."""
    check_harness(source)
    found, provider, effort = None, None, None
    for line in lines:
        d = _parse(line)
        if source == "claude-code":
            m = (d.get("message") or {}).get("model") if d.get("type") == "assistant" else None
            if m and not m.startswith("<"):
                found = m
        elif d.get("type") == "model_change":
            found, provider = d.get("modelId"), d.get("provider")
        elif d.get("type") == "thinking_level_change":
            effort = d.get("thinkingLevel")
    return RecordedModel(found, provider, effort) if found else None


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(c.get("text", "") for c in _blocks(content) if c.get("type") == "text")


def outcome(source: str, lines: list[str], start: int) -> Outcome:
    """What the agent did after the user message on line `start`, up to the next real user message."""
    check_harness(source)
    out, pending = Outcome(), {}
    for line in lines[start + 1:]:
        d = _parse(line)
        if (text := _user_text(source, d)) is not None:
            out.next_user = text
            break
        m = d.get("message") or {}
        if source == "claude-code":
            role, content = d.get("type"), m.get("content")
            for c in _blocks(content):
                if c.get("type") == "tool_use" and role == "assistant":
                    call = ToolCall(c.get("name", ""), c.get("input") or {})
                    out.tool_calls.append(call)
                    pending[c.get("id")] = call
                elif c.get("type") == "tool_result" and c.get("tool_use_id") in pending:
                    pending[c["tool_use_id"]].result = _result_text(c.get("content"))
            if role == "assistant" and (t := _text_of(content).strip()):
                out.reply = t
        else:
            role, content = m.get("role"), m.get("content")
            for c in _blocks(content):
                if c.get("type") == "toolCall":
                    call = ToolCall(c.get("name", ""), c.get("arguments") or {})
                    out.tool_calls.append(call)
                    pending[c.get("id")] = call
            if role == "toolResult" and m.get("toolCallId") in pending:
                pending[m["toolCallId"]].result = _result_text(content)
            if role == "assistant" and (t := _text_of(content).strip()):
                out.reply = t
    return out


def is_interruption(text: str) -> bool:
    return text.startswith(INTERRUPTION_MARKER)


def shell_name(source: str) -> str:
    """The name of the shell tool of a harness: the one whose commands a replay answers from the record."""
    return "Bash" if source == "claude-code" else "bash"


def command_of(call: ToolCall) -> str | None:
    c = call.input.get("command")
    return c if isinstance(c, str) else None


def written_files(source: str, lines: list[str]) -> list[tuple[str, str, dict]]:
    """The file writes and edits of the session in `lines`, in order, as (kind, path, input) with kind
    `write` or `edit`: what the world must hold at the cut."""
    out = []
    for line in lines:
        d = _parse(line)
        m = d.get("message") or {}
        content = m.get("content")
        if (d.get("type") if source == "claude-code" else m.get("role")) != "assistant":
            continue
        for c in _blocks(content):
            if source == "claude-code" and c.get("type") == "tool_use":
                name, args = c.get("name"), c.get("input") or {}
                path = args.get("file_path")
                if name == "Write" and path and "content" in args:
                    out.append(("write", path, args))
                elif name == "Edit" and path and "old_string" in args:
                    out.append(("edit", path, args))
            elif source == "pi" and c.get("type") == "toolCall":
                name, args = c.get("name"), c.get("arguments") or {}
                path = args.get("path")
                if name == "write" and path and "content" in args:
                    out.append(("write", path, args))
                elif name == "edit" and path:
                    for e in args.get("edits") or ([args] if "oldText" in args else []):
                        if isinstance(e, dict) and "oldText" in e:
                            out.append(("edit", path, {"old_string": e["oldText"], "new_string": e.get("newText", "")}))
    return out


def project_dir_name(path: str) -> str:
    """How Claude Code names a project's folder under ~/.claude/projects: every character that is not a
    letter or a digit becomes a dash."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)
