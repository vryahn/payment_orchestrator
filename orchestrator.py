"""Pure PSP routing + retry decision engine. No I/O side effects at call time;
routing_tables.json / routing_meta.json are loaded once at import with stdlib
`json` only -- no pandas/duckdb/pyarrow -- so this module runs unchanged inside
a serverless function.

    decide(txn: dict, config: Config) -> dict   # the "Decision"

Design thesis: the hot path is deterministic and auditable. There is no LLM
inside decide() and there never will be -- routing money on a sampled token is
not an engineering trade-off anyone wants to defend in a post-mortem. The
language model lives only at the EDGES of this engine:

  IN   decline_normalizer.py maps each PSP's private decline dialect onto the
       error classes this state machine keys on, with a deterministic table,
       an abstention status, and opt-in model use for approved synthetic examples.
  OUT  mcp_server.py lets an agent operate and explain the engine (route,
       simulate, inspect segment evidence) without being able to alter a
       decision.

txn keys: amount (float), bin6 (str, optional), issuer (str, optional),
funding (str, optional), gateway (str: checkout/recurring/pos),
error_history (list[{psp, error_class}], optional), attempt_number (int, default 1).

Channels:
  checkout   user-present, card-not-present
  recurring  merchant-initiated, off-session, scheduled (no user to prompt)
  pos        card-present terminal
"""
import json
import os
from dataclasses import dataclass, field

_DIR = os.path.dirname(os.path.abspath(__file__))
TABLES_PATH = os.path.join(_DIR, "routing_tables.json")
META_PATH = os.path.join(_DIR, "routing_meta.json")

with open(META_PATH) as f:
    _meta = json.load(f)
with open(TABLES_PATH) as f:
    _tables = json.load(f)

PSP_FEES = _meta["psp_fees"]
AMOUNT_EDGES = _meta["amount_band_edges"]
TOP_ISSUERS = set(_meta["top_issuers"])
BIN6_TO_ISSUER = _meta["bin6_to_issuer"]
MIN_SUPPORT_DEFAULT = _meta["min_support_default"]
KNOWN_GATEWAY_GROUPS = set(_meta["gateway_groups"])
KNOWN_FUNDING_VALUES = set(_meta["funding_values"])
CLASSIFIED_ERROR_CLASSES = tuple(_meta["error_classes"])
UNCLASSIFIED = "unclassified"
ERROR_CLASSES = [*CLASSIFIED_ERROR_CLASSES, UNCLASSIFIED]

# The PSP roster comes from the data, not from the engine: no PSP name is
# hardcoded in any routing decision.
ALL_PSPS = sorted(PSP_FEES)
VOLUME_ORDER = _meta["psp_volume_order"]  # tiebreak for the static-default path

# Channels with no user in the loop: retries are scheduled, not immediate, and
# a step-up authentication cannot be satisfied in-flight.
OFF_SESSION_CHANNELS = frozenset({"recurring"})

_FEE_MIN, _FEE_MAX = min(PSP_FEES.values()), max(PSP_FEES.values())
_FEE_SPREAD_PP = (_FEE_MAX - _FEE_MIN) * 100

# lookup: (level, gateway_group, funding, issuer_bucket, amount_band, psp) -> row dict
_LOOKUP = {
    (r["level"], r["gateway_group"], r["funding"], r["issuer_bucket"], r["amount_band"], r["psp"]): r
    for r in _tables
}

# which real dims are "live" (non-'ALL') at each level, finest to coarsest
_HIERARCHY = {0: "gateway_group/funding/issuer_bucket/amount_band",
              1: "gateway_group/funding/issuer_bucket",
              2: "gateway_group/funding",
              3: "gateway_group"}


def amount_band(a: float) -> str:
    e = AMOUNT_EDGES
    if a <= e[0]:
        return "Q1_low"
    if a <= e[1]:
        return "Q2_mid_low"
    if a <= e[2]:
        return "Q3_mid_high"
    return "Q4_high"


def issuer_bucket(issuer):
    if not issuer:
        return "OTHER"
    return issuer if issuer in TOP_ISSUERS else "OTHER"


