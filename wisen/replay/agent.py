"""
The replay agent: a new Claude Agent SDK session on the owner's Claude subscription, with the replay skill
(wisen/replay/SKILL.md) as its instructions and the tools of wisen/replay/tools.py as its only tools.

The session loads none of the owner's settings, skills, hooks or MCP servers (`setting_sources=[]`, strict MCP,
no built-in tool), so wisen passes the skill in. The SDK drives the `claude` CLI that the owner is logged in to,
and the environment blanks ANTHROPIC_API_KEY, as wisen/claude_sdk.py does: the session never bills a key.
It runs in wisen's own folder (`config.cli_cwd()`), which the Claude Code connector skips, so a replay never shows
up as a session to reflect on.
"""
import shutil
from importlib import resources

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKError,
    ResultMessage,
    create_sdk_mcp_server,
    query,
    tool,
)

from wisen import config
from wisen.replay.tools import SPECS, Replay

SERVER = "replay"
MAX_TURNS = 120
TASK = "Replay the proposal. Start with get_proposal."


def skill_text() -> str:
    """The skill without its front matter."""
    text = resources.files("wisen.replay").joinpath("SKILL.md").read_text()
    return text.split("---", 2)[2].strip() if text.startswith("---") else text


def model() -> str:
    return config.get("replay", "model", "WISEN_REPLAY_MODEL", "sonnet")


def mcp_tools(replay: Replay) -> list:
    def make(name: str, description: str, schema: dict):
        @tool(name, description, schema)
        async def handler(args: dict) -> dict:
            text = await replay.dispatch(name, args)
            reply = {"content": [{"type": "text", "text": text}]}
            return {**reply, "is_error": True} if text.startswith("error:") else reply
        return handler

    return [make(name, desc, schema) for name, (desc, schema) in SPECS.items()]


def options(replay: Replay) -> ClaudeAgentOptions:
    cwd = config.cli_cwd()
    cwd.mkdir(parents=True, exist_ok=True)
    return ClaudeAgentOptions(
        model=model(),
        system_prompt=skill_text(),
        tools=[],                        # no built-in tool: only the replay tools
        mcp_servers={SERVER: create_sdk_mcp_server(SERVER, tools=mcp_tools(replay))},
        strict_mcp_config=True,
        allowed_tools=[f"mcp__{SERVER}__{name}" for name in SPECS],
        setting_sources=[],              # none of the owner's settings, hooks, skills or CLAUDE.md
        max_turns=MAX_TURNS,
        cwd=cwd,
        cli_path=shutil.which("claude"),
        # the SDK merges env over os.environ: this blanks every route to an API key, a gateway or a cloud account
        env={"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_BASE_URL": "",
             "CLAUDE_CODE_USE_BEDROCK": "", "CLAUDE_CODE_USE_VERTEX": ""},
    )


async def run(replay: Replay) -> dict:
    """Run the session to its end. The report is `replay.written` if the agent wrote one. Returns the session's
    own numbers (turns, cost as the CLI reports it)."""
    try:
        async for m in query(prompt=TASK, options=options(replay)):
            if isinstance(m, ResultMessage):
                if m.is_error and m.subtype != "error_max_turns":
                    raise RuntimeError(f"claude-sdk: {m.result or m.subtype}")
                return {"turns": m.num_turns, "stop": m.subtype}
    except ClaudeSDKError as e:
        raise RuntimeError(f"claude-sdk: {e}") from e
    return {"turns": 0, "stop": "no result"}
