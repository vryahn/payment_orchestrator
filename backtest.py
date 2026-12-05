"""Replay TEST first attempts through the demo's TRAIN artifacts and engine.

Run with --json for the versioned summary or ops.run_backtest().
"""
import json
import sys
from collections import Counter, defaultdict

import duckdb

import orchestrator
from build_routing_tables import ARTIFACT_VERSION, PARQUET, TEST_DAYS, TRAIN_DAYS, attempts_data_sha256, sha256_file
from synth_attempts import PSPS, PSP_ROUTING_MIX

COST_BIASES = (0.0, 0.5, 1.0)
ASSIGNMENT = {
    "method": "Random first-attempt PSP assignment with fixed probabilities in the synthetic generator.",
    "first_attempt_psp_probabilities": dict(zip(PSPS, PSP_ROUTING_MIX)),
}
CAVEATS = [
    "The observed comparison is the synthetic generator's assigned PSP outcome. Only that PSP's "
    "outcome is observed for each TEST transaction.",
    "Modeled approval is the selected PSP's TRAIN Wilson lower bound from decide(), averaged "
    "over all TEST first attempts. Unrouted attempts contribute zero; the routed-only rate is conditional.",
    "Wilson lower bounds are conservative scores. The modeled difference is directional and "
    "does not measure live lift or an observed counterfactual.",
    "The replay assumes PSP capacity without modeling limits, and covers first attempts only. "
    "Commissions are charged on approved amounts; retry costs and recovery are outside this replay.",
    "Calibration compares TRAIN segment p_hat with observed TEST outcomes on assigned PSPs "
    "that can be scored. This is a synthetic diagnostic.",
]


def load_test_attempts():
    with duckdb.connect() as con:
        return con.execute(
            f"""
            SELECT gateway_group, funding, bin6, amount, psp, approved
            FROM read_parquet('{PARQUET}', file_row_number=true)
            WHERE retry_index = 1 AND day BETWEEN {TEST_DAYS[0]} AND {TEST_DAYS[1]}
            ORDER BY file_row_number
            """
        ).fetchall()


def artifact_provenance():
    with open(orchestrator.META_PATH) as f:
        fitted = json.load(f).get("provenance", {})
    if fitted.get("artifact_version") != ARTIFACT_VERSION:
        raise ValueError("Unsupported routing artifact version. Run python build_routing_tables.py.")
    if sha256_file(orchestrator.TABLES_PATH) != fitted["routing_tables_sha256"]:
        raise ValueError("Routing tables do not match routing_meta.json. Run python build_routing_tables.py.")
    if attempts_data_sha256() != fitted["attempts_data_sha256"]:
        raise ValueError("attempts.parquet does not match the fitted artifacts. Run python synth_attempts.py.")
    return {
        **fitted,
        "routing_meta_sha256": sha256_file(orchestrator.META_PATH),
        "engine_sha256": sha256_file(orchestrator.__file__),
        "replay_sha256": sha256_file(__file__),
    }


