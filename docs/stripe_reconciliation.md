# Reconcile one Stripe sandbox authorization

`reconcile.py` reads one sandbox payment after an authorization response is lost. It reports the authorization, capture, and corresponding Stripe balance entry as evidence becomes available. The routing demo uses fictional PSPs. The command requires that the original attempt was sent to Stripe, and its output is an operator report for comparison with the originating system’s records.

## Before submission

The system sending the authorization must persist the original PSP and account, a unique operation reference, the amount in minor units, currency, outbound idempotency key, and submission time. Set `metadata[orchestrator_operation_id]` to the reference when creating the Stripe PaymentIntent and record its `pi_` ID when received. Use a separate key and operation reference in the originating system for each independent financial operation. The query below uses the authorization reference on the PaymentIntent.

If the response is lost, hold the attempt for review and use the same PSP and account. A missing search result or a `404` leaves the operation unresolved. Stripe Search is eventually consistent, so prefer direct retrieval when the original `pi_` ID is available. Preserve the request and check the Stripe request log, trusted events, or the Dashboard if the reference still fails to resolve. Stripe may prune idempotency keys after 24 hours. Reusing a pruned key creates a new request, so elapsed time or empty search results cannot authorize a new submission. [Stripe Search](https://docs.stripe.com/api/payment_intents/search) · [Idempotent requests](https://docs.stripe.com/api/idempotent_requests)

## Operator lookup

Inject the original account’s sandbox credential into `ORCH_STRIPE_TEST_KEY`. Prefer a restricted test key with read access to the account, PaymentIntents, Charges, and Balance Transactions. Then run:

```sh
python3 reconcile.py --psp stripe --account "$STRIPE_SANDBOX_ACCOUNT" --reference "$OPERATION_REFERENCE" --amount 1000 --currency usd
```

Add `--payment-intent "$PAYMENT_INTENT_ID"` to query the recorded object directly. Both paths require the same exact metadata reference, authorization amount, currency, and original account. For a balance match the CLI checks that the Charge belongs to the PaymentIntent and the Balance Transaction belongs to the Charge, then verifies gross, fee, and net in the original currency. All amounts in the output are in minor units. [PaymentIntent retrieval](https://docs.stripe.com/api/payment_intents/retrieve) · [Charge](https://docs.stripe.com/api/charges/object) · [Balance Transaction](https://docs.stripe.com/api/balance_transactions/object)

- Exit `0` means a full capture matches an available Stripe balance entry. `bank_payout` remains `unverified`.
- Exit `1` returns an unresolved report with `reason`. A confirmed authorization awaiting capture, a partial capture, a pending or missing balance entry, ambiguous search results, and provider errors all take this path. Known capture evidence remains in the report when balance evidence is missing or fails validation.
- Exit `2` means missing or invalid input or test credentials. The command makes only `GET` requests. It retries eligible reads once and leaves unresolved attempts for the operator.

Use the command for a single card authorization and single capture in the same currency. FX, multicapture, connected-account routing, refunds, and disputes require additional evidence. The project’s SQLite outbox records routing decisions and has no capture or settlement postings. Record the JSON evidence against the original attempt in the sending system and route discrepancies to the payment operator for review.

## Bank payout

Stripe reports when the entry’s net funds become available in its balance. To prove bank receipt for an automatic payout, find the balance transaction `txn_` in the itemized payout reconciliation report, or list balance transactions filtered by the known `po_` payout ID. Match that payout’s amount, currency, and reference to the corresponding bank statement credit. Manual payouts require reconciling movements against the balance history because Stripe cannot identify the constituent transactions. [Payout reconciliation](https://docs.stripe.com/payouts/reconciliation) · [Itemized report](https://docs.stripe.com/reports/payout-reconciliation)

## Sandbox reproduction

`python3 test_reconcile.py` uses synthetic responses and is included in the release gate. To exercise Stripe itself, use an authorized sandbox and a credential with write access for the **fixture setup only**. For a disposable US sandbox, Stripe’s `pm_card_bypassPending` puts a test capture directly into the available balance. [Testing environments](https://docs.stripe.com/testing-use-cases) · [Test cards for available balance](https://docs.stripe.com/testing#available-balance)

1. Generate a unique `OPERATION_REFERENCE` before submission. In a shell with `ORCH_STRIPE_TEST_KEY` injected and `STRIPE_SANDBOX_ACCOUNT` set to the intended sandbox, run the following `bash` block. It checks the account before creating test data. The redirected response simulates a client that has lost its response and has no `pi_` ID.

   ```bash
   set -o pipefail
   case "$ORCH_STRIPE_TEST_KEY" in sk_test_*|rk_test_*|rkcs_test_*) ;; *) exit 2 ;; esac
   test -n "$STRIPE_SANDBOX_ACCOUNT" && test -n "$OPERATION_REFERENCE" || exit 2
   stripe_test() { STRIPE_API_KEY="$ORCH_STRIPE_TEST_KEY" stripe "$@"; }
   test "$(stripe_test get /v1/account | jq -r .id)" = "$STRIPE_SANDBOX_ACCOUNT" || exit 2
   stripe_test payment_intents create --stripe-version 2026-11-18.endive -d amount=1000 -d currency=usd -d 'allowed_payment_method_types[]=card' -d capture_method=manual -d payment_method=pm_card_bypassPending -d confirm=true -d "metadata[orchestrator_operation_id]=$OPERATION_REFERENCE" --idempotency "$OPERATION_REFERENCE-authorize" > /dev/null
   ```

2. Run the operator lookup without `--payment-intent`. If Stripe’s search index has not caught up, wait and rerun the lookup. Expect `authorization: confirmed` and `capture: awaiting_capture`. Copy `payment_intent` from that JSON to `PAYMENT_INTENT_ID`.
3. Capture the **test** PaymentIntent with `stripe_test payment_intents capture "$PAYMENT_INTENT_ID" --stripe-version 2026-11-18.endive --idempotency "$OPERATION_REFERENCE-capture" > /dev/null`. Run the same lookup again. Expect the same `pi_` and `ch_` references, captured amount `1000`, a balance transaction satisfying `amount - fee = net`, and `bank_payout: unverified`. Rerunning the lookup should return the same identifiers and should never create another charge.
