"""Offline checks against regenerated attempts.parquet. Run python tests_backtest.py."""
import json
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import backtest
import orchestrator


def verify_parity(attempts, configs):
    direct_decide = orchestrator.decide
    expected_calls = iter((attempt, cfg) for attempt in attempts for cfg in configs)
    counts = Counter()

    def compare_with_direct_call(txn, config):
        (gateway, funding, bin6, amount, _, _), expected_config = next(expected_calls)
        assert config == expected_config
        direct_input = {
            "gateway_group": gateway, "funding": funding, "bin6": bin6,
            "amount": amount, "attempt_number": 1, "error_history": [],
        }
        direct = direct_decide(direct_input, expected_config)
        replayed = direct_decide(txn, config)
        assert replayed == direct, (direct_input, config)
        assert replayed["next_action"]["psp"] == replayed["route_psp"]
        counts[(config.cost_bias, config.psps_down)] += 1
        return replayed

    with patch.object(orchestrator, "decide", compare_with_direct_call):
        report = backtest.replay(attempts, configs)
    assert next(expected_calls, None) is None
    for cfg in configs:
        n = counts[(cfg.cost_bias, cfg.psps_down)]
        assert n == len(attempts)
        print(f"{n:,} decisions matched at bias={cfg.cost_bias}, down={sorted(cfg.psps_down)}")
    return report


def main():
    attempts = backtest.load_test_attempts()
    assert len(attempts) == 84_011
    default_configs = [orchestrator.Config(cost_bias=bias) for bias in backtest.COST_BIASES]
    outage_configs = [orchestrator.Config(cost_bias=bias, psps_down={"psp-b"}) for bias in backtest.COST_BIASES]
    report = verify_parity(attempts, default_configs + outage_configs)

    cached = json.loads(Path("backtest_summary.json").read_text())
    assert backtest.artifact_provenance() == cached["provenance"]
    assert report["by_cost_bias"][:len(default_configs)] == cached["by_cost_bias"]
    assert report["calibration_by_observed_psp_channel"] == cached["calibration_by_observed_psp_channel"]
    assert report["actual_approved"] == cached["actual_approved"] == 55_557
    assert all(row["n_total"] == row["n_routed"] == len(attempts) and row["n_unrouted"] == 0
               for row in report["by_cost_bias"])
    assert all("psp-b" not in row["psp_counts"] for row in report["by_cost_bias"][len(default_configs):])

    down = orchestrator.Config(psps_down=orchestrator.ALL_PSPS)
    no_route = verify_parity(attempts[:1], [down])["by_cost_bias"][0]
    assert no_route["n_unrouted"] == no_route["n_total"] == 1
    assert no_route["n_routed"] == no_route["expected_approval_all"] == 0
    assert no_route["expected_approval_routed"] is None

    gateway = attempts[0][0]
    other_channel = next(row for row in attempts if row[0] != gateway)
    channel_down = orchestrator.Config(excluded_psps_by_channel={gateway: orchestrator.ALL_PSPS})
    mixed = verify_parity([attempts[0], other_channel], [channel_down])["by_cost_bias"][0]
    assert mixed["n_total"] == 2 and mixed["n_routed"] == mixed["n_unrouted"] == 1
    assert abs(mixed["expected_approval_all"] - mixed["expected_approval_routed"] / 2) < 0.0001


if __name__ == "__main__":
    main()
