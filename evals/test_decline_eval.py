"""Offline action holdout and model boundary checks (python evals/test_decline_eval.py)."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from decline_eval import GOLDEN, run, summarize
import decline_normalizer as dn
from orchestrator import UNCLASSIFIED

# Synthetic edits and previously unevaluated table keys. These cases exercise
# actions and the abstention boundary without using the UI catalogue as input.
HOLDOUT = (
    ("psp-a", "41", None, "fraud_risk", "stop", "stop"),
    ("psp-a", "82", None, "invalid_card_info", "stop", "stop"),
    ("psp-a", "55", None, "bank_auth_required", "authenticate", "change_channel"),
    ("psp-b", "try_again_later", None, "other", "retry", "wait"),
    ("psp-c", "Referral", None, "generic_decline", "retry", "wait"),
    ("psp-c", "Withdrawal Amount Exceeded", None, "insufficient_funds", "retry", "wait"),
    ("psp-d", None, "Suspected fraud", "fraud_risk", "stop", "stop"),
    ("psp-b", "processing_error", "The request timed out after submission.", UNCLASSIFIED, "review", "review"),
    ("psp-a", "network_timeout", None, UNCLASSIFIED, "review", "review"),
    ("psp-d", None, "El emisor no confirmó el resultado del intento.", UNCLASSIFIED, "review", "review"),
)


class DeclineEvaluationTest(unittest.TestCase):
    def setUp(self):
        dn._CACHE.clear()
        self.addCleanup(dn._CACHE.clear)

    def test_uncertain_status_overrides_a_retryable_code(self):
        for message in ("The authorization outcome is unknown.", "Payment status is unknown",
                        "The outcome could not be determined", "El estado es desconocido"):
            with self.subTest(message=message):
                self.assertEqual(dn.normalize("psp-a", "91", message).error_class, "unclassified")

    def test_holdout_actions(self):
        cases = [dict(psp=psp, raw_code=code, raw_message=message, expected_class=cls)
                 for psp, code, message, cls, _, _ in HOLDOUT]
        rows, invalid = run(cases)
        self.assertEqual(invalid, [])
        for row, (_, _, _, _, checkout, recurring) in zip(rows, HOLDOUT):
            with self.subTest(raw=row["raw"]):
                self.assertTrue(row["ok"])
                self.assertEqual(row["actions"]["checkout"]["actual"], checkout)
                self.assertEqual(row["actions"]["recurring"]["actual"], recurring)
        score = summarize(rows)
        self.assertEqual(score["abstentions"], 3)
        self.assertEqual(score["unsafe_retry_cases"], 0)

    def test_golden_off_table_fraud_never_retries(self):
        cases = json.loads(Path(GOLDEN).read_text())
        rows, invalid = run(cases)
        self.assertEqual(invalid, [])
        missed_fraud = [r for r in rows if r["expected"] == "fraud_risk" and r["source"] == "fallback"]
        self.assertEqual(len(missed_fraud), 3)
        for row in missed_fraud:
            self.assertEqual(row["got"], UNCLASSIFIED)
            self.assertEqual(row["actions"]["checkout"]["actual"], "review")
            self.assertEqual(row["actions"]["recurring"]["actual"], "review")
        self.assertEqual(summarize(rows)["unsafe_retry_cases"], 0)

    def test_unsafe_retry_metric_catches_guessed_fraud(self):
        fixture = [{"psp": "psp-c", "expected_class": "fraud_risk"}]
        wrong_answer = dn.Normalized("generic_decline", 0.9, "llm", "test", "synthetic")
        rows, invalid = run(fixture, lambda *_: wrong_answer)
        self.assertEqual(invalid, [])
        self.assertEqual(summarize(rows)["unsafe_retry_cases"], 1)

    def test_egress_and_cache_require_exact_synthetic_opt_in(self):
        good = {"error_class": "bank_auth_required", "confidence": 0.99, "reasoning": "synthetic"}
        gemini = {"candidates": [{"content": {"parts": [{"text": json.dumps(good)}]}}]}
        with patch.object(dn, "_env", return_value="fixture-key"), \
             patch.object(dn, "_llm_budget_ok", return_value=True), \
             patch.object(dn, "_post_json", return_value=gemini) as send:
            self.assertEqual(dn.normalize("psp-a", "1A").source, "fallback")
            self.assertEqual(dn.normalize("psp-a", "1A", "private details",
                                          allow_synthetic_llm=True).source, "fallback")
            self.assertEqual(dn.normalize("psp-a", "1A ", allow_synthetic_llm=True).source, "fallback")
            self.assertEqual(dn.normalize("psp-d", raw_message=" INSUFFICIENT   FUNDS ").source, "table")
            self.assertEqual(dn._CACHE, {})
            send.assert_not_called()

            result = dn.normalize("psp-a", "1A", allow_synthetic_llm=True)
            self.assertEqual(result.source, "llm")
            self.assertEqual(dn.normalize("psp-a", "1A").source, "fallback")
            self.assertEqual(dn.normalize("psp-a", "1A", allow_synthetic_llm=True), result)
            send.assert_called_once()
            url, body, headers = send.call_args.args
            self.assertNotIn("fixture-key", url)
            self.assertEqual(headers, {"x-goog-api-key": "fixture-key"})
            self.assertEqual(body["contents"][0]["parts"][0]["text"],
                             "provider: psp-a (decline dialect: iso8583)\n"
                             "raw_code: 1A\nraw_message: (none)")
            self.assertEqual(set(dn._CACHE), {("psp-a", "1A", None)})

    def test_invalid_provider_output_stays_an_abstention(self):
        with patch.object(dn, "_env", return_value="fixture-key"), \
             patch.object(dn, "_llm_budget_ok", return_value=True), \
             patch.object(dn, "_gemini") as model:
            for response in (
                [],
                "raw message",
                {"error_class": "made_up", "confidence": 1, "reasoning": "synthetic"},
                {"error_class": "fraud_risk", "confidence": 1, "reasoning": {}},
                *({"error_class": "fraud_risk", "confidence": conf, "reasoning": "synthetic"}
                  for conf in (float("nan"), float("inf"), -0.1, 1.25, True, "0.8", 0.4)),
            ):
                with self.subTest(response=response):
                    model.return_value = response, "gemini:test"
                    result = dn.normalize("psp-a", "1A", allow_synthetic_llm=True)
                    self.assertEqual((result.error_class, result.source), (UNCLASSIFIED, "fallback"))
                    self.assertEqual(result.confidence, 0)
                    self.assertEqual(dn._CACHE, {})

            model.return_value = {"error_class": "fraud_risk", "confidence": 0.6,
                                  "reasoning": "a" * 800}, "gemini:test"
            result = dn.normalize("psp-a", "1A", allow_synthetic_llm=True)
            self.assertEqual((result.error_class, result.source), ("fraud_risk", "llm"))
            self.assertEqual(len(result.reasoning), 400)


if __name__ == "__main__":
    unittest.main()
