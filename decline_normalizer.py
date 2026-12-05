#!/usr/bin/env python
"""The LLM edge on the way IN: heterogeneous PSP decline dialects -> one enum.

Every PSP reports declines in its own private vocabulary. psp-a speaks ISO 8583
numerics ('05', '51'), psp-b a Stripe-like `decline_code`, psp-c an Adyen-like
`refusalReason`, psp-d whatever prose its acquirer's bank happened to send. The
retry state machine in orchestrator.py keys on exactly one vocabulary --
orchestrator.ERROR_CLASSES -- because the routing decision has to be
deterministic and auditable. So the translation problem has to be solved
*before* the engine, not inside it.

    normalize(psp, raw_code=None, raw_message=None, *, allow_synthetic_llm=False)

Exact table matches are local. Unknown outcomes and unmatched inputs abstain.
Only explicitly enabled examples from the bundled synthetic catalogue can
reach a model. Provider output is accepted inside the classification schema
and confidence bounds.
"""
import argparse
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

from orchestrator import CLASSIFIED_ERROR_CLASSES, UNCLASSIFIED

TIMEOUT = 8
MIN_CONFIDENCE = 0.6
MAX_INPUT_CHARS = 4096
GEMINI_MODELS = ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-2.5-flash"]
MISTRAL_MODEL = "mistral-small-latest"

PSP_DIALECT = {
    "psp-a": "iso8583",       # numeric response codes
    "psp-b": "stripe_like",   # snake_case decline_code
    "psp-c": "adyen_like",    # human-ish refusalReason
    "psp-d": "free_text",     # raw bank message, no code at all
}
DEFAULT_DIALECT = "free_text"

# Only exact inputs from this catalogue can cross the model boundary.
NORMALIZE_SAMPLES = [
    {"psp": "psp-a", "raw_code": "05", "raw_message": None, "label": "ISO 8583 05 -- do not honor (table)"},
    {"psp": "psp-a", "raw_code": "65", "raw_message": None, "label": "ISO 8583 65 -- soft decline, SCA (table)"},
    {"psp": "psp-a", "raw_code": "1A", "raw_message": None, "label": "ISO 8583 1A -- SCA soft decline (off-table)"},
    {"psp": "psp-b", "raw_code": "insufficient_funds", "raw_message": None, "label": "Stripe-like insufficient_funds (table)"},
    {"psp": "psp-b", "raw_code": "authentication_required", "raw_message": None, "label": "Stripe-like authentication_required (table)"},
    {"psp": "psp-b", "raw_code": "insufficent_funds", "raw_message": None, "label": "Stripe-like, misspelled by the PSP (off-table)"},
    {"psp": "psp-c", "raw_code": "FRAUD-CANCELLED", "raw_message": None, "label": "Adyen-like FRAUD-CANCELLED (table)"},
    {"psp": "psp-c", "raw_code": "Blocked Card", "raw_message": None, "label": "Adyen-like Blocked Card (table)"},
    {"psp": "psp-c", "raw_code": "Card Reported Lost", "raw_message": None, "label": "Adyen-like, unusual wording (off-table)"},
    {"psp": "psp-d", "raw_code": None, "raw_message": "Insufficient funds", "label": "Bank text, pinned exact string (table)"},
    {"psp": "psp-d", "raw_code": None, "raw_message": "The transaction was declined because the available balance on the account is lower than the amount requested.", "label": "Bank text, verbose prose (off-table)"},
    {"psp": "psp-d", "raw_code": None, "raw_message": "Declined.", "label": "Bank text, ambiguous (off-table)"},
]
_SYNTHETIC_INPUTS = frozenset(
    (item["psp"], item["raw_code"], item["raw_message"]) for item in NORMALIZE_SAMPLES
)
_UNKNOWN_OUTCOME = re.compile(
    r"\b(?:e?time[ -]?out|e?timed[ -]?out|deadline exceeded|no response|"
    r"(?:outcome|status|authorization) (?:is |was )?(?:unknown|undetermined|unconfirmed)|"
    r"(?:outcome|status) (?:could not|cannot) be determined|unknown (?:outcome|status)|"
    r"tiempo de espera agotado|sin respuesta|(?:resultado|estado) (?:es |es aún )?desconocido)\b",
    re.IGNORECASE,
)

