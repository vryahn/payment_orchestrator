"""Read one Stripe sandbox authorization, capture and balance entry by reference."""

import argparse
from datetime import datetime, timezone
import http.client
import json
import os
import re
import time
from urllib.parse import urlencode


API_VERSION = "2026-11-18.endive"
REFERENCE_KEY = "orchestrator_operation_id"
TEST_KEY_ENV = "ORCH_STRIPE_TEST_KEY"
STRIPE_STATUSES = {
    "requires_payment_method", "requires_confirmation", "requires_action", "processing", "canceled",
}


class StripeReadError(Exception):
    pass


def stripe_reader(key):
    if not re.fullmatch(r"(?:sk|rk|rkcs)_test_[A-Za-z0-9_]+", key or ""):
        raise ValueError(f"Set {TEST_KEY_ENV} to an authorized Stripe sandbox key.")

    def get(path, params=()):
        query = f"?{urlencode(params)}" if params else ""
        # Fixed TLS origin. Do not follow redirects or expose raw PSP responses.
        for attempt in range(2):
            connection = http.client.HTTPSConnection("api.stripe.com", timeout=5)
            try:
                connection.request("GET", f"/v1{path}{query}", headers={
                    "Authorization": f"Bearer {key}", "Stripe-Version": API_VERSION,
                })
                response = connection.getresponse()
                if response.status == 200:
                    payload = json.loads(response.read(256 * 1024))
                    if not isinstance(payload, dict):
                        raise StripeReadError("invalid_provider_response")
                    return payload
                reason = f"stripe_http_{response.status}"
                if response.status not in {429, 500, 502, 503, 504}:
                    raise StripeReadError(reason)
                retry_after = response.getheader("Retry-After")
                if retry_after and retry_after not in {"0", "1", "2"}:
                    raise StripeReadError(reason)
                delay = max(0.25, int(retry_after or 0))
            except (OSError, http.client.HTTPException):
                reason, delay = "stripe_transport_error", 0.25
            except ValueError:
                raise StripeReadError("invalid_provider_response") from None
            finally:
                connection.close()
            if attempt == 0:
                time.sleep(delay)
        raise StripeReadError(reason)

    return get


def is_id(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r"_[A-Za-z0-9]+", value) is not None


def require(condition, reason):
    if not condition:
        raise StripeReadError(reason)


