"""The ask loop, with a scripted model standing in for Claude."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

from relic.agent import ask
from relic.client import StdioClient


class ScriptedLLM:
    def __init__(self, turns: list[list[Any]]) -> None:
        self.turns = turns
        self.calls: list[dict[str, Any]] = []
        self.messages = self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        content = self.turns[len(self.calls) - 1]
        return NS(content=content, usage=NS(input_tokens=100, output_tokens=20))


def use(id_: str, name: str, args: dict[str, Any]) -> Any:
    return NS(type="tool_use", id=id_, name=name, input=args)


def text(t: str) -> Any:
    return NS(type="text", text=t)


def test_ask_runs_tools_through_the_server(db_path: Path) -> None:
    llm = ScriptedLLM(
        [
            [
                use("a", "get_order", {"order_id": 102038}),
                use("b", "run_sql", {"query": "DROP TABLE ORDHDR"}),
            ],
            [text("Order 102038 is backordered: 48 filters still to ship.")],
        ]
    )
    cmd = [sys.executable, "-m", "relic", "serve", "--db", str(db_path)]
    with StdioClient(cmd) as client:
        res = ask("What's up with order 102038?", client, llm=llm, model="test")

    assert res.answer.startswith("Order 102038 is backordered")
    assert [c["name"] for c in res.tool_calls] == ["get_order", "run_sql"]
    assert [c["is_error"] for c in res.tool_calls] == [False, True]
    assert res.input_tokens == 200 and res.turns == 2

    sent_tools = {t["name"] for t in llm.calls[0]["tools"]}
    assert "run_sql" in sent_tools
    results = llm.calls[1]["messages"][-1]["content"]
    assert results[0]["is_error"] is False and '"backordered"' in results[0]["content"]
    assert results[1]["is_error"] is True and "only SELECT" in results[1]["content"]