def resolve_issuer(txn: dict):
    if txn.get("issuer"):
        return txn["issuer"]
    bin6 = txn.get("bin6")
    if bin6 and bin6 in BIN6_TO_ISSUER:
        return BIN6_TO_ISSUER[bin6]
    return None


@dataclass
class Config:
    # cost_bias in [0,1]: 0 = pure expected-net routing (DEFAULT, == max approval
    # since tolerance is 0); 1 = minimize fee among PSPs within 10pp of the best
    # approval. The knob is expressed in percentage points of approval you are
    # willing to trade for a cheaper PSP, not in an abstract normalized score.
    cost_bias: float = 0.0
    psps_down: frozenset = field(default_factory=frozenset)
    min_support: int = MIN_SUPPORT_DEFAULT
    max_attempts_user_present: int = 8
    max_attempts_off_session: int = 20
    # channel -> PSPs to keep out of that channel's candidate pool. Use when a
    # PSP's data for a channel is known to be unrepresentative (an
    # instrumentation gap, a partial rollout, a contractual restriction).
    excluded_psps_by_channel: dict = field(default_factory=dict)

    def __post_init__(self):
        self.cost_bias = max(0.0, min(1.0, self.cost_bias))
        self.psps_down = frozenset(self.psps_down)


def _resolve_segment(gateway_group, funding, issuer_bkt, amt_band, psp, min_support):
    """Walk L0 -> L3 for this psp, return first cell meeting min_support.
    If none meet it, fall back to L3 anyway (flagged insufficient=True).
    Returns None only if the psp has zero data at every level (unseen gateway_group)."""
    for level in range(4):
        key = (
            level,
            gateway_group,
            funding if level <= 2 else "ALL",
            issuer_bkt if level <= 1 else "ALL",
            amt_band if level == 0 else "ALL",
            psp,
        )
        row = _LOOKUP.get(key)
        if row and row["n"] >= min_support:
            return {
                "level": level,
                "n": int(row["n"]),
                "p_hat": float(row["p_hat"]),
                "p_wilson": float(row["wilson_lb"]),
                "segment_desc": f"L{level} ({_HIERARCHY[level]})",
                "insufficient": False,
            }
    # nothing met threshold: fall back to coarsest (L3) data if it exists at all
    row = _LOOKUP.get((3, gateway_group, "ALL", "ALL", "ALL", psp))
    if row is None:
        return None
    return {
        "level": 3,
        "n": int(row["n"]),
        "p_hat": float(row["p_hat"]),
        "p_wilson": float(row["wilson_lb"]),
        "segment_desc": f"L3 ({_HIERARCHY[3]})",
        "insufficient": True,
    }


def _build_pool(gateway_group, config, reasoning):
    pool = list(ALL_PSPS)
    if config.psps_down:
        pool = [p for p in pool if p not in config.psps_down]
        reasoning.append(f"PSPs marked DOWN by the operator: {sorted(config.psps_down)}")

    excluded = set(config.excluded_psps_by_channel.get(gateway_group, ()))
    hit = sorted(p for p in pool if p in excluded)
    if hit:
        pool = [p for p in pool if p not in excluded]
        reasoning.append(
            f"excluded_psps_by_channel: {hit} not eligible on channel '{gateway_group}' "
            "(configured because that PSP's data for this channel is not trustworthy "
            "enough to route on -- other channels are unaffected)"
        )

    reasoning.append(f"eligible pool for '{gateway_group}': {pool}")
    return pool


