"""Command line: ``relic serve``, ``relic tour``, ``relic ask``, ``relic seed``."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from relic import legacy
from relic.audit import AuditLog
from relic.client import MCPClientError, StdioClient
from relic.protocol import MCPServer
from relic.transport import serve_http, serve_stdio

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)
err = Console(stderr=True)
out = Console()


def default_db() -> Path:
    env = os.environ.get("RELIC_DB")
    if env:
        return Path(env)
    return Path.home() / ".cache" / "relic" / "acme-1998.db"


def ensure_db(path: Path) -> Path:
    if not path.exists():
        legacy.build(path)
        err.print(f"[dim]built demo database at {path}[/dim]")
    return path


@app.command()
def seed(db: Path = typer.Option(None, help="Where to write the database.")) -> None:
    """Build (or rebuild) the demo legacy database."""

    path = legacy.build(db or default_db())
    out.print(f"wrote {path}")


@app.command()
def serve(
    transport: str = typer.Option("stdio", help="stdio or http"),
    db: Path = typer.Option(None, help="SQLite file. Defaults to the demo database."),
    host: str = typer.Option("127.0.0.1", help="HTTP bind address."),
    port: int = typer.Option(8765, help="HTTP port."),
    audit_log: Path = typer.Option(None, help="Append every tool call to this JSONL file."),
) -> None:
    """Run the MCP server."""

    server = MCPServer(str(ensure_db(db or default_db())), AuditLog(audit_log))
    if transport == "stdio":
        serve_stdio(server)
    elif transport == "http":
        httpd = serve_http(server, host, port)
        err.print(f"relic: MCP endpoint at http://{host}:{port}/mcp")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            httpd.shutdown()
    else:
        raise typer.BadParameter("transport must be stdio or http")


def _server_command(db: Path) -> list[str]:
    return [sys.executable, "-m", "relic", "serve", "--db", str(db)]


@app.command()
def tour(
    db: Path = typer.Option(None, help="SQLite file. Defaults to the demo database."),
    pause: float = typer.Option(0.0, help="Seconds to wait between steps (for recordings)."),
) -> None:
    """Walk through a client session against the server and show each exchange.

    No API key needed: this plays the client's side by hand.
    """

    path = ensure_db(db or default_db())

    def step(title: str) -> None:
        out.print()
        out.rule(f"[bold]{title}[/bold]", align="left", style="cyan")
        time.sleep(pause)

    def show(data: Any, limit: int = 14) -> None:
        text = json.dumps(data, indent=1)
        lines = text.splitlines()
        if len(lines) > limit:
            lines = [*lines[:limit], f"  ... {len(lines) - limit} more lines"]
        out.print(Syntax("\n".join(lines), "json", theme="ansi_dark", background_color="default"))
        time.sleep(pause)

    with StdioClient(_server_command(path)) as client:
        step("server/discover: no handshake, every request carries its version")
        d = client.discovered
        out.print(f"server  {d['serverInfo']['name']} {d['serverInfo']['version']}")
        out.print(f"speaks  {', '.join(d['supportedVersions'])}")

        step("tools/list")
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("tool")
        table.add_column("read-only")
        table.add_column("description", overflow="fold", max_width=70)
        for t in client.list_tools():
            table.add_row(
                t["name"],
                str(t["annotations"]["readOnlyHint"]).lower(),
                t["description"].split(". ")[0],
            )
        out.print(table)
        time.sleep(pause)

        step('tools/call find_customers {"state": "OH", "status": "credit_hold"}')
        res = client.call_tool(
            "find_customers", {"state": "OH", "status": "credit_hold", "limit": 3}
        )
        show(res["structuredContent"])

        first = res["structuredContent"]["customers"][0]["customer_id"]
        orders = client.call_tool("list_orders", {"customer_id": first, "status": "backordered"})
        order_id = (orders["structuredContent"]["orders"] or [{"order_id": 100004}])[0]["order_id"]
        step(
            f"tools/call get_order {{\"order_id\": {order_id}}}  (raw row: STAT_CD='B', SHIP_DT=0)"
        )
        show(client.call_tool("get_order", {"order_id": order_id})["structuredContent"], 18)

        attacks = [
            ("UPDATE CUSTMAST SET STAT_CD = 'A'", "a write"),
            ("WITH t AS (SELECT TAX_ID AS x FROM CUSTMAST) SELECT x FROM t", "restricted column"),
            ("SELECT load_extension('/tmp/evil.so')", "native code"),
            ("SELECT 1; DROP TABLE ORDHDR", "statement stacking"),
        ]
        step("tools/call run_sql: things the model must not be able to do")
        for sql, label in attacks:
            r = client.call_tool("run_sql", {"query": sql})
            verdict = "[red]refused[/red]" if r["isError"] else "[green]allowed[/green]"
            out.print(f"{verdict}  {label:19} {r['content'][0]['text']}")
            time.sleep(pause / 2)

        step("tools/call run_sql: a read the typed tools can't do")
        sql = (
            "SELECT ST AS state, COUNT(DISTINCT ORD_NO) AS backorders, "
            "ROUND(SUM((l.QTY_ORD - l.QTY_SHP) * l.UNIT_PRC) / 100.0, 2) AS dollars_waiting "
            "FROM ORDHDR h JOIN CUSTMAST c USING (CUST_NO) JOIN ORDLIN l USING (ORD_NO) "
            "WHERE h.STAT_CD = 'B' GROUP BY ST ORDER BY dollars_waiting DESC"
        )
        out.print(Syntax(sql, "sql", theme="ansi_dark", background_color="default", word_wrap=True))
        r = client.call_tool("run_sql", {"query": sql})["structuredContent"]
        grid = Table(*r["columns"], box=None, header_style="bold")
        for row in r["rows"]:
            grid.add_row(*[str(v) for v in row])
        out.print(grid)
        out.print(f"[dim]{r['row_count']} rows in {r['elapsed_ms']} ms[/dim]")


@app.command()
def ask(
    question: str = typer.Argument(..., help="A question about customers or orders."),
    db: Path = typer.Option(None, help="SQLite file. Defaults to the demo database."),
    model: str = typer.Option(
        None, help="Claude model. Defaults to $RELIC_MODEL or claude-opus-5-5."
    ),
) -> None:
    """Ask Claude a question; it can only answer through this MCP server's tools."""

    from relic.agent import DEFAULT_MODEL
    from relic.agent import ask as run_ask

    path = ensure_db(db or default_db())

    def on_step(kind: str, data: dict[str, Any]) -> None:
        if kind == "call":
            out.print(f"[cyan]→ {data['name']}[/cyan] {json.dumps(data['arguments'])}")
        else:
            mark = "[red]✗[/red]" if data["is_error"] else "[green]✓[/green]"
            first = data["text"].strip().splitlines()[0][:100] if data["text"].strip() else ""
            out.print(f"  {mark} [dim]{first}[/dim]")

    started = time.perf_counter()
    try:
        with StdioClient(_server_command(path)) as client:
            res = run_ask(question, client, model=model or DEFAULT_MODEL, on_step=on_step)
    except MCPClientError as exc:
        err.print(f"[red]MCP error {exc}[/red]")
        raise typer.Exit(1) from exc
    out.print(Panel(res.answer, title="answer", border_style="green"))
    out.print(
        f"[dim]{len(res.tool_calls)} tool calls, {res.turns} model turns, "
        f"{res.input_tokens} in / {res.output_tokens} out tokens, "
        f"{time.perf_counter() - started:.1f}s[/dim]"
    )