# (dialect, normalized code) -> error_class.
CODE_TABLE = {
    ("iso8583", "01"): "generic_decline",       # refer to card issuer
    ("iso8583", "04"): "fraud_risk",            # pick up card
    ("iso8583", "05"): "generic_decline",       # do not honor
    ("iso8583", "12"): "other",                 # invalid transaction
    ("iso8583", "13"): "other",                 # invalid amount
    ("iso8583", "14"): "invalid_card_info",     # invalid card number
    ("iso8583", "41"): "fraud_risk",            # lost card
    ("iso8583", "43"): "fraud_risk",            # stolen card
    ("iso8583", "51"): "insufficient_funds",
    ("iso8583", "54"): "invalid_card_info",     # expired card
    ("iso8583", "55"): "bank_auth_required",    # incorrect PIN -> re-prompt
    ("iso8583", "57"): "other",                 # txn not permitted to cardholder
    ("iso8583", "59"): "fraud_risk",            # suspected fraud
    ("iso8583", "61"): "insufficient_funds",    # exceeds withdrawal limit
    ("iso8583", "62"): "other",                 # restricted card
    ("iso8583", "65"): "bank_auth_required",    # soft decline, SCA required
    ("iso8583", "82"): "invalid_card_info",     # CVV failure
    ("iso8583", "91"): "other",                 # issuer unavailable
    ("iso8583", "96"): "other",                 # system malfunction

    ("stripe_like", "insufficient_funds"): "insufficient_funds",
    ("stripe_like", "do_not_honor"): "generic_decline",
    ("stripe_like", "generic_decline"): "generic_decline",
    ("stripe_like", "lost_card"): "fraud_risk",
    ("stripe_like", "stolen_card"): "fraud_risk",
    ("stripe_like", "pickup_card"): "fraud_risk",
    ("stripe_like", "fraudulent"): "fraud_risk",
    ("stripe_like", "merchant_blacklist"): "fraud_risk",
    ("stripe_like", "expired_card"): "invalid_card_info",
    ("stripe_like", "incorrect_cvc"): "invalid_card_info",
    ("stripe_like", "incorrect_number"): "invalid_card_info",
    ("stripe_like", "invalid_expiry_year"): "invalid_card_info",
    ("stripe_like", "authentication_required"): "bank_auth_required",
    ("stripe_like", "processing_error"): "other",
    ("stripe_like", "issuer_not_available"): "other",
    ("stripe_like", "try_again_later"): "other",

    ("adyen_like", "refused"): "generic_decline",
    ("adyen_like", "referral"): "generic_decline",
    ("adyen_like", "not enough balance"): "insufficient_funds",
    ("adyen_like", "withdrawal amount exceeded"): "insufficient_funds",
    ("adyen_like", "fraud"): "fraud_risk",
    ("adyen_like", "fraud-cancelled"): "fraud_risk",
    ("adyen_like", "authentication required"): "bank_auth_required",
    ("adyen_like", "3d not authenticated"): "bank_auth_required",
    ("adyen_like", "expired card"): "invalid_card_info",
    ("adyen_like", "invalid card number"): "invalid_card_info",
    ("adyen_like", "cvc declined"): "invalid_card_info",
    ("adyen_like", "blocked card"): "invalid_card_info",
    ("adyen_like", "restricted card"): "invalid_card_info",
    ("adyen_like", "acquirer error"): "other",
    ("adyen_like", "issuer unavailable"): "other",
    ("adyen_like", "transaction not permitted"): "other",
}

# psp-d has no codes at all, only prose. Pin exact strings.
MESSAGE_TABLE = {
    ("free_text", "insufficient funds"): "insufficient_funds",
    ("free_text", "do not honor"): "generic_decline",
    ("free_text", "do not honour"): "generic_decline",
    ("free_text", "card expired"): "invalid_card_info",
    ("free_text", "suspected fraud"): "fraud_risk",
    ("free_text", "authentication required"): "bank_auth_required",
    ("free_text", "issuer unavailable"): "other",
}

