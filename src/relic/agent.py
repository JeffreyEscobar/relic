"""``relic ask``: Claude answers a question using only this server's tools.

The loop is the standard tool-use loop. Tools come from the MCP server's
``tools/list``, every ``tool_use`` block becomes a ``tools/call``, and the loop
ends when the model stops asking for tools. The model never touches the
database directly.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from relic.client import StdioClient

DEFAULT_MODEL = os.environ.get("RELIC_MODEL", "claude-opus-5-5")
SYSTEM = (
    "You answer questions about a parts distributor's orders and customers. "
    "Use the tools; do not guess numbers. Dates in your answer should be readable, "
    "money in dollars. Keep the answer short and say which records it is based on."
)

OnStep = Callable[[str, dict[str, Any]], None]


@dataclass
class AskResult:
    answer: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    turns: int = 0


def ask(
    question: str,
    client: StdioClient,
    *,
    model: str = DEFAULT_MODEL,
    llm: Any | None = None,
    max_turns: int = 10,
    on_step: OnStep | None = None,
) -> AskResult:
    if llm is None:
        import anthropic

        llm = anthropic.Anthropic()
    model_api: Any = llm.messages

    tools = [
        {"name": t["name"], "description": t["description"], "input_schema": t["inputSchema"]}
        for t in client.list_tools()
    ]
    messages: list[dict[str, Any]] = [{"role": "user", "content": question}]
    result = AskResult(answer="")

    for _ in range(max_turns):
        result.turns += 1
        reply = model_api.create(
            model=model,
            max_tokens=4000,
            system=SYSTEM,
            tools=tools,
            messages=messages,
        )
        result.input_tokens += reply.usage.input_tokens
        result.output_tokens += reply.usage.output_tokens
        messages.append({"role": "assistant", "content": reply.content})

        uses = [b for b in reply.content if b.type == "tool_use"]
        if not uses:
            result.answer = "".join(b.text for b in reply.content if b.type == "text").strip()
            return result

        outputs = []
        for use in uses:
            if on_step:
                on_step("call", {"name": use.name, "arguments": use.input})
            out = client.call_tool(use.name, dict(use.input))
            text = "".join(c.get("text", "") for c in out.get("content", []))
            result.tool_calls.append(
                {"name": use.name, "arguments": use.input, "is_error": out.get("isError", False)}
            )
            if on_step:
                on_step(
                    "result",
                    {"name": use.name, "is_error": out.get("isError", False), "text": text},
                )
            outputs.append(
                {
                    "type": "tool_result",
                    "tool_use_id": use.id,
                    "content": text,
                    "is_error": bool(out.get("isError")),
                }
            )
        messages.append({"role": "user", "content": outputs})

    result.answer = "(stopped: turn limit reached before the model finished)"
    return result
