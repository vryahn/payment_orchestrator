"""Assert-based checks for the AI edges and the HTTP surface. Kept separate from
tests.py: that file guards the deterministic engine, this one guards everything
wrapped around it. No framework -- run directly:

    .venv/bin/python tests_ai.py

The optional external classifier is mocked. The tests make no provider calls.
"""
import asyncio
import json
import sys
import subprocess
from unittest.mock import patch

import cli
import decline_normalizer as dn
import ops
from decline_normalizer import normalize
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError
from orchestrator import ALL_PSPS, ERROR_CLASSES

from api.index import app

FAILS, RUN = [], []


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

    # Local surfaces share abstention. Only trusted MCP with both opt-ins can
    # classify an exact bundled example externally.
    import mcp_server as srv

    sample = {"psp": "psp-a", "raw_code": "1A", "raw_message": None}
    free_text = {"psp": "psp-d", "raw_message": "Synthetic message outside the sample catalog"}
    mocked = dn.Normalized("bank_auth_required", 0.96, "llm", "test", "synthetic test result")
    with patch.dict("os.environ", {"ORCH_ENABLE_SYNTHETIC_LLM": "1"}), patch.object(
        dn, "_classify_with_llm", return_value=mocked,
    ) as classify:
        public = client.post("/api/normalize", json={**sample, "allow_synthetic_llm": True}).json()
        tool_default = srv.normalize_decline(**sample)
        tool_free_text = srv.normalize_decline(**free_text, allow_synthetic_llm=True)
        tool_modified = srv.normalize_decline(**{**sample, "raw_code": " 1A"}, allow_synthetic_llm=True)
        check("REST and default MCP abstain locally even with the server opt-in",
              public["error_class"] == "unclassified" and tool_default["error_class"] == "unclassified"
              and classify.call_count == 0)
        check("MCP abstains for free text and an edited synthetic fixture",
              tool_free_text["error_class"] == tool_modified["error_class"] == "unclassified"
              and classify.call_count == 0)
        with patch.dict("os.environ", {"ORCH_ENABLE_SYNTHETIC_LLM": "0"}):
            disabled = srv.normalize_decline(**sample, allow_synthetic_llm=True)
        check("MCP caller opt-in alone abstains", disabled["error_class"] == "unclassified")
        trusted = srv.normalize_decline(**sample, allow_synthetic_llm=True)
        check("exact synthetic input with both opt-ins can reach the mocked model",
              classify.call_count == 1 and classify.call_args.args[2:] == ("1A", None)
              and trusted["source"] == "llm")
        dn._CACHE.clear()

    with open("evals/golden_declines.json") as f:
        golden = json.load(f)
    classes = {normalize(c["psp"], c.get("raw_code"), c.get("raw_message")).error_class
               for c in golden}
    check(f"every offline golden case lands inside the enum ({len(golden)} cases)",
          classes <= set(ERROR_CLASSES))
    check("an unclassified decline yields review when fed into routing",
          ops.route_transaction(250, gateway="checkout",
                                error_history=[{"psp": "psp-d", **tool_free_text}])
          ["next_action"]["kind"] == "review")

    cases = client.get("/api/cases").json()
    expected = ("route", "route", "wait", "change_channel", "review", "stop", "route", "route")
    check("GET /api/cases returns the 8 demo transactions", len(cases) == len(expected))
    cli_output = subprocess.check_output(
        [sys.executable, "cli.py", "--txn-file", "demo_transactions.json"], text=True,
    )
    cli_actions = [line for line in cli_output.splitlines() if line.startswith("NEXT ACTION: ")]
    for i, (item, kind) in enumerate(zip(cases, expected, strict=True)):
        body = {**item["txn"], "cost_bias": item["cost_bias"], "psps_down": item.get("psps_down", [])}
        r = client.post("/api/decide", json=item)
        d = r.json()
        action = d["next_action"]
        explanation = srv.explain_decision(**body)
        first_line = explanation.splitlines()[0]
        check(f"case {i + 1}: nested and flat REST, MCP and actual CLI agree",
              r.status_code == 200 and d == client.post("/api/decide", json=body).json()
              and d == srv.route_transaction(**body) and action["kind"] == kind
              and d["route_psp"] == (action["psp"] if kind in {"route", "retry"} else None)
              and not set(body["psps_down"]).intersection(d["eligible_psps"])
              and d["error_history"] == body.get("error_history", [])
              and cli_actions[i] == first_line and action["reason"] in explanation)
        sim = client.post("/api/simulate", json=item)
        scenarios = sim.json()["psps_down_scenarios"]
        check(f"case {i + 1}: nested and flat REST and MCP simulate with cumulative outages",
              sim.status_code == 200 and sim.json() == client.post("/api/simulate", json=body).json()
              and sim.json() == srv.simulate(**body)
              and len(scenarios) == len(ALL_PSPS) - len(body["psps_down"])
              and all(set(body["psps_down"]) < set(row["psps_down"])
                      and row["route_psp"] not in row["psps_down"] for row in scenarios))

    legacy = {k: v for k, v in cases[6].items() if k != "psps_down"}
    check("REST still accepts the legacy down alias for case 7",
          client.post("/api/decide", json={**legacy, "down": ["psp-b"]}).json()
          == client.post("/api/decide", json=cases[6]).json())
    check("fee comparison reports the two live alternatives with their evidence",
          all((d := client.post("/api/decide", json=item).json())["cost_tradeoff"]["selected"]
              == d["route_psp"] and {"psp-a", "psp-b"} == {
                  d["cost_tradeoff"]["approval_leader"], d["cost_tradeoff"]["fee_alternative"],
              } and "conservative approval" in ops.format_decision(d) for item in cases[:2]))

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

    issuer = {**base, "issuer": "Issuer-03"}
    issuer_decision = client.post("/api/decide", json=issuer).json()
    issuer_cli = subprocess.check_output([
        sys.executable, "cli.py", "--amount", "250", "--bin", "596546",
        "--issuer", "Issuer-03", "--funding", "debit", "--gateway", "checkout",
    ], text=True)
    check("explicit issuer takes precedence consistently in REST, MCP and CLI",
          issuer_decision["segment_inputs"]["issuer"] == "Issuer-03"
          and issuer_decision == srv.route_transaction(**issuer)
          and srv.explain_decision(**issuer) in issuer_cli
          and client.post("/api/simulate", json=issuer).json() == srv.simulate(**issuer)
          and client.post("/api/evidence", json=issuer).json() == srv.segment_evidence(**issuer))
    check("explicit issuer is accepted through MCP tool argument validation",
          json.loads(asyncio.run(srv.mcp.call_tool("route_transaction", issuer))[0].text) == issuer_decision)

    config = ops.Config()
    for invalid in (0, -1, 1.5, "2", True, None):
        body = {**base, "attempt_number": invalid}
        try:
            asyncio.run(srv.mcp.call_tool("route_transaction", body))
        except ToolError as error:
            mcp_rejected = "attempt_number" in str(error)
        else:
            mcp_rejected = False
        cli_rejected = "error" in cli.run(body, 0, [], config.min_support,
                                          config.max_attempts_user_present,
                                          config.max_attempts_off_session)
        check(f"invalid attempt number {invalid!r} fails REST, MCP and CLI",
              mcp_rejected and cli_rejected
              and all(client.post(path, json=body).status_code == 400
                      for path in ("/api/decide", "/api/simulate")))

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

    all_down = {**base, "psps_down": list(ALL_PSPS)}
    terminal = {**all_down, "error_history": [{"psp": "psp-b", "error_class": "fraud_risk"}]}
    for body, kind in ((all_down, "review"), (terminal, "stop")):
        d = client.post("/api/decide", json=body).json()
        whatif = srv.simulate(**body)
        check(f"all unavailable: preserve {kind} in decision, simulation and explanation",
              d == srv.route_transaction(**body) and d["route_psp"] is None
              and d["ranked_psp"] is None and d["next_action"]["kind"] == kind
              and srv.explain_decision(**body).splitlines()[0] == f"NEXT ACTION: {kind.upper()}"
              and not whatif["psps_down_scenarios"]
              and all(row["route_psp"] is row["expected_net"] is None
                      and row["next_action"] == d["next_action"] for row in whatif["cost_bias_sweep"]))
    generic = {**base, "error_history": [{"psp": "psp-b", "error_class": "generic_decline"}]}
    retry = srv.route_transaction(**generic)
    check("immediate failover explains the actual alternative to the provider that declined",
          retry["ranked_psp"] == "psp-b" and retry["route_psp"] != "psp-b"
          and retry["next_action"]["kind"] == "retry"
          and f"NEXT ACTION: RETRY · {retry['route_psp']}" in srv.explain_decision(**generic))
    no_alternative = {**generic, "psps_down": [p for p in ALL_PSPS if p != "psp-b"]}
    check("generic decline with only original PSP left yields review",
          srv.route_transaction(**no_alternative)["next_action"]["kind"] == "review")

    for invalid in (0, -2, "", "NaN", "Infinity"):
        check(f"invalid amount {invalid!r} fails decision and simulation",
              all(client.post(path, json={**base, "amount": invalid}).status_code == 400
                  for path in ("/api/decide", "/api/simulate")))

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
