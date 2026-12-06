# Payment routing orchestrator

**Evidence in the hot path, AI at the edges.**

Given a card authorization about to be sent, it decides which payment service
provider should receive it — on empirical approval evidence, at a fee tolerance
the operator states in real units. If the attempt declines, a state machine
keyed on the decline's error class decides what happens next: same PSP later,
failover now, a different channel, or stop. The routing decision itself is
deterministic and auditable; no language model runs inside it.

Built by Bryan Rodríguez Abarca — a payments product manager who decides where
a model earns its place, and where it doesn't. More at
https://vryahn.com/work/routing

Built and shipped inside Claude Code: the engine, the AI edge layer, the eval
harness, the web UI, the API and this README were produced in agentic sessions
— one orchestrating session delegating to subagents (backend, UI, publish, case
study) — and are gated by the tests and evals you can run yourself. The
engineering discipline is the same one described in
[nutri.](https://vryahn.com/work/nutri): conventions the agent must load,
structural guardrails, and a machine — not a promise — as the definition of
done. The guardrails caught what would otherwise have shipped: a rewrite that
dropped every API path (found by post-deploy verification), a UI mislabeling
valid issuers as unseen, and two wrong assumptions of the author's (a
page-count rule, a DNS setup) that subagents refused to act on.

**Live demo** https://orchestrator.vryahn.com · **Case study**
https://vryahn.com/work/routing · **API** [`api/README.md`](api/README.md) ·
**MCP** [`MCP.md`](MCP.md)

On 84,011 synthetic first attempts from days 22–31, the deployed tables and decision function give a **71.93% modeled approval score** at `cost_bias=0`. Historical first-attempt approval in that sample was **66.13%** (55,557 approvals). The **+5.80 pp modeled difference** uses a conservative Wilson estimate and a synthetic comparison group. Training uses 175,989 first attempts from days 1–21. [Replay results](backtest_summary.json).

## Run it

Use Python 3.12. The API, MCP SDK and runtime dependencies are pinned with hashes in `requirements.txt`. The development lock adds the data-generation and replay libraries.

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python cli.py --txn-file demo_transactions.json   # 8 decision-boundary cases
.venv/bin/uvicorn api.index:app --reload --port 8000        # API on /api/*
```

The tables the engine reads (`routing_tables.json`, `routing_meta.json`) are
committed, so a fresh clone routes — and deploys — without the offline
pipeline. Regenerate them only if the data model changes:

```bash
.venv/bin/python synth_attempts.py         # seeded ~300k attempts -> attempts.parquet
.venv/bin/python build_routing_tables.py   # -> routing_tables.json, routing_meta.json
.venv/bin/python backtest.py --json > backtest_summary.json
.venv/bin/python tests.py                  # engine
.venv/bin/python tests_ai.py               # AI edges + HTTP contract
.venv/bin/python evals/decline_eval.py     # normalizer against the golden set
```

## Architecture

```mermaid
flowchart LR
    subgraph offline["OFFLINE — batch, once per rebuild"]
        G["synth_attempts.py<br/>seeded generator"] --> A[("attempts.parquet<br/>1 row = 1 attempt, ~300k")]
        A -->|"build_routing_tables.py"| T[("routing_tables.json + routing_meta.json<br/>segment x PSP: n, approvals, p_hat, Wilson LB<br/>4-level hierarchy")]
        A -->|"backtest.py — train d1-21, test d22-31"| B["backtest_summary.json<br/>out-of-sample lift"]
    end

    subgraph edgein["EDGE IN — language to enum"]
        RAW["raw PSP decline<br/>ISO 8583 / decline_code / refusalReason / bank prose"] --> N{"decline_normalizer.py<br/>table / optional synthetic LLM / abstain"}
        EV["evals/ — 48 golden declines<br/>accuracy by route, hallucination gate"] -.->|"scores"| N
    end

    subgraph online["ONLINE — pure engine, never touches raw data"]
        X["txn: amount, bin6/issuer, funding,<br/>channel, attempt #, error history"] --> D{"decide(txn, config)"}
        T --> D
        N -->|"error_class"| D
        D --> S1["1. resolve segment per PSP<br/>walk L0 to L3 until n >= min_support"]
        S1 --> S2["2. score = Wilson LB x amount x (1 - fee)<br/>= expected net collected"]
        S2 --> S3["3. pick PSP — cost_bias 0..1 maps to<br/>fee tolerance 0..10pp; psps_down excluded"]
        S3 --> S4["4. retry state machine<br/>keyed on last error_class"]
        S4 --> R["Decision: next_action, ranked_psp,<br/>eligible_psps, reasoning"]
    end

    R --> OPS["ops.py — route, explain, simulate,<br/>evidence, normalize, backtest"]
    B --> OPS
    OPS --> CLI["cli.py"]
    OPS --> API["api/index.py — FastAPI on Vercel<br/>+ public/ web UI, same origin"]
    OPS --> MCP["mcp_server.py — 6 MCP tools"]
