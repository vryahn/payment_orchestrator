"""Assert-based checks for the AI edges and the HTTP surface. Kept separate from
tests.py: that file guards the deterministic engine, this one guards everything
wrapped around it. No framework -- run directly:

    .venv/bin/python tests_ai.py

Runs green with no API keys set: the LLM route is exercised only for its
failure behaviour (fallback, enum gate), never for a network call.
"""
import json
import os
import sys

import decline_normalizer as dn
import ops
from decline_normalizer import normalize
from fastapi.testclient import TestClient
from orchestrator import ALL_PSPS, ERROR_CLASSES

from api.index import app

FAILS, RUN = [], []
KEY_VARS = ("GEMINI_KEY", "VITE_GEMINI_KEY", "MISTRAL_KEY", "VITE_MISTRAL_KEY")


def check(name, cond):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}")
    RUN.append(name)
    if not cond:
        FAILS.append(name)


def main():
    client = TestClient(app)

    # 1. deterministic table: one hit per PSP dialect, no network involved
    table_cases = [
        ("psp-a", "51", None, "insufficient_funds", "ISO 8583 numeric"),
        ("psp-b", "authentication_required", None, "bank_auth_required", "Stripe-like decline_code"),
        ("psp-c", "FRAUD-CANCELLED", None, "fraud_risk", "Adyen-like refusalReason"),
        ("psp-d", None, "Insufficient funds", "insufficient_funds", "free bank text"),
    ]
    for psp, code, msg, expected, dialect in table_cases:
        got = normalize(psp, code, msg)
        check(f"table hit ({dialect}): {psp} {code or msg} -> {expected}",
              got.error_class == expected and got.source == "table" and got.confidence == 1.0)

    check("table lookup is case/space insensitive",
          normalize("psp-c", "  not enough BALANCE ").error_class == "insufficient_funds")

    # 2. no key configured -> safe fallback, never a crash and never a guess
    saved = {k: os.environ.pop(k, None) for k in KEY_VARS}
    dn._CACHE.clear()
    try:
        miss = normalize("psp-d", None, "Account holder is deceased per issuer notice")
        check("no key -> fallback to generic_decline",
              miss.error_class == "generic_decline" and miss.source == "fallback")
        check("fallback explains itself", "no LLM key" in miss.reasoning)
        check("no code and no message -> fallback",
              normalize("psp-a").source == "fallback")
        check("unknown PSP does not crash", normalize("psp-zzz", "05").error_class in ERROR_CLASSES)

        # 3. the enum gate: whatever the route, the class is always one the retry
        #    state machine understands.
        with open("evals/golden_declines.json") as f:
            golden = json.load(f)
        classes = {normalize(c["psp"], c.get("raw_code"), c.get("raw_message")).error_class
                   for c in golden}
        check(f"every golden case lands inside the enum ({len(golden)} cases)",
              classes <= set(ERROR_CLASSES))

        # a model returning a class outside the enum must be discarded, not passed on
        dn._CACHE.clear()
        os.environ["GEMINI_KEY"] = "test-key-not-used"
        dn._gemini = lambda key, prompt: ({"error_class": "chargeback_imminent",
                                           "confidence": 0.99, "reasoning": "x"}, "gemini:test")
        gated = normalize("psp-d", None, "some unmapped bank prose")
        check("hallucinated class is discarded, not forwarded",
              gated.error_class == "generic_decline" and gated.source == "fallback"
              and "not a valid error class" in gated.reasoning)

        dn._CACHE.clear()
        dn._gemini = lambda key, prompt: ({"error_class": "fraud_risk",
                                           "confidence": 0.2, "reasoning": "x"}, "gemini:test")
        lowconf = normalize("psp-d", None, "other unmapped bank prose")
        check("low-confidence LLM answer is discarded",
              lowconf.error_class == "generic_decline" and lowconf.source == "fallback")

        # the per-instance rate cap trips into the deterministic fallback
        dn._CACHE.clear()
        dn._llm_window_start = dn.time.monotonic()
        dn._llm_window_calls = dn.LLM_MAX_PER_WINDOW
        capped = normalize("psp-d", None, "yet another unmapped bank prose")
        check("LLM rate cap -> fallback, never an upstream call",
              capped.error_class == "generic_decline" and capped.source == "fallback"
              and "rate cap" in capped.reasoning)
        check("rate-cap fallback is not cached for later callers",
              ("psp-d", None, "yet another unmapped bank prose") not in dn._CACHE)
        seen, real = [], dn._classify_with_llm
        dn._classify_with_llm = lambda *a: seen.append(a) or real(*a)
        try:
            normalize("p" * 500, "X" * 5000, None)
        finally:
            dn._classify_with_llm = real
        check("psp and raw_code are capped before the prompt",
              len(seen[0][0]) == dn.MAX_PSP_CHARS and len(seen[0][2]) == dn.MAX_CODE_CHARS)
        dn._llm_window_calls = 0
    finally:
        os.environ.pop("GEMINI_KEY", None)
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
        dn._CACHE.clear()

    # 4. HTTP contract over the 8 demo cases
    cases = client.get("/api/cases").json()
    check("GET /api/cases returns the 8 demo transactions", len(cases) == 8)
    for i, item in enumerate(cases):
        body = dict(item["txn"])
        body["cost_bias"] = item.get("cost_bias", 0)
        r = client.post("/api/decide", json=body)
        d = r.json()
        check(f"POST /api/decide demo case {i}",
              r.status_code == 200
              and d["route_psp"] in ALL_PSPS
              and set(d) >= {"route_psp", "static_default", "eligible_psps", "retry_policy", "reasoning"}
              and all(set(v) >= {"p_wilson", "p_hat", "fee_pct", "expected_net", "segment_used",
                                 "n_support", "insufficient_data"} for v in d["eligible_psps"].values())
              and set(d["retry_policy"]) >= {"should_retry_on_fail", "stop_reason",
                                             "next_psp_candidates", "when"})

    m = client.get("/api/meta").json()
    check("GET /api/meta carries the whole vocabulary",
          set(m) >= {"psps", "fees_pct", "funding", "gateways", "error_classes",
                     "sample_bins", "amount_bands"}
          and m["error_classes"] == list(ERROR_CLASSES) and len(m["sample_bins"]) <= 15)

    base = {"amount": 250, "bin6": "596546", "funding": "debit", "gateway": "checkout"}
    sim = client.post("/api/simulate", json=base).json()
    check("POST /api/simulate sweeps 5 cost_bias points and every single-PSP outage",
          len(sim["cost_bias_sweep"]) == 5 and len(sim["psps_down_scenarios"]) == len(ALL_PSPS)
          and all({"cost_bias", "route_psp", "expected_net"} <= set(s) for s in sim["cost_bias_sweep"]))

    ev = client.post("/api/evidence", json=base).json()
    check("POST /api/evidence reports raw counts per PSP",
          set(ev) == set(ALL_PSPS)
          and all(set(v) == {"level", "segment_used", "n", "approvals", "p_hat", "wilson_lb"}
                  for v in ev.values())
          and all(v["approvals"] <= v["n"] for v in ev.values()))

    nz = client.post("/api/normalize", json={"psp": "psp-b", "raw_code": "do_not_honor"}).json()
    check("POST /api/normalize returns the class plus the enum",
          nz["error_class"] == "generic_decline" and nz["source"] == "table"
          and nz["error_class_options"] == list(ERROR_CLASSES))

    samples = client.get("/api/normalize/samples").json()
    check("GET /api/normalize/samples returns ~12 labelled raw declines",
          10 <= len(samples) <= 14
          and all({"psp", "raw_code", "raw_message", "label"} == set(s) for s in samples))

    bt = client.get("/api/backtest").json()
    check("GET /api/backtest serves the cached headline with its caveats",
          isinstance(bt["headline_lift_pp"], float) and bt["caveats"])

    check("invalid body -> 400 with an error message",
          client.post("/api/decide", json={"gateway": "checkout"}).status_code == 400
          and "error" in client.post("/api/decide", json={"gateway": "checkout"}).json())

    # 4b. A /api/cases item posts straight back, unedited. The loop above still
    # reshapes by hand because that is what a caller USED to have to do; this
    # asserts they no longer have to.
    raw_case = cases[0]
    round_trip = client.post("/api/decide", json=raw_case)
    flat = dict(raw_case["txn"]); flat["cost_bias"] = raw_case.get("cost_bias", 0)
    check("POST /api/decide accepts a /api/cases item unmodified",
          round_trip.status_code == 200
          and round_trip.json()["route_psp"] == client.post("/api/decide", json=flat).json()["route_psp"])
    check("POST /api/simulate accepts a /api/cases item unmodified",
          client.post("/api/simulate", json=raw_case).status_code == 200)
    check("a top-level key beats the same key nested under txn",
          client.post("/api/decide", json={"txn": {"amount": 250, "gateway": "checkout"},
                                           "gateway": "pos"}).json()["reasoning"]
          != client.post("/api/decide", json={"txn": {"amount": 250, "gateway": "checkout"}}
                         ).json()["reasoning"])
    check("a txn that is not an object is left alone rather than crashing",
          client.post("/api/decide", json={"txn": "nonsense", "amount": 250,
                                           "gateway": "checkout"}).status_code == 200)

    # 4c. The hand-written requestBody schemas exist because the handlers take a
    # bare dict (see api/index.py). Hand-written means they can drift, so pin them
    # to the fields _txn_args actually reads.
    import inspect
    import re as _re

    from api.index import _TXN_FIELDS, _txn_args

    spec = client.get("/openapi.json").json()
    reads = set(_re.findall(r'body\.get\("([a-z_0-9]+)"', inspect.getsource(_txn_args)))
    check("the documented txn fields are exactly the ones _txn_args reads",
          reads - {"txn"} == set(_TXN_FIELDS))

    for path in ("/api/decide", "/api/simulate"):
        props = spec["paths"][path]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
        check(f"{path} documents its real fields, not an empty object",
              set(_TXN_FIELDS) <= set(props) and "txn" in props)
        check(f"{path} documents the 400 it actually returns",
              "error" in spec["paths"][path]["post"]["responses"]["400"]["content"]
              ["application/json"]["schema"]["properties"])

    norm_props = (spec["paths"]["/api/normalize"]["post"]["requestBody"]["content"]
                  ["application/json"]["schema"]["properties"])
    check("/api/normalize documents psp/raw_code/raw_message",
          {"psp", "raw_code", "raw_message"} == set(norm_props))

    # 5. MCP tools are importable and return well-formed payloads (no server needed)
    import mcp_server as srv
    check("MCP route_transaction returns a decision",
          srv.route_transaction(amount=250, gateway="checkout", bin6="596546",
                                funding="debit")["route_psp"] in ALL_PSPS)
    check("MCP explain_decision returns prose with the reasoning trail",
          "reasoning trail:" in srv.explain_decision(amount=250, gateway="checkout"))
    check("MCP simulate returns both sweeps",
          set(srv.simulate(amount=250, gateway="checkout")) ==
          {"cost_bias_sweep", "psps_down_scenarios"})
    check("MCP segment_evidence covers every PSP",
          set(srv.segment_evidence(amount=250, gateway="pos")) == set(ALL_PSPS))
    check("MCP normalize_decline returns the Normalized shape",
          set(srv.normalize_decline("psp-a", "51")) ==
          {"error_class", "confidence", "source", "provider", "reasoning"})
    check("MCP backtest_summary serves the cached headline",
          "headline_lift_pp" in srv.backtest_summary())
    check("MCP tools are registered on the server", len(srv.mcp._tool_manager.list_tools()) == 6)

    # ops is the single implementation behind both front ends
    check("API and MCP share one implementation",
          ops.route_transaction(amount=250, gateway="checkout")["route_psp"]
          == client.post("/api/decide", json={"amount": 250, "gateway": "checkout"}).json()["route_psp"])

    print(f"\n{len(RUN)} checks: {len(FAILS)} failed")
    if FAILS:
        print("FAILED:", FAILS)
        sys.exit(1)
    print("ALL AI/API TESTS PASSED")


if __name__ == "__main__":
    main()