def replay(test_attempts, configs):
    if not test_attempts:
        raise ValueError("No first attempts in the TEST window.")
    recorded_approved = 0
    recorded_fee = 0.0
    calibration = defaultdict(Counter)
    outcomes = [{"psps": Counter(), "levels": Counter(), "sum_wilson": 0.0, "fee": 0.0} for _ in configs]

    for gateway, funding, bin6, amount, observed_psp, approved in test_attempts:
        recorded_approved += approved
        recorded_fee += approved * amount * orchestrator.PSP_FEES[observed_psp]
        txn = {
            "gateway": gateway, "funding": funding, "bin6": bin6,
            "amount": amount, "attempt_number": 1,
        }
        for index, (config, outcome) in enumerate(zip(configs, outcomes)):
            decision = orchestrator.decide(txn, config)
            candidates = decision["eligible_psps"]
            if index == 0:
                group = calibration[(gateway, observed_psp)]
                group["n_observed"] += 1
                group["approved_observed"] += approved
                if observed_psp in candidates:
                    group["n_scored"] += 1
                    group["approved_scored"] += approved
                    group["sum_p_hat"] += candidates[observed_psp]["p_hat"]

            selected = decision["route_psp"]
            if selected is None:
                continue
            evidence = candidates[selected]
            p_wilson = evidence["p_wilson"]
            outcome["psps"][selected] += 1
            outcome["levels"][evidence["hierarchy_level"]] += 1
            outcome["sum_wilson"] += p_wilson
            outcome["fee"] += p_wilson * evidence["fee_pct"] * amount

    n = len(test_attempts)
    actual_rate = recorded_approved / n
    by_cost_bias = []
    for config, outcome in zip(configs, outcomes):
        routed = sum(outcome["psps"].values())
        unrouted = n - routed
        expected_all = outcome["sum_wilson"] / n
        by_cost_bias.append({
            "cost_bias": config.cost_bias,
            "n_total": n,
            "n_routed": routed,
            "n_unrouted": unrouted,
            "unrouted": unrouted,
            "expected_approval": round(expected_all, 4),
            "expected_approval_all": round(expected_all, 4),
            "expected_approval_routed": round(outcome["sum_wilson"] / routed, 4) if routed else None,
            "lift_pp": round((expected_all - actual_rate) * 100, 2),
            "expected_fee": round(outcome["fee"], 0),
            "fee_delta": round(outcome["fee"] - recorded_fee, 0),
            "psp_counts": dict(sorted(outcome["psps"].items())),
            "selected_hierarchy_levels": {str(level): outcome["levels"][level] for level in range(4)},
            "fallback_rate_routed": round(1 - outcome["levels"][0] / routed, 4) if routed else None,
        })

    by_psp_channel = []
    for (gateway, psp), group in sorted(calibration.items()):
        scored = group["n_scored"]
        by_psp_channel.append({
            "gateway_group": gateway,
            "psp": psp,
            "n_observed": group["n_observed"],
            "approved_observed": group["approved_observed"],
            "n_scored": scored,
            "approved_scored": group["approved_scored"],
            "observed_approval_rate": round(group["approved_scored"] / scored, 4) if scored else None,
            "mean_train_p_hat": round(group["sum_p_hat"] / scored, 4) if scored else None,
        })

    return {
        "n_test_txns": n,
        "actual_approved": recorded_approved,
        "actual_approval_rate": round(actual_rate, 4),
        "actual_fee_paid": round(recorded_fee, 0),
        "headline_lift_pp": by_cost_bias[0]["lift_pp"],
        "by_cost_bias": by_cost_bias,
        "calibration_by_observed_psp_channel": by_psp_channel,
    }


def main(as_json=False):
    provenance = artifact_provenance()
    configs = [orchestrator.Config(cost_bias=bias) for bias in COST_BIASES]
    config = configs[0]
    summary = {
        "train_days": f"{TRAIN_DAYS[0]}-{TRAIN_DAYS[1]}",
        "test_days": f"{TEST_DAYS[0]}-{TEST_DAYS[1]}",
        "n_train_txns": provenance["n_train_txns"],
        **replay(load_test_attempts(), configs),
        "eligibility": {
            "min_support": config.min_support,
            "psps_down": sorted(config.psps_down),
            "excluded_psps_by_channel": {c: sorted(p) for c, p in config.excluded_psps_by_channel.items()},
        },
        "assignment": ASSIGNMENT,
        "provenance": provenance,
        "caveats": CAVEATS,
    }
    if as_json:
        print(json.dumps(summary, indent=2, allow_nan=False))
    else:
        print(f"Synthetic first attempts | TRAIN days {summary['train_days']}: {summary['n_train_txns']:,}")
        print(f"TEST days {summary['test_days']}: {summary['n_test_txns']:,}")
        print(f"Observed approval: {summary['actual_approval_rate']:.2%} ({summary['actual_approved']:,} approved)")
        for row in summary["by_cost_bias"]:
            print(f"Bias {row['cost_bias']:.1f}: {row['expected_approval_all']:.2%} modeled approval "
                  f"over all TEST attempts ({row['lift_pp']:+.2f} pp); "
                  f"{row['n_routed']:,} routed, {row['n_unrouted']:,} unrouted; "
                  f"{row['expected_fee']:,.0f} expected fee units")
        for caveat in CAVEATS:
            print(f"- {caveat}")
    return summary


if __name__ == "__main__":
    main(as_json="--json" in sys.argv)
