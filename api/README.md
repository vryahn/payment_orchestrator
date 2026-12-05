# HTTP API

FastAPI on Vercel's Python runtime. `vercel.json` rewrites `/api/(.*)` to
`/api/index`; static files in `public/` are served by Vercel directly, so the UI
and the API share an origin and no CORS setup is needed.

All eight business endpoints call `ops.py`. The API and MCP share the same deterministic engine. Production includes FastAPI and the MCP SDK. The routing path reads the committed TRAIN tables on startup.

Vercel routes the separate `POST /api/funnel` telemetry endpoint to the aggregate collector. Its allowed origins are the routing demo and the portfolio. [Fields and operator report](../analytics/README.md).

Release checks exercise the production entry point, deterministic policy, offline normalizer and the committed replay summary. CI also regenerates the tables and compares the replay against the served artifact.

Run locally:

```bash
.venv/bin/uvicorn api.index:app --reload --port 8000
```

## Endpoints

| method | path | body | returns |
|---|---|---|---|
| GET | `/api/cases` | — | the 8 demo transactions verbatim: `[{txn, cost_bias, why_interesting}]` |
| GET | `/api/meta` | — | `{psps, fees_pct, funding, gateways, error_classes, sample_bins, amount_bands, amount_band_edges}` |
| POST | `/api/decide` | txn body | the engine's decision dict as-is |
| POST | `/api/simulate` | txn body | `{cost_bias_sweep, psps_down_scenarios}` |
| POST | `/api/evidence` | `{amount, bin6, funding, gateway}` | `{psp: {level, segment_used, n, approvals, p_hat, wilson_lb}}` |
| POST | `/api/normalize` | `{psp, raw_code?, raw_message?}` | `Normalized` + `error_class_options` |
| GET | `/api/normalize/samples` | — | ~12 curated raw declines for a dropdown |
| GET | `/api/backtest` | — | the cached backtest headline (never replayed at request time) |

Transaction body:

```json
{
  "amount": 250,
  "bin6": "596546",
  "funding": "debit",
  "gateway": "checkout",
  "attempt_number": 1,
  "cost_bias": 0,
  "psps_down": [],
  "error_history": [{"psp": "psp-a", "error_class": "insufficient_funds"}]
}
```

`amount` and `gateway` are required. `next_action.kind` is one of `route`, `retry`, `wait`, `authenticate`, `change_channel`, `stop` or `review`. Use `next_action.psp` and `next_action.reason` with it. `route_psp` is populated only for an immediate route or retry. `ranked_psp` preserves the best-scoring eligible provider for audit. Both a valid terminal decision and an outcome requiring review can have a null route. Invalid inputs return HTTP 400.

## curl

```bash
BASE=http://localhost:8000
TXN='{"amount":250,"bin6":"596546","funding":"debit","gateway":"checkout","cost_bias":0}'

curl -s $BASE/api/cases | jq '.[0].why_interesting'
curl -s $BASE/api/meta | jq '{psps, error_classes}'
curl -s $BASE/api/backtest | jq '{headline_lift_pp, n_test_txns}'
curl -s $BASE/api/normalize/samples | jq '.[0]'

curl -s -XPOST $BASE/api/decide   -H 'content-type: application/json' -d "$TXN" | jq '{route_psp, static_default}'
curl -s -XPOST $BASE/api/simulate -H 'content-type: application/json' -d "$TXN" | jq '.cost_bias_sweep'
curl -s -XPOST $BASE/api/evidence -H 'content-type: application/json' \
  -d '{"amount":250,"bin6":"596546","funding":"debit","gateway":"checkout"}' | jq '."psp-a"'
curl -s -XPOST $BASE/api/normalize -H 'content-type: application/json' \
  -d '{"psp":"psp-c","raw_code":"Not enough balance"}' | jq '{error_class, source}'

# retry plan after a decline, on the same available PSP
curl -s -XPOST $BASE/api/decide -H 'content-type: application/json' -d '{
  "amount":320,"bin6":"528772","funding":"debit","gateway":"recurring","attempt_number":2,
  "error_history":[{"psp":"psp-c","error_class":"insufficient_funds"}]
}' | jq '.next_action'
```

## Decline text and provider access

Public REST handles known codes by table lookup and returns `unclassified` on a miss. It never forwards visitor input to a model. The optional synthetic provider flow is available through the [MCP tools](../MCP.md).
