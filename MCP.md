# MCP server — the agent edge

`mcp_server.py` exposes the routing engine over MCP so an analyst can operate it
in English while the decision itself stays deterministic. The agent can ask
*what would route where*, *on what evidence*, and *what if the cost knob moved*
— it cannot change how any of those are computed. Every tool is a thin wrapper
over `ops.py`, the same module the HTTP API calls.

The same six tools are reachable two ways: **stdio**, running this repo locally,
or **Streamable HTTP** at `https://orchestrator.vryahn.com/mcp`, served by the
deployed API and gated by a bearer token.

## Local (stdio)

Point the config at this repo's virtualenv rather than a system Python — the
server needs the offline dependencies to run the live backtest.

**Claude Desktop** — `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "payment-routing": {
      "command": "/absolute/path/to/payment-routing-orchestrator/.venv/bin/python",
      "args": ["mcp_server.py"],
      "cwd": "/absolute/path/to/payment-routing-orchestrator"
    }
  }
}
```

**Claude Code** — same shape, in `.mcp.json` at the repo root, or:

```bash
claude mcp add payment-routing \
  /absolute/path/to/payment-routing-orchestrator/.venv/bin/python mcp_server.py
```

Setup, once:

```bash
/opt/homebrew/bin/python3.11 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python synth_attempts.py && .venv/bin/python build_routing_tables.py
```

## Remote (Streamable HTTP)

`api/index.py` mounts the same `mcp` object on the deployed API, so the hosted
tools answer from the same `ops.py` as the web demo — nothing to install:

```bash
claude mcp add --transport http payment-orchestrator \
  https://orchestrator.vryahn.com/mcp \
  --header "Authorization: Bearer <token>"
```

The token is private and deliberately not published with the demo: the browser
UI is open to anyone, the agent edge is not — an unauthenticated caller could
replay `backtest_summary(live=True)` on someone else's compute all day. It lives
in the `MCP_TOKEN` environment variable of the Vercel project; ask for it if you
need one. Without that variable the endpoint answers `503 MCP disabled`, with a
wrong or missing bearer `401` — the rest of the API stays open.

`backtest_summary(live=True)` is the one tool that behaves differently here: the
deployment ships without `attempts.parquet` or the offline dependencies, so it
errors and the committed summary (`live=False`, the default) is what answers.

## Tools

| tool | when the agent should reach for it |
|---|---|
| `route_transaction` | the authoritative `next_action`, its reason and the separate statistical winner |
| `explain_decision` | the same thing as prose: pick, per-PSP segment level and support, reasoning trail |
| `simulate` | sensitivity: route + expected net across `cost_bias` 0…1, and under additional outages combined with `psps_down` |
| `segment_evidence` | the audit view — level, n, approvals, `p_hat`, Wilson LB per PSP |
| `normalize_decline` | local normalization, with `unclassified` when the cause is unknown |
| `backtest_summary` | the out-of-sample headline lift, with caveats; `live=True` replays it (needs `attempts.parquet` + offline deps) |

## Three questions it answers well

1. *"psp-b just paged us — it's down. For a 250-unit debit checkout on BIN 596546,
   where does traffic land instead, and what does that cost us per transaction?"*
   → `simulate`, then `explain_decision` with `psps_down=["psp-b"]`.

2. *"Our recurring channel routes to psp-c. Is that a real signal or three lucky
   transactions?"* → `segment_evidence` for a recurring transaction: it returns n
   and approvals per PSP, so the answer is a count, not an opinion.

3. *"The gateway returned `refusalReason: Blocked Card` on a subscription renewal.
   Should we retry tonight?"* → `normalize_decline` first (it resolves to
   `invalid_card_info`), then `route_transaction` with that in `error_history` —
   the state machine stops the chain and says to ask the customer for a new card
   rather than burning scheduled retries.


## Interpreting results

Read `next_action.kind`, `next_action.psp` and `next_action.reason` together. Only `route` and `retry` set the immediate `route_psp`. `ranked_psp` remains available when the required action is to wait, authenticate, change channel, stop or review. `simulate` accepts the same outage list as routing and keeps those outages active throughout the sweep.

Normalization defaults to local table lookup for every transport. A trusted MCP caller may set `allow_synthetic_llm=true` for one of the exact built-in examples when the server owner has set `ORCH_ENABLE_SYNTHETIC_LLM=1` and configured a provider. Unknown free text stays local. An abstention requires review before another attempt.
