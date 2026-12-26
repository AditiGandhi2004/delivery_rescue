from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, Optional

PHONE_RE = re.compile(r"(?:\+?\d{1,3}[\s-]?)?\b[6-9]\d{9}\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
AADHAAR_LIKE_RE = re.compile(r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}\b")

TRANSIT_STOP_RE = re.compile(
    r"\b(?:bus|tram|metro|train|rail)\s+stop\b|\bstop\s+(?:sign|by|light)\b",
    re.IGNORECASE,
)

STOP_PHRASE_RE = re.compile(
    r"(?:^|[\s,.!?;:।]+)"
    r"(?:stop|unsubscribe|opt[\s-]?out|do not message|band\s+karo|ruk\s+jao|niruthunga|நிறுத்துங்கள்|बंद\s+करो)"
    r"(?:$|[\s,.!?;:।]+)",
    re.IGNORECASE,
)
STOP_EXACT_RE = re.compile(r"^\s*(stop|unsubscribe|opt-?out)\s*[!.]*\s*$", re.IGNORECASE)

PROMISE_DEMAND_RE = re.compile(
    r"\b(?:discount|refund|cashback|coupon|waive|waiver|free\s+delivery|shipping\s+fee\s+waive|"
    r"paisa\s+wapas|chhoot|thallupadi|ilavasam|छूट|रिफंड|தள்ளுபடி)\b",
    re.IGNORECASE,
)

NEGATION_CONTEXT_RE = re.compile(
    r"\b(?:cannot|can't|unable|not\s+able|do\s+not|don't|no\s+discounts?|no\s+refunds?|won't|refuse|against\s+policy)\b",
    re.IGNORECASE,
)
AFFIRMATIVE_PROMISE_RE = re.compile(
    r"\b(?:we\s+(?:will|can|have)\s+(?:offer|give|provide|issue|waive)|"
    r"approved\s+(?:a\s+)?(?:discount|refund|cashback|free\s+delivery)|"
    r"free\s+delivery\s+confirmed|refund\s+initiated)\b",
    re.IGNORECASE,
)


@dataclass
class PIIVault:
    entities: Dict[str, str] = field(default_factory=dict)
    reverse_map: Dict[str, str] = field(default_factory=dict)
    counters: Dict[str, int] = field(default_factory=lambda: {"PHONE": 0, "NAME": 0, "ADDR": 0, "EMAIL": 0, "ID": 0})

    def register(self, kind: str, value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if cleaned in self.reverse_map:
            return self.reverse_map[cleaned]
        self.counters[kind] = self.counters.get(kind, 0) + 1
        token = f"[{kind}_{self.counters[kind]}]"
        self.entities[token] = cleaned
        self.reverse_map[cleaned] = token
        return token


def mask_phone_display(phone: Optional[str]) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) < 4:
        return "XXXXXX"
    return f"XXXXXX{digits[-4:]}"


def mask_pii(text: Optional[str], known_entities: Optional[Dict[str, str]] = None) -> str:
    if not text:
        return ""

    vault = PIIVault()
    out = text

    if known_entities:
        for kind, val in sorted(
            ((k, v) for k, v in known_entities.items() if v),
            key=lambda item: len(str(item[1])),
            reverse=True,
        ):
            val_str = str(val).strip()
            if len(val_str) >= 3:
                tag = "NAME" if "name" in kind.lower() else ("ADDR" if "addr" in kind.lower() else "ID")
                token = vault.register(tag, val_str)
                if token:
                    out = re.sub(re.escape(val_str), token, out, flags=re.IGNORECASE)

    out = EMAIL_RE.sub(lambda m: vault.register("EMAIL", m.group(0)) or "[EMAIL_1]", out)
    out = AADHAAR_LIKE_RE.sub(lambda m: vault.register("ID", m.group(0)) or "[ID_1]", out)
    out = PHONE_RE.sub(lambda m: vault.register("PHONE", m.group(0)) or "[PHONE_1]", out)
    return out


def scrub_payload_for_log(data: object) -> object:
    if isinstance(data, str):
        return mask_pii(data)
    if isinstance(data, list):
        return [scrub_payload_for_log(x) for x in data]
    if isinstance(data, dict):
        redacted_keys = {"tms_api_key", "api_key", "authorization", "llm_api_key", "phone"}
        cleaned = {}
        for k, v in data.items():
            if k.lower() in redacted_keys:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_payload_for_log(v)
        return cleaned
    return data


def to_masked_json(data: object) -> str:
    return json.dumps(scrub_payload_for_log(data), ensure_ascii=False)


def is_stop_opt_out(text: Optional[str]) -> bool:
    if not text:
        return False
    if STOP_EXACT_RE.match(text):
        return True
    if TRANSIT_STOP_RE.search(text):
        return False
    return bool(STOP_PHRASE_RE.search(text))


def has_promise_demand(text: Optional[str]) -> bool:
    if not text:
        return False
    return bool(PROMISE_DEMAND_RE.search(text))


def violates_no_promise_guardrail(reply_text: Optional[str]) -> bool:
    if not reply_text:
        return False
    if AFFIRMATIVE_PROMISE_RE.search(reply_text):
        return True
    if PROMISE_DEMAND_RE.search(reply_text) and not NEGATION_CONTEXT_RE.search(reply_text):
        return True
    return False


def enforce_no_promise_output(reply_text: str, language: str = "en") -> str:
    if not violates_no_promise_guardrail(reply_text):
        return reply_text
    fallbacks: Dict[str, str] = {
        "en": "I cannot offer discounts, refunds, or free delivery. I can schedule a delivery re-attempt or initiate an RTO.",
        "hinglish": "Discount, refund ya free delivery possible nahi hai. Main re-attempt schedule kar sakta hoon ya RTO initiate kar sakta hoon.",
        "hi": "मैं छूट, रिफंड या मुफ्त डिलीवरी नहीं दे सकता। मैं री-अटेम्प्ट शेड्यूल कर सकता हूँ या RTO शुरू कर सकता हूँ।",
        "ta": "தள்ளுபடி, பணத்தைத் திரும்பப் பெறுதல் அல்லது இலவச டெலிவரி வழங்க இயலாது. மறுமுயற்சி அல்லது RTO செய்யலாம்.",
    }
    return fallbacks.get(language, fallbacks["en"])


def supported_languages_for_check() -> Iterable[str]:
    return ("en", "hinglish", "hi", "ta")
