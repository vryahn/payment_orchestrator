# Routing demo funnel

The routing case in English and Spanish records a case view. Its demo links carry the fixed marker `from=routing`. The demo consumes the marker when it opens, then counts a first scenario only after a visitor selects a built-in scenario and its decision renders. A subsequent repository or contact action counts as the first exit. These two milestones are each counted once per case-referred demo document. A copied marked link also counts as a case-referred open. Reloading the demo is a direct open. Link activations measure intent. Delivery of email, successful contact and hiring outcomes are outside this funnel.

## Read the numbers

In the Cloudflare dashboard, open **D1 → routing-funnel → Console** and run [report.sql](report.sql). It returns the previous 29 UTC dates plus today. The denominators for the two percentages are case-referred demo opens and their first completed scenarios respectively. A missing denominator yields SQL `NULL`. Case views and opens count documents across origins. The same person can visit more than once, several demos can open from one case, and visits can span the UTC reporting boundary.

To inspect one day, run the following query. `traffic` is the default population. Controlled checks use the separate `verification` population.

```sql
SELECT event, scenario, action, n FROM funnel WHERE day=date('now') AND sample='traffic' ORDER BY event, scenario, action;
```

| Event | Meaning |
|---|---|
| `case_view` | The routing case opened. |
| `demo_open` | The demo opened from the marked case link or directly. |
| `scenario_complete` | First successful selection of that built-in scenario per document, with its resulting action. |
| `journey_step` | First completed scenario, or first subsequent outbound action, in a case-referred demo document. |
| `repo_click` / `contact_click` | First activation per action per document, including a successful email copy. |

## Collection and operation

The browsers send a form POST to `https://orchestrator.vryahn.com/api/funnel`. Vercel rewrites it to the dedicated `routing-funnel` Cloudflare Worker. The Worker allows the portfolio and demo origins, validates each event and its fixed values, and atomically increments one D1 counter before replying with HTTP 204. An unavailable store returns 503. No public endpoint reads the totals. Open browser clients can send valid events, so the totals are directional. Browser blocking and navigation failures can also affect counts.

The application stores the UTC day, test/traffic classification, event, scenario number, action and count. Its database has no visitor ID, IP address, page URL, advertising identifier or financial data. Worker application logging is disabled. Network providers still handle the connection. The daily purge at 03:17 UTC removes rows older than the 90-date reporting window. DNT/GPC skip collection, as does the research visit marker `pilot=1`.

The Worker source is [funnel.mjs](funnel.mjs). Deploy it as an ES module with the D1 binding `DB` pointing to `routing-funnel`, initialize [schema.sql](schema.sql), enable its workers.dev endpoint and set cron to `17 3 * * *`. The Worker has a separate deployment from the Vercel site. Run `node analytics/test_funnel.mjs` on Node 24 to verify validation, storage, reporting and expiry locally. For a production check, the browser harness may append `?sample=verification` to the telemetry POST only. The database keeps these rows out of the visitor report.
