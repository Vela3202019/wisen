# Chat

`POST /chat` (SSE) talks to an agent that reads your reflections through
its tools, with five of them: three that read past reflections (`list_past_reflections` for
trends, `search_past_reflections` for a mention, `read_past_reflection` for the
fields of one day), grep-first search over your raw session history across all
agents, and search over your harness configs. The three reflection tools are the
same code the Synthesizer reads its past days with; chat may also read the
latest day. Ask "how was my week?" and it investigates, reflections first,
then transcripts, then configs, before answering with dates and quotes.

To turn past corrections into tasks you can try by hand, copy the
[replay case selection prompt](replay-case-prompt.md) into chat.

What the chat model receives is listed under
[What leaves your machine](privacy.md).
