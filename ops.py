"""Operator-facing functions over the engine. Shared by the web API, MCP and CLI.

Stdlib only, on purpose: everything here runs inside the serverless function.
The one exception, run_backtest(), shells out to the offline pipeline and says
so clearly when the offline deps are missing.
"""
import json
import logging
import math
import os
import subprocess
import sys
import time

import orchestrator as orch
from decline_normalizer import NORMALIZE_SAMPLES, normalize
from orchestrator import ALL_PSPS, ERROR_CLASSES, PSP_FEES, Config, decide

_DIR = os.path.dirname(os.path.abspath(__file__))
CASES_PATH = os.path.join(_DIR, "demo_transactions.json")
BACKTEST_PATH = os.path.join(_DIR, "backtest_summary.json")
ATTEMPTS_PATH = os.path.join(_DIR, "attempts.parquet")

_LOG = logging.getLogger(__name__)

COST_BIAS_SWEEP = [0.0, 0.25, 0.5, 0.75, 1.0]


def cases() -> list:
    with open(CASES_PATH) as f:
        return json.load(f)


def transaction_payload(body: dict) -> dict:
    """Flatten a fixture or flat request. Top-level fields win."""
    nested = body.get("txn")
    nested = nested if isinstance(nested, dict) else {}
    top = {k: v for k, v in body.items() if k != "txn"}
    if "down" in nested and "psps_down" not in nested:
        nested = {**nested, "psps_down": nested["down"]}
    if "down" in top and "psps_down" not in top:
        top["psps_down"] = top["down"]
    return {**nested, **top}


def meta() -> dict:
    bins = [{"bin6": b, "issuer": i} for b, i in sorted(orch.BIN6_TO_ISSUER.items())[:15]]
    return {
        "psps": list(ALL_PSPS),
        "fees_pct": dict(PSP_FEES),
        "funding": sorted(orch.KNOWN_FUNDING_VALUES),
        "gateways": sorted(orch.KNOWN_GATEWAY_GROUPS),
        "error_classes": list(ERROR_CLASSES),
        "sample_bins": bins,
        "amount_bands": ["Q1_low", "Q2_mid_low", "Q3_mid_high", "Q4_high"],
        "amount_band_edges": list(orch.AMOUNT_EDGES),
    }


def _txn(amount, bin6=None, funding=None, gateway=None, attempt_number=1, error_history=None, issuer=None):
    if amount is None:
        raise ValueError("amount is required")
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        raise ValueError(f"amount must be a number, got {amount!r}")
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("amount must be positive and finite")
    if not gateway:
        raise ValueError(f"gateway is required, one of {sorted(orch.KNOWN_GATEWAY_GROUPS)}")
    if type(attempt_number) is not int or attempt_number < 1:
        raise ValueError("attempt_number must be a positive integer")
    for e in error_history or []:
        if not isinstance(e, dict) or "error_class" not in e:
            raise ValueError("error_history entries must look like {psp, error_class}")
    return {
        "amount": amount,
        "bin6": bin6,
        "issuer": issuer,
        "funding": funding,
        "gateway": gateway,
        "attempt_number": attempt_number,
        "error_history": error_history or [],
    }


def _config(cost_bias=0.0, psps_down=None, **options):
    unknown = sorted(set(psps_down or ()) - set(ALL_PSPS))
    if unknown:
        raise ValueError(f"unknown PSPs in psps_down: {unknown} (known: {list(ALL_PSPS)})")
    bias = float(cost_bias or 0.0)
    if not math.isfinite(bias):
        raise ValueError("cost_bias must be finite")
    return Config(cost_bias=bias, psps_down=frozenset(psps_down or ()), **options)


def route_transaction(amount, bin6=None, funding=None, gateway=None, attempt_number=1,
                      cost_bias=0.0, psps_down=None, error_history=None, *,
                      issuer=None, config_options=None) -> dict:
    txn = _txn(amount, bin6, funding, gateway, attempt_number, error_history, issuer)
    config = _config(cost_bias, psps_down, **(config_options or {}))
    d = decide(txn, config)
    d["error_history"] = txn["error_history"]
    if d["next_action"]["kind"] == "route" and not d["static_default"]:
        eligible = d["eligible_psps"]
        leader = min(eligible, key=lambda p: (-eligible[p]["p_wilson"], eligible[p]["fee_pct"]))
        floor = eligible[leader]["p_wilson"] - 0.10
        cheaper = min((p for p in eligible if eligible[p]["p_wilson"] >= floor),
                      key=lambda p: (eligible[p]["fee_pct"], -eligible[p]["p_wilson"]))
        compare = d["route_psp"] if d["route_psp"] != leader else cheaper
        if compare != leader:
            d["cost_tradeoff"] = {
                "approval_leader": leader, "fee_alternative": compare,
                "selected": d["route_psp"], "tolerance_pp": config.cost_bias * 10,
            }
    return d


def explain_decision(**kw) -> str:
    return format_decision(route_transaction(**kw))


