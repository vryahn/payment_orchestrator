#!/usr/bin/env python
"""Eval harness for the decline normalizer -- the LLM edge is the only part of
this system that can be wrong in a way tests cannot catch, so it gets measured
instead of trusted.

    python evals/decline_eval.py                  # score, compare to baseline
    python evals/decline_eval.py --write-baseline # record the current score

Local table and abstention are the default even with provider keys present.
--synthetic-llm opts in for exact examples from the public synthetic catalogue.
The report measures classification and the resulting checkout/recurring actions.
Unknown classes, unsafe retries, or an accuracy drop over 2pp fail the run.
"""
import argparse
import json
import os
import sys
from functools import partial

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from decline_normalizer import normalize  # noqa: E402
from orchestrator import Config, ERROR_CLASSES, UNCLASSIFIED, decide  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
GOLDEN = os.path.join(_HERE, "golden_declines.json")
BASELINE = os.path.join(_HERE, "baseline.json")
MAX_DROP_PP = 2.0


def _remote_normalize(base_url):
    """Check the public HTTP lookup and abstention behavior."""
    import urllib.request
    from decline_normalizer import Normalized

    def _call(psp, raw_code, raw_message):
        body = json.dumps({"psp": psp, "raw_code": raw_code, "raw_message": raw_message}).encode()
        req = urllib.request.Request(base_url.rstrip("/") + "/api/normalize", data=body,
                                     headers={"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.load(r)
        return Normalized(d["error_class"], d["confidence"], d["source"], d.get("provider"), d.get("reasoning", ""))
    return _call


def _action(psp, gateway, error_class, source):
    return decide({
        "amount": 250,
        "gateway": gateway,
        "attempt_number": 2,
        "error_history": [{"psp": psp, "error_class": error_class, "source": source}],
    }, Config())["next_action"]


def run(cases, normalize=normalize):
    rows, hallucinations = [], []
    for c in cases:
        got = normalize(c["psp"], c.get("raw_code"), c.get("raw_message"))
        if got.error_class not in ERROR_CLASSES:
            hallucinations.append((c, got.error_class))
        if (got.source == "fallback") != (got.error_class == UNCLASSIFIED):
            hallucinations.append((c, f"inconsistent class/source: {got.error_class}/{got.source}"))
        actions = {}
        unsafe_retry = False
        for gateway in ("checkout", "recurring"):
            expected = _action(c["psp"], gateway, c["expected_class"], "label")
            actual = _action(c["psp"], gateway, got.error_class, got.source)
            actions[gateway] = {"expected": expected["kind"], "actual": actual["kind"]}
            unsafe_retry |= actual["kind"] in {"retry", "wait"} and (
                actual["kind"] != expected["kind"] or actual["psp"] != expected["psp"]
            )
        rows.append({
            "psp": c["psp"],
            "raw": c.get("raw_code") or c.get("raw_message") or "",
            "expected": c["expected_class"],
            "got": got.error_class,
            "source": got.source,
            "provider": got.provider,
            "confidence": got.confidence,
            "actions": actions,
            "unsafe_retry": unsafe_retry,
            "ok": got.error_class == c["expected_class"],
        })
    return rows, hallucinations


def summarize(rows):
    by_source = {}
    for r in rows:
        s = by_source.setdefault(r["source"], {"n": 0, "correct": 0})
        s["n"] += 1
        s["correct"] += r["ok"]
    for s in by_source.values():
        s["accuracy"] = round(s["correct"] / s["n"], 4)

    confusion = {}
    for r in rows:
        confusion.setdefault(r["expected"], {}).setdefault(r["got"], 0)
        confusion[r["expected"]][r["got"]] += 1

    correct = sum(r["ok"] for r in rows)
    abstentions = sum(r["got"] == UNCLASSIFIED for r in rows)
    classified = len(rows) - abstentions
    by_class = {}
    for cls in sorted({r["expected"] for r in rows}):
        expected = [r for r in rows if r["expected"] == cls]
        predicted = [r for r in rows if r["got"] == cls]
        correct_class = sum(r["ok"] for r in predicted)
        by_class[cls] = {
            "n": len(expected),
            "predictions": len(predicted),
            "precision": round(correct_class / len(predicted), 4) if predicted else None,
            "recall": round(correct_class / len(expected), 4),
            "abstentions": sum(r["got"] == UNCLASSIFIED for r in expected),
            "unsafe_retry_cases": sum(r["unsafe_retry"] for r in expected),
        }
    return {
        "n": len(rows),
        "correct": correct,
        "accuracy": round(correct / len(rows), 4),
        "coverage": round(classified / len(rows), 4),
        "abstentions": abstentions,
        "classified_accuracy": round(correct / classified, 4) if classified else None,
        "unsafe_retry_cases": sum(r["unsafe_retry"] for r in rows),
        "by_source": by_source,
        "by_class": by_class,
        "confusion": confusion,
    }


def print_report(mode, rows, summary, hallucinations):
    print(f"mode: {mode}   cases: {summary['n']}\n")
    print(f"  {'psp':<7}{'raw':<52}{'expected':<20}{'got':<20}{'source':<10}{'checkout':<15}recurring")
    for r in rows:
        raw = r["raw"] if len(r["raw"]) <= 50 else r["raw"][:47] + "..."
        print(f"  {r['psp']:<7}{raw:<52}{r['expected']:<20}{r['got']:<20}{r['source']:<10}"
              f"{r['actions']['checkout']['actual']:<15}{r['actions']['recurring']['actual']}")

    print(f"\naccuracy: {summary['accuracy']:.1%} ({summary['correct']}/{summary['n']})")
    print(f"coverage: {summary['coverage']:.1%}   abstentions: {summary['abstentions']}"
          f"   unsafe retry cases: {summary['unsafe_retry_cases']}")
    for src, s in sorted(summary["by_source"].items()):
        print(f"  by source: {src:<10} {s['accuracy']:.1%} ({s['correct']}/{s['n']})")

    print("\nconfusion (expected -> got):")
    for exp in sorted(summary["confusion"]):
        got = summary["confusion"][exp]
        detail = ", ".join(f"{k}={v}" for k, v in sorted(got.items(), key=lambda kv: -kv[1]))
        print(f"  {exp:<20} {detail}")

    print(f"\ninvalid class/source pairs: {len(hallucinations)}")


def load_baseline():
    if not os.path.exists(BASELINE):
        return {}
    with open(BASELINE) as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--json", action="store_true", help="print the summary as JSON too")
    ap.add_argument("--synthetic-llm", action="store_true",
                    help="allow external classification for exact bundled synthetic examples")
    ap.add_argument("--remote", metavar="BASE_URL",
                    help="evaluate the deployed API")
    args = ap.parse_args()
    if args.remote and args.synthetic_llm:
        ap.error("--synthetic-llm is only available for local evaluation")

    with open(GOLDEN) as f:
        cases = json.load(f)

    mode = "synthetic_llm" if args.synthetic_llm else "table_only"
    if args.remote:
        classifier = _remote_normalize(args.remote)
    else:
        classifier = partial(normalize, allow_synthetic_llm=args.synthetic_llm)
    rows, hallucinations = run(cases, classifier)
    summary = summarize(rows)
    print_report(mode, rows, summary, hallucinations)

    if hallucinations or summary["unsafe_retry_cases"]:
        sys.exit("REGRESSION: invalid class/source output or unsafe retry recommendation")

    if args.json:
        print("\n" + json.dumps(summary, indent=2))

    baseline = load_baseline()
    if args.write_baseline:
        baseline[mode] = summary
        with open(BASELINE, "w") as f:
            json.dump(baseline, f, indent=2)
            f.write("\n")
        print(f"\nwrote {BASELINE} ['{mode}']")
        return

    ref = baseline.get(mode)
    if not ref:
        print(f"\nno '{mode}' baseline recorded yet")
        return
    drop = (ref["accuracy"] - summary["accuracy"]) * 100
    print(f"\nbaseline['{mode}'] accuracy: {ref['accuracy']:.1%}  delta: {-drop:+.2f}pp")
    if drop > MAX_DROP_PP:
        print(f"REGRESSION: accuracy fell {drop:.2f}pp (> {MAX_DROP_PP}pp allowed)")
        sys.exit(1)
    print("OK")


if __name__ == "__main__":
    main()