# The prompt describes each class by what the retry policy DOES with it. A model
# asked to match strings will call 'card blocked by issuer' a fraud signal; a
# model asked which downstream action is correct will notice that retrying is
# futile either way and that the customer needs a different card.
SYSTEM_PROMPT = (
    "You classify payment decline reasons for a routing engine. Pick exactly one "
    "class from the allowed enum. Choose by what the retry policy should DO next, "
    "not by which words look similar.\n"
    "- insufficient_funds: the account simply lacks money or hit a spend limit right now. "
    "The card is fine. Policy: retry the SAME provider later (next billing window); this "
    "has the highest recovery rate of any decline.\n"
    "- bank_auth_required: the issuer wants a step-up authentication (3DS, SCA soft decline, "
    "PIN re-entry). Policy: prompt the customer to authenticate, or reschedule to a channel "
    "where a customer is present. A blind retry cannot succeed.\n"
    "- invalid_card_info: the credentials themselves are wrong, dead, or unusable (expired, "
    "wrong number, bad CVC, card blocked/restricted by the issuer). Policy: STOP retrying and "
    "ask the customer for a different card. Retrying the same credentials never works.\n"
    "- fraud_risk: the issuer or network signalled fraud, theft, loss, or a pick-up-card "
    "instruction. Policy: HARD STOP the whole retry chain permanently. Choose this only on a "
    "real fraud/theft signal, because it is the most destructive outcome.\n"
    "- generic_decline: the issuer refused without saying why ('do not honor', 'refused', "
    "'declined'). Use only when the issuer explicitly refused the payment.\n"
    "- other: a confirmed processing failure (system unavailable, malformed request, "
    "transaction type not permitted).\n"
    "Set confidence below 0.6 when the text does not clearly identify one class or "
    "the authorization outcome is unknown. "
    "Never invent a class outside the enum."
)

_CACHE = {}

# Per-instance limit on uncached synthetic classification requests.
LLM_MAX_PER_WINDOW = 30
LLM_WINDOW_SECONDS = 60.0
_llm_window_start = 0.0
_llm_window_calls = 0


def _llm_budget_ok() -> bool:
    global _llm_window_start, _llm_window_calls
    now = time.monotonic()
    if now - _llm_window_start >= LLM_WINDOW_SECONDS:
        _llm_window_start, _llm_window_calls = now, 0
    if _llm_window_calls >= LLM_MAX_PER_WINDOW:
        return False
    _llm_window_calls += 1
    return True


@dataclass(frozen=True)
class Normalized:
    error_class: str
    confidence: float
    source: str          # "table" | "llm" | "fallback"
    provider: str | None
    reasoning: str

    def to_dict(self) -> dict:
        return asdict(self)


def _fallback(reason: str) -> Normalized:
    return Normalized(UNCLASSIFIED, 0.0, "fallback", None, reason)


def _key(raw: str) -> str:
    return " ".join(str(raw).strip().lower().split())


def _post_json(url: str, payload: dict, headers: dict) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode())


def _env(*names):
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return None


def _user_prompt(psp, dialect, raw_code, raw_message):
    return (
        f"provider: {psp} (decline dialect: {dialect})\n"
        f"raw_code: {raw_code or '(none)'}\n"
        f"raw_message: {raw_message or '(none)'}"
    )


def _gemini(key, prompt):
    schema = {
        "type": "OBJECT",
        "properties": {
            "error_class": {"type": "STRING", "enum": list(CLASSIFIED_ERROR_CLASSES)},
            "confidence": {"type": "NUMBER"},
            "reasoning": {"type": "STRING"},
        },
        "required": ["error_class", "confidence", "reasoning"],
    }
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    for model in GEMINI_MODELS:
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
               f"{model}:generateContent")
        try:
            data = _post_json(url, payload, {"x-goog-api-key": key})
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text), f"gemini:{model}"
        except (urllib.error.URLError, KeyError, IndexError, TypeError, ValueError, TimeoutError):
            continue
    return None, None


def _mistral(key, prompt):
    payload = {
        "model": MISTRAL_MODEL,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system",
             "content": SYSTEM_PROMPT + "\nAllowed error_class values: "
             + ", ".join(CLASSIFIED_ERROR_CLASSES)
             + '. Reply as JSON: {"error_class": ..., "confidence": ..., "reasoning": ...}'},
            {"role": "user", "content": prompt},
        ],
    }
    try:
        data = _post_json("https://api.mistral.ai/v1/chat/completions", payload,
                          {"Authorization": f"Bearer {key}"})
        return json.loads(data["choices"][0]["message"]["content"]), f"mistral:{MISTRAL_MODEL}"
    except (urllib.error.URLError, KeyError, IndexError, TypeError, ValueError, TimeoutError):
        return None, None