def _next_action(txn, config, scored, ranked_psp, is_off_session):
    history = txn.get("error_history") or []
    attempt = max(txn.get("attempt_number", 1), len(history) + 1)
    max_attempts = config.max_attempts_off_session if is_off_session else config.max_attempts_user_present
    errors = [e.get("error_class") for e in history]
    failover_classes = ("generic_decline", "other")

    def action(kind, reason, psp=None):
        return {"kind": kind, "psp": psp, "reason": reason}

    if "fraud_risk" in errors:
        return action("stop", "Fraud risk was reported in this transaction's history.")
    if "invalid_card_info" in errors:
        return action("stop", "Card details are invalid. Ask for a different card.")

    if txn.get("attempt_number", 1) > len(history) + 1:
        return action("review", "Prior attempt history is incomplete.")
    if any(e.get("source") == "fallback" or e.get("error_class") not in CLASSIFIED_ERROR_CLASSES
           for e in history):
        return action("review", "A prior attempt has an unconfirmed outcome or decline reason.")

    if attempt >= max_attempts:
        return action("stop", f"The attempt limit ({max_attempts}) has been reached.")

    if not history:
        if ranked_psp is None:
            return action("review", "No eligible PSP with routing data is available.")
        if all(e["insufficient_data"] for e in scored.values()):
            return action("route", "Use the volume leader because segment support is insufficient.", ranked_psp)
        return action("route", "Select the cheapest PSP within the approval tolerance.", ranked_psp)

    last_psp, last_err = history[-1].get("psp"), errors[-1]
    if last_psp not in ALL_PSPS:
        return action("review", "The PSP for the last attempt is unknown.")

    eligible_last = last_psp if last_psp in scored else None
    alternative = max((p for p in scored if p != last_psp),
                      key=lambda p: scored[p]["expected_net"], default=None)

    if last_err == "bank_auth_required":
        if is_off_session:
            return action("change_channel", "Ask the customer to authenticate in a user-present channel.")
        if errors.count(last_err) > 1:
            return action("stop", "The authentication step has already been requested for this transaction.")
        if eligible_last is None:
            return action("review", "The original PSP is unavailable for authentication.")
        return action("authenticate", "Complete the authentication step on the original PSP.", eligible_last)

    if last_err == "insufficient_funds":
        if not is_off_session and errors.count(last_err) == 1 and alternative is not None:
            return action("retry", "Make one immediate failover after insufficient funds.", alternative)
        if eligible_last is None:
            return action("review", "The original PSP is unavailable for a later insufficient-funds retry.")
        return action("wait", "Wait for the next billing window before retrying on the same PSP.", eligible_last)

    if sum(error in failover_classes for error in errors) > 1:
        return action("stop", "The single failover for a generic decline or processing failure is exhausted.")
    if alternative is None:
        return action("review", "No eligible alternative PSP is available for failover.")
    if is_off_session:
        return action("wait", "Wait for the next billing window before the single failover.", alternative)
    return action("retry", "Make one failover after a generic decline or processing failure.", alternative)


def _retry_policy(action):
    kind = action["kind"]
    when = {
        "retry": "immediate",
        "wait": "next-billing-window",
        "authenticate": "after-authentication",
        "change_channel": "reschedule-to-user-present",
    }.get(kind)
    retry = kind in {"retry", "wait"} and action["psp"] is not None
    note = action["reason"]
    if kind == "route":
        note = "If this authorization fails, classify its outcome before choosing the next action."
    return {
        "should_retry_on_fail": retry,
        "next_psp_candidates": [action["psp"]] if retry else [],
        "when": when,
        "stop_reason": action["reason"] if kind in {"stop", "review"} else None,
        "note": note,
    }