def reconcile(get, *, account, reference, amount, currency, payment_intent=None):
    if not is_id(account, "acct"):
        raise ValueError("Supply the original Stripe sandbox account ID.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", reference):
        raise ValueError("Reference must be 1–100 ASCII letters, digits, underscores or hyphens.")
    if type(amount) is not int or amount < 1 or not re.fullmatch(r"[a-z]{3}", currency):
        raise ValueError("Use a positive amount in minor units and a lowercase currency code.")
    if payment_intent is not None and not is_id(payment_intent, "pi"):
        raise ValueError("PaymentIntent ID must have the pi_ prefix.")

    report = {
        "provider": "stripe", "mode": "sandbox", "account": account, "reference": reference,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "expected_authorization": {"amount": amount, "currency": currency},
        "authorization": "unknown", "capture": "unknown", "stripe_balance": "unknown",
        "bank_payout": "unverified", "status": "unresolved",
    }
    try:
        actual = get("/account")
        require(actual.get("object") == "account" and actual.get("id") == account,
                "original_stripe_account_mismatch")

        if payment_intent is None:
            search = get("/payment_intents/search", [
                ("query", f"metadata['{REFERENCE_KEY}']:'{reference}'"), ("limit", 2),
            ])
            matches = search.get("data")
            require(search.get("object") == "search_result" and isinstance(matches, list)
                    and type(search.get("has_more")) is bool, "invalid_search_response")
            require(not search["has_more"] and len(matches) <= 1, "ambiguous_reference")
            require(matches, "reference_not_visible")
            match = matches[0]
            require(isinstance(match, dict) and is_id(match.get("id"), "pi"), "invalid_search_response")
            payment_intent = match["id"]

        intent = get(f"/payment_intents/{payment_intent}", [("expand[]", "latest_charge.balance_transaction")])
        metadata = intent.get("metadata")
        require(intent.get("object") == "payment_intent" and intent.get("id") == payment_intent
                and intent.get("livemode") is False and isinstance(metadata, dict)
                and metadata.get(REFERENCE_KEY) == reference, "payment_intent_identity_mismatch")
        require(type(intent.get("amount")) is int and intent["amount"] == amount
                and intent.get("currency") == currency, "authorization_amount_or_currency_mismatch")
        status = intent.get("status")
        report["payment_intent"] = payment_intent
        if isinstance(status, str) and status in STRIPE_STATUSES:
            report["reason"] = status
            return report
        require(status in ("requires_capture", "succeeded"), "unrecognized_payment_intent_status")

        charge = intent.get("latest_charge")
        require(isinstance(charge, dict) and charge.get("object") == "charge"
                and is_id(charge.get("id"), "ch") and charge.get("payment_intent") == payment_intent
                and charge.get("livemode") is False and charge.get("currency") == currency
                and charge.get("status") == "succeeded" and charge.get("paid") is True,
                "charge_evidence_mismatch")
        method = charge.get("payment_method_details")
        require(isinstance(method, dict) and method.get("type") == "card", "unsupported_payment_method")
        report["charge"] = charge["id"]
        require(type(charge.get("amount")) is int and charge["amount"] == amount,
                "charge_authorization_amount_mismatch")
        require(charge.get("disputed") is False and charge.get("refunded") is False
                and type(charge.get("amount_refunded")) is int and charge["amount_refunded"] == 0,
                "refund_or_dispute_requires_review")
        if status == "requires_capture":
            capturable = intent.get("amount_capturable")
            capture_total = charge.get("amount_captured")
            require(charge.get("captured") is False and type(capture_total) is int and capture_total == 0
                    and type(capturable) is int and capturable == amount, "authorization_evidence_mismatch")
            report.update(authorization="confirmed", capture="awaiting_capture", reason="requires_capture")
            return report

        captured = charge.get("amount_captured")
        received = intent.get("amount_received")
        require(charge.get("captured") is True and type(captured) is int and 0 < captured <= amount
                and type(received) is int and received == captured, "capture_evidence_mismatch")
        report.update(authorization="confirmed", capture="confirmed" if captured == amount else "partial",
                      captured_amount=captured)

        balance = charge.get("balance_transaction")
        require(balance is not None, "balance_transaction_not_visible")
        require(isinstance(balance, dict) and balance.get("object") == "balance_transaction"
                and is_id(balance.get("id"), "txn") and balance.get("source") == charge["id"],
                "balance_transaction_identity_mismatch")
        require(balance.get("currency") == currency and balance.get("exchange_rate") is None,
                "balance_currency_or_fx_mismatch")
        require(balance.get("type") == "charge", "unexpected_balance_transaction_type")
        gross, fee, net = (balance.get(field) for field in ("amount", "fee", "net"))
        require(all(type(value) is int for value in (gross, fee, net)) and gross == captured
                and fee >= 0 and gross - fee == net, "balance_amount_mismatch")
        require(balance.get("status") in ("available", "pending")
                and type(balance.get("available_on")) is int, "invalid_balance_status")
        report["balance_transaction"] = {field: balance[field] for field in (
            "id", "amount", "fee", "net", "currency", "status", "available_on",
        )}
        report["stripe_balance"] = balance["status"]
        if captured != amount:
            report["reason"] = "partial_capture"
        elif balance["status"] == "pending":
            report["reason"] = "balance_pending"
        else:
            report["status"] = "matched_to_available_balance"
    except StripeReadError as error:
        report["reason"] = str(error)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--psp", required=True, choices=["stripe"], help="original PSP from the outgoing attempt")
    parser.add_argument("--account", required=True, help="original Stripe sandbox account ID (acct_…)")
    parser.add_argument("--reference", required=True, help="original operation reference written to Stripe metadata")
    parser.add_argument("--amount", required=True, type=int, help="original authorized amount in minor units")
    parser.add_argument("--currency", required=True, help="original currency, lowercase (e.g. usd)")
    parser.add_argument("--payment-intent", help="original PaymentIntent ID if recorded (pi_…)")
    args = parser.parse_args(argv)
    try:
        report = reconcile(stripe_reader(os.environ.get(TEST_KEY_ENV)), account=args.account, reference=args.reference,
                           amount=args.amount, currency=args.currency, payment_intent=args.payment_intent)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(report))
    return 0 if report["status"] == "matched_to_available_balance" else 1


if __name__ == "__main__":
    raise SystemExit(main())