def _classify_with_llm(psp, dialect, raw_code, raw_message) -> Normalized:
    gemini_key = _env("GEMINI_KEY", "VITE_GEMINI_KEY")
    mistral_key = _env("MISTRAL_KEY", "VITE_MISTRAL_KEY")
    if not gemini_key and not mistral_key:
        return _fallback("No table entry and no LLM key configured.")
    if not _llm_budget_ok():
        return _fallback(f"LLM rate cap reached ({LLM_MAX_PER_WINDOW}/min per instance).")

    prompt = _user_prompt(psp, dialect, raw_code, raw_message)
    out, provider = (_gemini(gemini_key, prompt) if gemini_key else (None, None))
    if out is None and mistral_key:
        out, provider = _mistral(mistral_key, prompt)
    if out is None:
        return _fallback("Every configured LLM provider failed or timed out.")
    if not isinstance(out, dict):
        return _fallback("The LLM response was not a JSON object.")

    cls, confidence, reasoning = out.get("error_class"), out.get("confidence"), out.get("reasoning")
    if cls not in CLASSIFIED_ERROR_CLASSES:
        return _fallback("The LLM returned an invalid error class.")
    if (isinstance(confidence, bool) or not isinstance(confidence, (int, float))
            or not 0 <= confidence <= 1):
        return _fallback("The LLM returned confidence outside the valid numeric range.")
    if confidence < MIN_CONFIDENCE:
        return _fallback("The LLM classification did not meet the confidence threshold.")
    if not isinstance(reasoning, str):
        return _fallback("The LLM returned invalid reasoning.")
    return Normalized(cls, float(confidence), "llm", provider, reasoning[:400])


def normalize(psp: str, raw_code: str = None, raw_message: str = None, *,
              allow_synthetic_llm: bool = False) -> Normalized:
    """Classify locally by default, optionally sending a pinned synthetic example."""
    synthetic_input = (psp, raw_code, raw_message)
    if any(value is not None and not isinstance(value, str) for value in synthetic_input):
        raise ValueError("psp, raw_code and raw_message must be strings.")
    if any(value and len(value) > MAX_INPUT_CHARS for value in synthetic_input):
        return _fallback("The PSP input exceeds the local classification limit.")
    dialect = PSP_DIALECT.get(psp, DEFAULT_DIALECT)
    code = _key(raw_code) if raw_code else ""
    message = _key(raw_message) if raw_message else ""
    hit = (CODE_TABLE.get((dialect, code)) or MESSAGE_TABLE.get((dialect, message))
           or CODE_TABLE.get((dialect, message)))
    if hit not in ("fraud_risk", "invalid_card_info") and any(
        _UNKNOWN_OUTCOME.search(value.replace("_", " ")) for value in (code, message)
    ):
        return _fallback("The authorization outcome is unknown. Check status with the original PSP.")
    if hit:
        return Normalized(hit, 1.0, "table", None, f"Deterministic match in the {dialect} decline table.")
    if not code and not message:
        return _fallback("No raw code or message supplied.")
    if allow_synthetic_llm is not True or synthetic_input not in _SYNTHETIC_INPUTS:
        return _fallback("No deterministic match. External classification is limited to approved synthetic examples.")

    if synthetic_input not in _CACHE:
        result = _classify_with_llm(psp, dialect, raw_code, raw_message)
        # Only allowlisted inputs and successful responses are retained.
        if result.source == "llm":
            _CACHE[synthetic_input] = result
        return result
    return _CACHE[synthetic_input]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--psp", required=True, help="psp-a | psp-b | psp-c | psp-d")
    ap.add_argument("--code")
    ap.add_argument("--message")
    ap.add_argument("--synthetic-llm", action="store_true",
                    help="allow external classification for an exact bundled synthetic example")
    a = ap.parse_args()
    print(json.dumps(normalize(a.psp, a.code, a.message,
                               allow_synthetic_llm=a.synthetic_llm).to_dict(), indent=2))


if __name__ == "__main__":
    main()