def decide(txn: dict, config: Config) -> dict:
    reasoning = []
    attempt = txn.get("attempt_number", 1)
    if type(attempt) is not int or attempt < 1:
        raise ValueError("attempt_number must be a positive integer")
    amount = txn["amount"]
    if amount is None or amount <= 0:
        raise ValueError(f"amount must be positive, got {amount}")
    gateway_group = txn.get("gateway") or txn.get("gateway_group")
    is_off_session = gateway_group in OFF_SESSION_CHANNELS
    funding = txn.get("funding") or "unknown"

    if gateway_group not in KNOWN_GATEWAY_GROUPS:
        reasoning.append(f"WARNING: gateway_group '{gateway_group}' not seen in training data ({sorted(KNOWN_GATEWAY_GROUPS)})")
    if funding not in KNOWN_FUNDING_VALUES:
        reasoning.append(f"unknown/unseen funding value '{funding}' -> treated as 'unknown' bucket")
        funding = "unknown"

    issuer = resolve_issuer(txn)
    issuer_bkt = issuer_bucket(issuer)
    if issuer is None:
        reasoning.append("no issuer resolvable from bin6/issuer input -> issuer_bucket='OTHER' (hierarchy falls back past the issuer dimension if OTHER is thin)")
    else:
        reasoning.append(f"issuer resolved to '{issuer}' -> issuer_bucket='{issuer_bkt}'" + ("" if issuer_bkt != "OTHER" else " (outside the top-volume issuer whitelist)"))

    amt_band = amount_band(amount)
    reasoning.append(f"amount={amount} -> amount_band='{amt_band}' (edges={AMOUNT_EDGES})")
    reasoning.append(f"channel: gateway_group='{gateway_group}', is_off_session={is_off_session}")

    pool = _build_pool(gateway_group, config, reasoning)
    evals = {}
    for psp in pool:
        seg = _resolve_segment(gateway_group, funding, issuer_bkt, amt_band, psp, config.min_support)
        if seg is None:
            reasoning.append(f"{psp}: no data at any hierarchy level for gateway_group='{gateway_group}' -> excluded")
            continue
        evals[psp] = seg
        flag = " [THIN: below min_support even at coarsest level]" if seg["insufficient"] else ""
        reasoning.append(f"{psp}: segment={seg['segment_desc']}, n={seg['n']}, p_wilson={seg['p_wilson']:.3f}{flag}")

    scored = {}
    for psp, seg in evals.items():
        scored[psp] = {
            "p_wilson": round(seg["p_wilson"], 4),
            "p_hat": round(seg["p_hat"], 4),
            "fee_pct": PSP_FEES[psp],
            # expected net collected, currency-agnostic
            "expected_net": round(seg["p_wilson"] * amount * (1 - PSP_FEES[psp]), 2),
            "segment_used": seg["segment_desc"],
            "hierarchy_level": seg["level"],
            "n_support": seg["n"],
            "insufficient_data": seg["insufficient"],
        }

    reasoning.append(
        f"fee spread across PSPs is {_FEE_SPREAD_PP:.2f}pp of amount; approval gaps are typically "
        f"larger, so approval dominates routing economics and the real cost lever is retry burn"
    )

    ranked_psp = None
    static_default = False
    if scored:
        # cost_bias=0: best approval. cost_bias=1: cheapest within 10pp.
        best_psp = max(scored, key=lambda p: scored[p]["p_wilson"])
        best_p = scored[best_psp]["p_wilson"]
        tolerance = config.cost_bias * 0.10
        survivors = [p for p in scored if scored[p]["p_wilson"] >= best_p - tolerance]
        ranked_psp = min(survivors, key=lambda p: scored[p]["fee_pct"])
        reasoning.append(
            f"cost_bias={config.cost_bias}: tolerance={tolerance*100:.1f}pp of best approval "
            f"({best_psp} p_wilson={best_p:.3f}); survivors within tolerance: {survivors}"
        )
        if all(v["insufficient_data"] for v in scored.values()):
            ranked_psp = next((p for p in VOLUME_ORDER if p in scored), ranked_psp)
            static_default = True
            reasoning.append(
                f"ranked PSP: {ranked_psp} (static volume default because of insufficient data)"
            )
        else:
            reasoning.append(
                f"ranked PSP: {ranked_psp} (cheapest among survivors, "
                f"fee={scored[ranked_psp]['fee_pct']*100:.2f}%, "
                f"expected_net={scored[ranked_psp]['expected_net']:.2f})"
            )

    action = _next_action(txn, config, scored, ranked_psp, is_off_session)
    destination = action["psp"]
    reasoning.append(f"next action: {action['kind']}" + (f" {destination}" if destination else "")
                     + f" — {action['reason']}")

    return {
        "next_action": action,
        "ranked_psp": ranked_psp,
        "route_psp": destination if action["kind"] in {"route", "retry"} else None,
        "eligible_psps": scored,
        "retry_policy": _retry_policy(action),
        "reasoning": reasoning,
        "static_default": static_default,
        "segment_inputs": {
            "gateway_group": gateway_group,
            "funding": funding,
            "issuer": issuer,
            "issuer_bucket": issuer_bkt,
            "amount_band": amt_band,
        },
    }