def format_decision(d: dict) -> str:
    action = d["next_action"]
    psp = f" · {action['psp']}" if action["psp"] else ""
    lines = [f"NEXT ACTION: {action['kind'].upper()}{psp}", action["reason"]]
    history = d.get("error_history", [])
    if history:
        lines += ["", "prior declines:"] + [
            f"  {e.get('psp') or 'unknown provider'}: {e['error_class']}" for e in history
        ]

    tradeoff = d.get("cost_tradeoff")
    if tradeoff:
        lines += ["", f"fee tradeoff (tolerance {tradeoff['tolerance_pp']:.1f} pp, "
                     f"selected {tradeoff['selected']}):"]
        for provider in (tradeoff["approval_leader"], tradeoff["fee_alternative"]):
            e = d["eligible_psps"][provider]
            lines.append(f"  {provider}: conservative approval {e['p_wilson']:.2%}, "
                         f"fee {e['fee_pct']:.2%}, expected net {e['expected_net']:.2f}")

    if d["ranked_psp"]:
        lines += ["", f"evidence candidate: {d['ranked_psp']}"]
    lines += ["", "segment evidence per PSP:"]
    for provider, e in sorted(d["eligible_psps"].items(), key=lambda kv: -kv[1]["expected_net"]):
        thin = "  [THIN]" if e["insufficient_data"] else ""
        lines.append(f"  {provider}: {e['segment_used']}, n={e['n_support']}, "
                     f"p_wilson={e['p_wilson']:.4f}, p_hat={e['p_hat']:.4f}, "
                     f"fee={e['fee_pct']:.2%}, expected_net={e['expected_net']:.2f}{thin}")
    lines += ["", "reasoning trail:"] + [f"  - {r}" for r in d["reasoning"]]
    return "\n".join(lines)


def simulate(amount, bin6=None, funding=None, gateway=None, attempt_number=1,
             cost_bias=0.0, psps_down=None, error_history=None, *, issuer=None) -> dict:
    """Sweep the cost knob and add one outage at a time to the active outages."""
    txn = _txn(amount, bin6, funding, gateway, attempt_number, error_history, issuer)
    config = _config(cost_bias, psps_down)

    def outcome(bias, down):
        d = decide(txn, _config(bias, down))
        return {"next_action": d["next_action"], "route_psp": d["route_psp"],
                "expected_net": d["eligible_psps"].get(d["route_psp"], {}).get("expected_net")}

    sweep = [{"cost_bias": bias, **outcome(bias, config.psps_down)} for bias in COST_BIAS_SWEEP]
    scenarios = []
    for psp in ALL_PSPS:
        if psp not in config.psps_down:
            down = sorted(config.psps_down | {psp})
            scenarios.append({"psps_down": down, **outcome(config.cost_bias, down)})
    return {"cost_bias_sweep": sweep, "psps_down_scenarios": scenarios}


def segment_evidence(amount, bin6=None, funding=None, gateway=None, *, issuer=None) -> dict:
    """Raw counts behind every PSP's score: which segment was used and why."""
    txn = _txn(amount, bin6, funding, gateway, issuer=issuer)
    gw = txn["gateway"]
    if gw not in orch.KNOWN_GATEWAY_GROUPS:
        raise ValueError(f"unknown gateway '{gw}', expected one of {sorted(orch.KNOWN_GATEWAY_GROUPS)}")
    fund = txn["funding"] or "unknown"
    if fund not in orch.KNOWN_FUNDING_VALUES:
        fund = "unknown"
    ib = orch.issuer_bucket(orch.resolve_issuer(txn))
    ab = orch.amount_band(txn["amount"])

    out = {}
    for psp in ALL_PSPS:
        seg = orch._resolve_segment(gw, fund, ib, ab, psp, orch.MIN_SUPPORT_DEFAULT)
        if seg is None:
            out[psp] = {"level": None, "segment_used": None, "n": 0, "approvals": 0,
                        "p_hat": None, "wilson_lb": None}
            continue
        lvl = seg["level"]
        row = orch._LOOKUP[(lvl, gw,
                            fund if lvl <= 2 else "ALL",
                            ib if lvl <= 1 else "ALL",
                            ab if lvl == 0 else "ALL", psp)]
        out[psp] = {
            "level": lvl,
            "segment_used": seg["segment_desc"],
            "n": int(row["n"]),
            "approvals": int(row["approvals"]),
            "p_hat": round(float(row["p_hat"]), 4),
            "wilson_lb": round(float(row["wilson_lb"]), 4),
        }
    return out


def normalize_decline(psp: str, raw_code: str = None, raw_message: str = None,
                      allow_synthetic_llm: bool = False) -> dict:
    if not isinstance(psp, str) or not psp:
        raise ValueError("psp is required")
    if any(v is not None and not isinstance(v, str) for v in (raw_code, raw_message)):
        raise ValueError("raw_code and raw_message must be strings")
    started = time.monotonic()
    result = normalize(psp, raw_code, raw_message,
                       allow_synthetic_llm=(allow_synthetic_llm is True
                                            and os.environ.get("ORCH_ENABLE_SYNTHETIC_LLM") == "1"))
    _LOG.info("normalize_decline source=%s latency_ms=%.2f",
              result.source, (time.monotonic() - started) * 1000)
    return result.to_dict()


def cached_backtest() -> dict:
    """The committed headline. The API serves this; it never replays at request time."""
    with open(BACKTEST_PATH) as f:
        return json.load(f)


def run_backtest() -> dict:
    """Replay the backtest live. Needs attempts.parquet + the offline deps.

    Runs in a subprocess so its pandas/duckdb output can never land on an MCP
    server's stdout, where it would corrupt the protocol stream.
    """
    if not os.path.exists(ATTEMPTS_PATH):
        raise RuntimeError(
            "attempts.parquet is missing (it is gitignored -- regenerate it with "
            "`python synth_attempts.py`). Use the cached summary in backtest_summary.json "
            "if the offline pipeline is not available here."
        )
    p = subprocess.run([sys.executable, "backtest.py", "--json"], cwd=_DIR,
                       capture_output=True, text=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError(
            "backtest failed -- it needs the offline dependencies "
            f"(pip install -r requirements-dev.txt). stderr tail: {p.stderr[-400:]}"
        )
    return json.loads(p.stdout)