```

## Why this design

- **Offline/online split.** `decide(txn, config) -> Decision` is pure. It loads
  pre-materialized tables once and never reads raw attempts, so the decision is
  microseconds, testable without a database, and auditable after the fact. It is
  the same boundary you would draw in production between a reconciliation layer
  and a routing layer.
- **Segment hierarchy with fallback.** L0 is `gateway_group × funding ×
  issuer_bucket × amount_band`; L3 is `gateway_group` alone. Support is resolved
  per PSP, one dimension at a time (amount band → issuer → funding), until a cell
  clears `min_support` (default 200), and the level used is reported with the
  decision. The channel is first-class and never dropped: user-present and
  off-session are different worlds.
- **Wilson lower bound, not the raw rate.** A segment with 3/3 approvals is not a
  100% segment. The bound shrinks toward zero as support thins, so a
  well-evidenced 78% beats a lucky 100% without a separate confidence rule
  bolted on.
- **`cost_bias` as an explicit knob, in real units.** The trade-off is stated as
  "percentage points of approval I will give up for a cheaper PSP" —
  `tolerance = cost_bias × 10pp`, and the cheapest PSP within that tolerance of
  the best approver wins. A blended score would let a fractions-of-a-point fee
  difference silently outvote a double-digit approval gap; a tolerance filter
  cannot. On the same test cohort, the modeled scores at `cost_bias` 0, 0.5 and 1 are 71.93%, 71.46% and 69.69%.
- **One decision across interfaces.** `next_action` supplies the action, its associated PSP when applicable, and its reason. A hard stop or review has no immediate route. A recognized generic decline can permit one eligible alternative. Unknown or ambiguous outcomes require review. The statistical winner remains available as `ranked_psp`.

## Where AI belongs — and where it does not

**There is no LLM inside `decide()`.** Money should not move on a sampled token.
The language model is confined to the two edges where natural language actually
is the problem.

**Decline normalization.** The public API handles known codes locally and abstains on an unclassified cause. An operator can opt in to external classification of exact, built-in synthetic examples through MCP. It requires server setting `ORCH_ENABLE_SYNTHETIC_LLM=1` and per-call `allow_synthetic_llm=true`. Free-form visitor messages remain local. A low-confidence or malformed model response yields `unclassified` and review.

**Evaluation.** The offline suite reports classification coverage and errors by class, plus the action reached after abstention. The historical 48/48 mixed table/model result used an earlier policy. The committed baseline records that run separately. Reproduce the current offline result with `python evals/decline_eval.py`.

**Out — `mcp_server.py`.** Six MCP tools — `route_transaction`,
`explain_decision`, `simulate`, `segment_evidence`, `normalize_decline`,
`backtest_summary` — let an agent operate the engine in English. The agent can
interrogate every decision and change none of them. See [`MCP.md`](MCP.md).

## Durable outbox

`ledger.py` records a routing decision and its downstream event as one atomic
SQLite transaction (`attempts` + `outbox`, stdlib `sqlite3`), then `drain()`
publishes un-published events at-least-once. Read `ledger.py`'s and
`drain()`'s docstrings for the invariants; `tests_ledger.py` proves them
(atomicity under a forced failure, idempotent replay, crash-mid-drain, and
durability across a reconnect).

This does not run in the deployed demo -- Vercel's filesystem is read-only,
and `api/index.py` never imports `ledger` or `worker`. It runs in the repo,
the container, and the tests.

```bash
.venv/bin/python tests_ledger.py           # ALL TESTS PASSED
LEDGER_DB=/tmp/demo.db .venv/bin/python -c "
import ledger
ledger.record_decision({'amount': 250, 'gateway': 'checkout'}, {'route_psp': 'psp-a'}, 'demo-1')
"
LEDGER_DB=/tmp/demo.db .venv/bin/python worker.py   # drains the outbox to outbox_sink.jsonl, loops
```

```bash
docker build -t orchestrator .
docker run --rm -p 8000:8000 orchestrator
docker volume create orchestrator-data
docker run --rm -v orchestrator-data:/data orchestrator python -c "import ledger; ledger.record_decision({'amount': 250, 'gateway': 'checkout'}, {'route_psp': 'psp-b'}, 'example-1')"
docker run --rm -v orchestrator-data:/data orchestrator python worker.py
```

The container runs as UID 10001. The worker and seed share a volume for SQLite and JSONL. Use a local POSIX filesystem supporting file locks. A replay with a changed transaction raises a conflict. The worker publishes at least once, deduplicates by event ID in the durable sink, and reports backlog age and publish errors without event bodies.

## Runtime checks

Run the core checks on demand from **Actions → Runtime checks → Run workflow**, selecting `main`, or use the GitHub CLI:

```sh
gh workflow run startup.yml --repo vryahn/payment_orchestrator --ref main
```

The workflow tests clean API and MCP startup, routing and replay reproducibility, dependency vulnerabilities, aggregate funnel reporting, and parity across the browser, REST API, and MCP for all eight demo scenarios. It also runs on pushes and pull requests targeting `main`. Vercel runs the release checks during its build.

The operator maintains a scheduled full validation suite that runs the core checks alongside additional audit controls and live production checks.

## Operating the demo

The routing case study and demo send first-party, anonymous event counts for the visitor funnel. The collector stores daily totals for a fixed set of actions. It skips the research pilot and respects Global Privacy Control and Do Not Track. [Event definitions, retention and operator report](analytics/README.md).

The operator can check an uncertain sandbox card authorization at its original Stripe account. The read-only command verifies the provider reference, capture, and the linked balance entry. [Stripe sandbox reconciliation](docs/stripe_reconciliation.md).

## Limitations

- The generator assigns first attempts randomly using fixed PSP weights. The replay scores the selected PSP using the TRAIN Wilson lower bound for its segment and reports observed outcomes for the historical assignment. Capacity, real merchant costs, fraud losses, capture and settlement require operational data.
- The demo recommends a next action. No real payment submission, 3DS challenge or calendar scheduling occurs. The SQLite outbox is a separate local example.
- The evaluation set is small. The historical model score does not establish accuracy on new bank messages.

## File map

| file | purpose |
|---|---|
| `synth_attempts.py` | seeded generator for `attempts.parquet`; channel mix, PSP fees, approval model, error mix and retry behavior documented at the top |
| `build_routing_tables.py` | builds `routing_tables.json` (segment × PSP: n, approvals, `p_hat`, `wilson_lb`, all 4 levels) and `routing_meta.json` (amount-band edges, issuer whitelist, bin6 → issuer map, PSP fees, error-class enum) |
| `orchestrator.py` | the engine: `decide(txn, config) -> Decision`, `Config` dataclass. Stdlib only |
| `decline_normalizer.py` | PSP decline dialects → the engine's `error_class` enum: local table, optional synthetic examples, explicit abstention |
| `ops.py` | the operator functions (route, explain, simulate, evidence, normalize, backtest) shared by the API and MCP |
| `api/index.py` | FastAPI on Vercel; contract in `api/README.md` |
| `mcp_server.py` | MCP stdio server, six tools; see `MCP.md` |
| `cli.py` | CLI front end: one transaction via flags, or a batch via `--txn-file` |
| `public/` | static web UI, served by Vercel from the same origin as the API |
| `demo_transactions.json` | 8 decision-boundary transactions with `why_interesting` notes |
| `backtest.py` | TRAIN days 1–21 / TEST days 22–31 replay at `cost_bias` 0 / 0.5 / 1.0; `--json` emits the summary on stdout |
| `evals/` | 48 golden declines, the scoring runner, and the recorded baseline |
| `tests.py` / `tests_ai.py` | assert-based checks: the engine, then the AI edges and the HTTP contract |
| `ledger.py` | transactional outbox: `record_decision`, `drain` (stdlib `sqlite3`, gitignored `ledger.db`, not imported by `api/index.py`) |
| `worker.py` | drains the outbox in a loop, publishes to a JSONL sink deduplicated by event id |
| `tests_ledger.py` | assert-based checks for the outbox: atomicity, idempotency, crash-mid-drain, durability |
| `Dockerfile` / `.dockerignore` | single-stage `python:3.12-slim` image; default CMD runs the API, override it (`python worker.py`) to run the drain worker |

---

Bryan Rodríguez Abarca · [vryahn.com](https://vryahn.com) · Started from a
technical exercise, generalized as a personal project. Synthetic data.
