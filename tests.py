"""Assert-based fast checks for orchestrator.py. No framework -- run directly:
    .venv/bin/python tests.py
"""
import json
import sys

from orchestrator import ALL_PSPS, Config, decide

FAILS = []
RUN = []

BASE = {"amount": 250, "bin6": "596546", "funding": "debit", "gateway": "checkout", "attempt_number": 1}


def check(name, cond):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}")
    RUN.append(name)
    if not cond:
        FAILS.append(name)


def raises(exc, fn):
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


def main():
    with open("demo_transactions.json") as f:
        demos = json.load(f)

    # 1. every demo transaction yields a well-formed decision
    expected_actions = ["route", "route", "wait", "change_channel", "review", "stop", "route", "route"]
    for item, expected_kind in zip(demos, expected_actions):
        down = item.get("psps_down", item.get("down", []))
        cfg = Config(cost_bias=item.get("cost_bias", 0.0), psps_down=down)
        d = decide(item["txn"], cfg)
        action = d["next_action"]
        immediate = expected_kind in {"route", "retry"}
        ok = (
            set(action) == {"kind", "psp", "reason"}
            and action["kind"] == expected_kind
            and bool(action["reason"])
            and d["ranked_psp"] in d["eligible_psps"]
            and (action["psp"] is None or action["psp"] in d["eligible_psps"])
            and d["route_psp"] == (action["psp"] if immediate else None)
            and (not immediate or d["route_psp"] in ALL_PSPS)
            and not set(d["eligible_psps"]).intersection(down)
            and isinstance(d["eligible_psps"], dict)
            and len(d["eligible_psps"]) > 0
            and set(d["eligible_psps"]) <= set(ALL_PSPS)
            and "retry_policy" in d
            and isinstance(d["reasoning"], list)
            and len(d["reasoning"]) > 0
            and set(d["segment_inputs"]) == {"gateway_group", "funding", "issuer", "issuer_bucket", "amount_band"}
        )
        check(f"demo txn valid decision: {item['txn']}", ok)
    check("demo file has 8 transactions", len(demos) == 8)

    # 2. scoring rule: cost_bias=0 is pure approval / max expected_net;
    #    cost_bias=1 is cheapest PSP within 10pp of the best approval.
    d0 = decide(BASE, Config(cost_bias=0.0))
    e0 = d0["eligible_psps"]
    check("cost_bias=0 picks max-p_wilson PSP", d0["route_psp"] == max(e0, key=lambda p: e0[p]["p_wilson"]))
    check("cost_bias=0 pick matches max expected_net PSP", d0["route_psp"] == max(e0, key=lambda p: e0[p]["expected_net"]))

    d1 = decide(BASE, Config(cost_bias=1.0))
    e1 = d1["eligible_psps"]
    best_p = max(v["p_wilson"] for v in e1.values())
    survivors = [p for p, v in e1.items() if v["p_wilson"] >= best_p - 0.10]
    check("cost_bias=1 picks cheapest PSP within 10pp of best approval",
          d1["route_psp"] == min(survivors, key=lambda p: e1[p]["fee_pct"]))
    check("cost_bias is clamped into [0,1]", Config(cost_bias=7.0).cost_bias == 1.0 and Config(cost_bias=-3.0).cost_bias == 0.0)

    # 3. expected_net is p_wilson * amount * (1 - fee)
    net_ok = all(
        abs(v["expected_net"] - v["p_wilson"] * BASE["amount"] * (1 - v["fee_pct"])) < 0.05
        for v in e0.values()
    )
    check("expected_net == p_wilson * amount * (1 - fee_pct)", net_ok)

    # 4. hierarchy: raising min_support can only push segments coarser, never finer
    fine = decide(BASE, Config(min_support=1))
    coarse = decide(BASE, Config(min_support=10**9))
    check("higher min_support never resolves a finer segment",
          all(coarse["eligible_psps"][p]["hierarchy_level"] >= fine["eligible_psps"][p]["hierarchy_level"] for p in fine["eligible_psps"]))
    check("unsatisfiable min_support flags thin data and the static default",
          coarse["static_default"] and all(v["insufficient_data"] for v in coarse["eligible_psps"].values()))

    # 5. operator toggles: psps_down removes a PSP from the pool entirely
    down = decide(BASE, Config(psps_down=frozenset({"psp-a"})))
    check("psps_down removes the PSP from the eligible pool", "psp-a" not in down["eligible_psps"])
    all_down = Config(psps_down=ALL_PSPS)
    no_pool = decide(BASE, all_down)
    check("all PSPs down queues review without PSP",
          no_pool["next_action"]["kind"] == "review"
          and no_pool["route_psp"] is None and no_pool["ranked_psp"] is None)

    # 6. excluded_psps_by_channel is per-channel and generic (no PSP hardcoded in the engine)
    ex = Config(excluded_psps_by_channel={"recurring": {"psp-c"}})
    rec = decide(dict(BASE, gateway="recurring"), ex)
    chk = decide(BASE, ex)
    check("excluded_psps_by_channel drops the PSP on that channel", "psp-c" not in rec["eligible_psps"])
    check("excluded_psps_by_channel leaves other channels untouched", "psp-c" in chk["eligible_psps"])
    check("channel exclusion is explained in the reasoning trail",
          any("excluded_psps_by_channel" in line for line in rec["reasoning"]))

    # 7. retry state machine, keyed on error_class and channel
    def after_decline(err, gateway="checkout", psp="psp-a", attempt=2, history=None, config=None):
        txn = dict(BASE, gateway=gateway, attempt_number=attempt,
                   error_history=history if history is not None else [{"psp": psp, "error_class": err}])
        return decide(txn, config or Config())

    def matches(result, kind, psp=None):
        action = result["next_action"]
        policy = result["retry_policy"]
        retry = kind in {"retry", "wait"}
        return (
            action["kind"] == kind and action["psp"] == psp
            and (psp is None or psp in result["eligible_psps"])
            and result["route_psp"] == (psp if kind in {"route", "retry"} else None)
            and policy["should_retry_on_fail"] == retry
            and policy["next_psp_candidates"] == ([psp] if retry else [])
        )

    prior_down = Config(psps_down={"psp-a"})
    only_prior = Config(psps_down=set(ALL_PSPS) - {"psp-a"})
    for terminal in ("fraud_risk", "invalid_card_info"):
        history = [{"psp": "psp-a", "error_class": terminal},
                   {"psp": "psp-b", "error_class": "generic_decline"}]
        check(f"{terminal} anywhere in history stops even when all PSPs are down",
              matches(after_decline(None, history=history, config=all_down), "stop"))

    funds = after_decline("insufficient_funds", gateway="recurring")
    check("insufficient_funds off-session waits on the same eligible PSP",
          matches(funds, "wait", "psp-a") and funds["retry_policy"]["when"] == "next-billing-window")
    check("insufficient_funds off-session reviews when the original PSP is down",
          matches(after_decline("insufficient_funds", gateway="recurring", config=prior_down), "review"))
    funds_now = after_decline("insufficient_funds")
    failover = funds_now["next_action"]["psp"]
    check("insufficient_funds user-present has one immediate failover",
          failover != "psp-a" and matches(funds_now, "retry", failover))
    check("consecutive insufficient-funds failures wait on the original retry PSP",
          matches(after_decline(None, history=[
              {"psp": "psp-a", "error_class": "insufficient_funds"},
              {"psp": failover, "error_class": "insufficient_funds"},
          ]), "wait", failover))
    check("insufficient_funds waits with no immediate eligible alternative",
          matches(after_decline("insufficient_funds", config=only_prior), "wait", "psp-a"))
    check("insufficient_funds reviews when no provider can take the retry",
          matches(after_decline("insufficient_funds", config=all_down), "review"))

    auth = after_decline("bank_auth_required", gateway="recurring", config=all_down)
    check("off-session authentication changes channel even when all PSPs are down",
          matches(auth, "change_channel") and auth["retry_policy"]["when"] == "reschedule-to-user-present")
    check("user-present authentication prompts the same eligible PSP without a blind retry",
          matches(after_decline("bank_auth_required"), "authenticate", "psp-a"))
    check("user-present authentication cannot prompt an unavailable PSP",
          matches(after_decline("bank_auth_required", config=prior_down), "review"))
    check("the same authentication prompt is limited to one per transaction",
          matches(after_decline(None, history=[
              {"psp": "psp-a", "error_class": "bank_auth_required"},
              {"psp": "psp-a", "error_class": "bank_auth_required"},
          ]), "stop"))

    partial = {**BASE, "attempt_number": 3, "error_history": [
        {"psp": "psp-b", "error_class": "generic_decline"}]}
    check("missing previous attempt prevents failover",
          decide(partial, Config())["next_action"]["kind"] == "review")
    unresolved = {**partial, "error_history": [
        {"psp": "psp-a", "error_class": "unclassified"}, *partial["error_history"]]}
    check("unresolved prior authorization still needs review at the cap",
          decide(unresolved, Config(max_attempts_user_present=3))["next_action"]["kind"] == "review")
    generic = after_decline("generic_decline", psp=d0["ranked_psp"])
    expected_failover = max((p for p in e0 if p != d0["ranked_psp"]), key=lambda p: e0[p]["expected_net"])
    check("generic decline retries an eligible alternative while retaining the ranked PSP as evidence",
          matches(generic, "retry", expected_failover)
          and generic["ranked_psp"] == d0["ranked_psp"])
    check("generic decline reviews when there is no alternative",
          matches(after_decline("generic_decline", config=only_prior), "review"))
    check("generic decline off-session waits for an eligible alternative",
          (scheduled := after_decline("generic_decline", gateway="recurring"))["next_action"]["psp"] != "psp-a"
          and matches(scheduled, "wait", scheduled["next_action"]["psp"]))
    check("a generic decline and processing failure exhaust the same failover budget",
          matches(after_decline(None, config=all_down, history=[
              {"psp": "psp-a", "error_class": "generic_decline"},
              {"psp": "psp-b", "error_class": "other"},
          ]), "stop"))
    for error_class in ("do_not_honor", "unclassified", "timeout"):
        check(f"{error_class} requires review", matches(after_decline(error_class), "review"))
    check("legacy fallback provenance prevents automatic retry",
          matches(after_decline(None, history=[
              {"psp": "psp-a", "error_class": "generic_decline", "source": "fallback"},
              {"psp": "psp-b", "error_class": "generic_decline"},
          ]), "review"))
    check("confirmed decline without a known original PSP requires review",
          matches(after_decline("generic_decline", psp=None), "review"))
    check("later attempts with missing history require review",
          matches(after_decline(None, history=[]), "review"))

    prior_funds = [{"psp": "psp-a", "error_class": "insufficient_funds"}] * 7
    check("attempt cap stops retries",
          matches(after_decline("insufficient_funds", attempt=8, history=prior_funds), "stop"))
    check("off-session gets a higher attempt cap than user-present",
          matches(after_decline("insufficient_funds", gateway="recurring", attempt=8, history=prior_funds), "wait", "psp-a"))

    # 8. unknown inputs degrade instead of crashing
    unk = decide({"amount": 300, "bin6": "000000", "funding": "credit", "gateway": "pos", "attempt_number": 1}, Config())
    check("unknown BIN routes without crashing", unk["route_psp"] in ALL_PSPS)
    check("unknown BIN buckets the issuer to OTHER", unk["segment_inputs"]["issuer_bucket"] == "OTHER")
    unk_f = decide(dict(BASE, funding="crypto"), Config())
    check("unseen funding value degrades to the 'unknown' bucket", unk_f["segment_inputs"]["funding"] == "unknown")
    check("unseen channel requests review", matches(decide(dict(BASE, gateway="teleport"), Config()), "review"))

    # 9. invalid amounts are rejected, not silently routed
    check("non-positive amount raises ValueError", raises(ValueError, lambda: decide(dict(BASE, amount=-50), Config())))
    check("zero amount raises ValueError", raises(ValueError, lambda: decide(dict(BASE, amount=0), Config())))

    print(f"\n{len(RUN)} checks: {len(FAILS)} failed")
    if FAILS:
        print("FAILED:", FAILS)
        sys.exit(1)
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
