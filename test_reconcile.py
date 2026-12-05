"""Offline checks for the Stripe reconciliation command and transport."""

import contextlib
import io
import json
import os
import unittest
from unittest.mock import MagicMock, Mock, patch

from reconcile import API_VERSION, REFERENCE_KEY, StripeReadError, main, reconcile, stripe_reader


ACCOUNT = "acct_original"
REFERENCE = "auth_checkout_73"
INTENT = "pi_original"
CHARGE = "ch_original"
INPUT = dict(account=ACCOUNT, reference=REFERENCE, amount=1000, currency="usd")
ARGS = ["--psp", "stripe", "--account", ACCOUNT, "--reference", REFERENCE,
        "--amount", "1000", "--currency", "usd"]


def stripe_objects():
    balance = {"id": "txn_original", "object": "balance_transaction", "source": CHARGE,
               "amount": 1000, "fee": 59, "net": 941, "currency": "usd", "status": "available",
               "available_on": 1796490000, "exchange_rate": None, "type": "charge"}
    charge = {"id": CHARGE, "object": "charge", "payment_intent": INTENT, "livemode": False,
              "status": "succeeded", "paid": True, "captured": True, "currency": "usd",
              "amount": 1000, "amount_captured": 1000, "amount_refunded": 0, "disputed": False,
              "refunded": False, "balance_transaction": balance,
              "payment_method_details": {"type": "card", "card": {"last4": "4242"}}}
    intent = {"id": INTENT, "object": "payment_intent", "livemode": False, "status": "succeeded",
              "amount": 1000, "currency": "usd", "amount_received": 1000, "latest_charge": charge,
              "metadata": {REFERENCE_KEY: REFERENCE}, "client_secret": "fake_client_secret"}
    return {
        "/account": {"id": ACCOUNT, "object": "account"},
        "/payment_intents/search": {"object": "search_result", "data": [{"id": INTENT}], "has_more": False},
        f"/payment_intents/{INTENT}": intent,
    }


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.objects = stripe_objects()
        self.intent = self.objects[f"/payment_intents/{INTENT}"]
        self.charge = self.intent["latest_charge"]
        self.balance = self.charge["balance_transaction"]
        self.search = self.objects["/payment_intents/search"]
        self.get = Mock(side_effect=lambda path, params=(): self.objects[path])

    def test_lost_response_then_capture_and_balance_on_same_reference(self):
        self.intent.update(status="requires_capture", amount_capturable=1000, amount_received=0)
        self.charge.update(captured=False, amount_captured=0, balance_transaction=None)
        authorization = reconcile(self.get, **INPUT)
        self.assertEqual(authorization["authorization"], "confirmed")
        self.assertEqual(authorization["capture"], "awaiting_capture")
        self.assertEqual(authorization["status"], "unresolved")
        self.get.assert_any_call("/payment_intents/search", [
            ("query", f"metadata['{REFERENCE_KEY}']:'{REFERENCE}'"), ("limit", 2),
        ])

        self.intent.update(status="succeeded", amount_capturable=0, amount_received=1000)
        self.charge.update(captured=True, amount_captured=1000)
        capture = reconcile(self.get, **INPUT, payment_intent=INTENT)
        self.assertEqual(capture["capture"], "confirmed")
        self.assertEqual(capture["reason"], "balance_transaction_not_visible")

        self.charge["balance_transaction"] = self.balance
        self.balance["status"] = "pending"
        self.assertEqual(reconcile(self.get, **INPUT)["reason"], "balance_pending")
        self.balance["status"] = "available"
        output = io.StringIO()
        with patch.dict(os.environ, ORCH_STRIPE_TEST_KEY="rk_test_fixture"), \
             patch("reconcile.stripe_reader", return_value=self.get), contextlib.redirect_stdout(output):
            self.assertEqual(main(ARGS), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["status"], "matched_to_available_balance")
        self.assertEqual(report["balance_transaction"]["net"], 941)
        self.assertEqual(report["bank_payout"], "unverified")
        self.assertNotIn("fake_client_secret", output.getvalue())
        self.assertNotIn("4242", output.getvalue())

    def test_absence_and_incomplete_or_ambiguous_search_stay_unresolved(self):
        self.search["data"] = []
        self.assertEqual(reconcile(self.get, **INPUT)["reason"], "reference_not_visible")
        self.search["data"] = [{"id": INTENT}, {"id": "pi_duplicate"}]
        self.assertEqual(reconcile(self.get, **INPUT)["reason"], "ambiguous_reference")
        self.search.update(data=[{"id": INTENT}], has_more=True)
        self.assertEqual(reconcile(self.get, **INPUT)["reason"], "ambiguous_reference")
        self.assertFalse(any(c.args[0].startswith("/payment_intents/pi_") for c in self.get.call_args_list))

    def test_wrong_account_stops_before_any_payment_read(self):
        self.objects["/account"]["id"] = "acct_wrong"
        self.assertEqual(reconcile(self.get, **INPUT)["reason"], "original_stripe_account_mismatch")
        self.get.assert_called_once_with("/account")

    def test_payment_evidence_mismatches_stay_unresolved(self):
        for record, field, value, reason in (
            (self.intent, "metadata", {REFERENCE_KEY: "another_op"}, "payment_intent_identity_mismatch"),
            (self.intent, "livemode", True, "payment_intent_identity_mismatch"),
            (self.intent, "amount", 1200, "authorization_amount_or_currency_mismatch"),
            (self.charge, "payment_intent", "pi_other", "charge_evidence_mismatch"),
            (self.charge, "amount", 1100, "charge_authorization_amount_mismatch"),
            (self.charge, "amount_refunded", 100, "refund_or_dispute_requires_review"),
            (self.charge, "refunded", True, "refund_or_dispute_requires_review"),
            (self.charge, "disputed", True, "refund_or_dispute_requires_review"),
            (self.balance, "type", "adjustment", "unexpected_balance_transaction_type"),
            (self.balance, "source", "ch_other", "balance_transaction_identity_mismatch"),
            (self.balance, "currency", "eur", "balance_currency_or_fx_mismatch"),
            (self.balance, "net", 940, "balance_amount_mismatch"),
        ):
            with self.subTest(field=field):
                previous, record[field] = record[field], value
                report = reconcile(self.get, **INPUT, payment_intent=INTENT)
                self.assertEqual(report["status"], "unresolved")
                self.assertEqual(report["reason"], reason)
                record[field] = previous

    def test_partial_capture_can_have_a_balance_entry_without_matching_expected_amount(self):
        self.intent["amount_received"] = self.charge["amount_captured"] = self.balance["amount"] = 700
        self.balance["net"] = 641
        report = reconcile(self.get, **INPUT)
        self.assertEqual(report["capture"], "partial")
        self.assertEqual(report["stripe_balance"], "available")
        self.assertEqual(report["status"], "unresolved")

    def test_definitive_retrieval_404_does_not_authorize_resubmission(self):
        self.get.side_effect = [self.objects["/account"], StripeReadError("stripe_http_404")]
        report = reconcile(self.get, **INPUT, payment_intent=INTENT)
        self.assertEqual(report["status"], "unresolved")
        self.assertEqual(report["authorization"], "unknown")
        self.assertEqual(report["reason"], "stripe_http_404")

    @patch("reconcile.http.client.HTTPSConnection")
    def test_live_key_rejected_before_transport(self, connect):
        with self.assertRaises(ValueError):
            stripe_reader("sk_live_fake_secret")
        connect.assert_not_called()

    @patch("reconcile.time.sleep")
    @patch("reconcile.http.client.HTTPSConnection")
    def test_get_uses_fixed_origin_and_bounds_retry(self, connect, sleep):
        connection = connect.return_value
        response = MagicMock(status=200)
        response.read.return_value = b'{"id": "txn_example"}'
        connection.getresponse.side_effect = [TimeoutError(), response]
        report = stripe_reader("rk_test_fixture")("/payment_intents/pi_example", [("expand[]", "latest_charge")])
        self.assertEqual(report, {"id": "txn_example"})
        connect.assert_called_with("api.stripe.com", timeout=5)
        connection.request.assert_called_with(
            "GET", "/v1/payment_intents/pi_example?expand%5B%5D=latest_charge",
            headers={"Authorization": "Bearer rk_test_fixture", "Stripe-Version": API_VERSION},
        )
        self.assertEqual(connection.request.call_count, 2)
        sleep.assert_called_once_with(0.25)


if __name__ == "__main__":
    unittest.main()
