# relic

[![CI](https://github.com/JeffreyEscobar/relic/actions/workflows/ci.yml/badge.svg)](https://github.com/JeffreyEscobar/relic/actions/workflows/ci.yml)

An MCP server written from scratch, no SDK, that puts a 1998-era order system behind tools an LLM can use safely. The database has the usual legacy problems: six-letter table names, zero-padded customer numbers, dates stored as `19970303`, money in cents, a status column of single-letter codes, and a tax ID column nobody should ever read. The server translates all of that into clean, typed JSON and refuses anything that isn't a read.

![relic tour: discovery, typed tools, four refused attacks, one raw SQL read](docs/demo.gif)

The recording is `relic tour`. It discovers the server, lists the tools, calls two of them, tries four things a model must never be able to do (a write, a read of the tax ID column, loading native code, stacking a second statement), and then runs one read the typed tools can't answer.

## Quick start

```bash
git clone https://github.com/JeffreyEscobar/relic.git && cd relic
make install
make test      # 58 tests, about 5 seconds, no API key
make tour      # the walkthrough above, offline
```

Point any MCP client at it. For clients that read an `mcpServers` config:

```json
{
  "mcpServers": {
    "relic": { "command": "/path/to/relic/.venv/bin/relic", "args": ["serve"] }
  }
}
```

Or run it over HTTP with `relic serve --transport http` (port 8765, endpoint `/mcp`).

## Why build the protocol by hand

The official SDK hides the parts worth understanding. Writing the JSON-RPC layer directly meant dealing with what an SDK user never sees:

- **Two protocol eras.** Versions 2024-11-05 through 2025-11-25 open with an `initialize` handshake. The 2026-07-28 version dropped it: every request carries its version in `_meta`, the client calls `server/discover` instead, and results say whether they can be cached. relic speaks all five versions and picks the era from the first message.
- **Version negotiation.** A request for a version the server doesn't speak gets error `-32022` with the supported list, so the client can retry.
- **Streamable HTTP.** One `POST /mcp` endpoint, `202` for notifications, `405` for `GET` and `DELETE`, `Origin` checks against DNS rebinding, and `Accept` and `Content-Type` validation.
- **Input validation.** A small JSON Schema validator checks every tool call against the tool's `inputSchema` and returns an error message written for the model, so it can fix its own call.

The test suite runs the official `mcp` Python SDK as a client against relic, over stdio and over HTTP, in both eras. That is the proof the hand-written protocol is real MCP and not something that only talks to itself.

## Tools

| Tool | What it does |
|---|---|
| `find_customers` | Search accounts by name, city, state or status |
| `get_customer` | One account: address, credit limit, order counts, open dollars |
| `list_orders` | Orders filtered by customer, status and date range (ISO dates in, ISO dates out) |
| `get_order` | One order with its lines: ordered, shipped, backordered, stock on hand |
| `describe_table` | The data dictionary, so the model can learn what `STAT_CD = 'H'` means |
| `run_sql` | One read-only `SELECT`, for questions the typed tools can't answer |

There is also a resource (`relic://data-dictionary`, plus a template per table) and a prompt, `order_investigation`, that walks a model through a late-order question.

## Guardrails on `run_sql`

Giving a model raw SQL against a production database is the risky part, so it gets several layers:

1. The connection is opened read-only (`mode=ro`). Even a bug in the layers below can't write.
2. A parser accepts one statement that starts with `SELECT` or `WITH`. Comments are stripped first, so `/* */ DELETE` doesn't slip through.
3. SQLite's authorizer checks every column and function the query touches. `CUSTMAST.TAX_ID` is denied even inside a CTE or a subquery, and only an allowlist of functions runs, so `load_extension()` is out.
4. A progress handler kills any query that runs past 2 seconds, and results are capped at 200 rows.

Every tool call is written to an audit log (`--audit-log calls.jsonl`) with its arguments, whether it succeeded, and the error text when it was refused.

## Asking it a question

`relic ask` connects Claude (`claude-opus-5-5`) to the server over stdio. The model has no other way to see the data.

```bash
relic ask "Which customers on credit hold still have open or backordered orders, and how much do they owe in total?"
```

A live run of that question (December 2026) took 6 tool calls over 5 turns: 7 customers on credit hold, 8 backordered orders between them and no open ones, $8,032.03 in order value with $4,267.57 still unshipped. Both totals match a direct query against the database. The model also pointed out that the database has no invoice or payment table, so "how much do they owe" can't be answered exactly from this data. 20,419 input and 1,915 output tokens, 17.8 seconds, about $0.12. The full transcript is in [docs/ask-example.txt](docs/ask-example.txt).

## Layout

```
src/relic/
  legacy.py     builds the 1998 database (seeded, so every run gets the same data)
  sqlguard.py   the run_sql layers above
  schema.py     JSON Schema validation for tool arguments
  tools.py      the six tools
  protocol.py   JSON-RPC, both protocol eras, resources, prompts
  transport.py  stdio and streamable HTTP
  agent.py      the `ask` loop
```

## License

MIT
