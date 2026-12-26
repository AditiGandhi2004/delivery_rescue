from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytz

from app.config import SETTINGS
from app.safety import (
    enforce_no_promise_output,
    has_promise_demand,
    is_stop_opt_out,
    mask_pii,
)

IST = pytz.timezone("Asia/Kolkata")

DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")
HINGLISH_MARKERS = re.compile(r"\b(kal|aaj|subah|shaam|nahi|hai|karo|bhai|mera|pata|galat|bhej|chahiye|dijiye)\b", re.I)

ABUSE_RE = re.compile(r"\b(idiot|stupid|scam|fraud|cheater|bastard|shut up|bakwas|bekar)\b", re.I)
OFF_TOPIC_RE = re.compile(r"\b(cricket|ipl|match score|weather|joke|movie|iphone price)\b", re.I)
YES_RE = re.compile(r"^\s*(yes|yep|yeah|ok|okay|confirm|confirmed|haan|ha|ji|theek hai|sahi hai|ஆம்|சரி|हाँ|ठीक है)\b", re.I)
NO_RE = re.compile(r"^\s*(no|nope|nah|cancel|wrong|nahi|mat karo|இல்லை|नहीं)\b", re.I)
RTO_RE = re.compile(r"\b(cancel|return|rto|don't want|dont want|nahi chahiye|vendam|रद्द|வேண்டாம்)\b", re.I)
PREPAID_RE = re.compile(r"\b(prepaid|upi|pay online|payment link|gpay|phonepe|paytm)\b", re.I)
ADDR_HINT_RE = re.compile(r"\b(address|flat|house|door|street|road|lane|apt|apartments?|building|landmark|near|pincode|pin|pata|mukavari|पता|முகவரி)\b", re.I)
REATTEMPT_RE = re.compile(r"\b(deliver|reattempt|re-attempt|tomorrow|today|day after|morning|afternoon|evening|kal|aaj|parso|subah|dopahar|shaam|naalai|kaalai|कल|आज|நாளை)\b", re.I)

PINCODE_RE = re.compile(r"\b(\d{6})\b")
PREFIX_CLEAN_RE = re.compile(r"^(?:house\s*no\.?\s*is\s*missing\.?\s*)?(?:full\s+address\s*:?\s*)", re.I)


def get_allowed_reattempt_dates_ist(base_dt: Optional[date] = None) -> List[str]:
    today_ist = base_dt or datetime.now(IST).date()
    dates = []
    for offset in range(0, 4):
        d = today_ist + timedelta(days=offset)
        if d.weekday() != 6:  # Exclude Sunday
            dates.append(d.isoformat())
    return dates


def compute_ist_reattempt_date(day_offset: int, base_dt: Optional[date] = None) -> Tuple[str, bool]:
    today_ist = base_dt or datetime.now(IST).date()
    clamped = max(0, min(3, int(day_offset)))
    target = today_ist + timedelta(days=clamped)
    shifted_sunday = False
    if target.weekday() == 6:  # Sunday -> shift to nearest valid non-Sunday
        shifted_sunday = True
        if clamped < 3:
            target = target + timedelta(days=1)
        else:
            target = target - timedelta(days=1)
    return target.isoformat(), shifted_sunday


def detect_language(text: str, default: str = "en") -> str:
    if not text:
        return default
    if TAMIL_RE.search(text):
        return "ta"
    if DEVANAGARI_RE.search(text):
        return "hi"
    if HINGLISH_MARKERS.search(text):
        return "hinglish"
    return default if default in ("en", "hinglish", "hi", "ta") else "en"


def parse_address_fields(text: str) -> Dict[str, Any]:
    cleaned = PREFIX_CLEAN_RE.sub("", (text or "").replace("।", ", ").strip())
    pin_match = PINCODE_RE.search(cleaned)
    pincode = pin_match.group(1) if pin_match else None

    # Remove trailing bare pincode / "pin(code) XXXXXX" for completeness check
    without_pin = re.sub(r"(?:pincode|pin)?\s*[:\-]?\s*\b\d{5,6}\b\s*(?:hai|is)?\s*$", "", cleaned, flags=re.I).strip(" ,.-")
    # Strip polite filler words to detect pincode-only replies like "Sorry, 411021 hai"
    stripped_filler = re.sub(r"\b(sorry|my|pincode|pin|is|hai|sir|please|update|it)\b", "", without_pin, flags=re.I).strip(" ,.-")
    is_pincode_only = len(stripped_filler) < 5

    line1 = ""
    landmark = ""
    if not is_pincode_only and "," in without_pin:
        head, tail = without_pin.rsplit(",", 1)  # Split on LAST comma for multi-comma addresses
        line1 = head.strip()
        landmark = tail.strip()
    elif not is_pincode_only:
        line1 = without_pin

    return {
        "pincode": pincode,
        "line1": line1,
        "landmark": landmark,
        "is_pincode_only": is_pincode_only,
        "complete": bool(pincode and not is_pincode_only and len(line1) >= 4),
    }


OPENERS: Dict[str, Dict[str, str]] = {
    "CUSTOMER_NOT_REACHABLE": {
        "en": "Hi! This is {brand} via Dellivery. We couldn't reach you for order {awb} (₹{amount}). Reply with a preferred date & slot (morning/afternoon/evening), or STOP to opt out.",
        "hinglish": "Namaste! {brand} (Dellivery) se order {awb} (₹{amount}) ke liye call nahi lag paya. Apna preferred date/slot batayein, ya STOP likhein.",
        "hi": "नमस्ते! {brand} (Dellivery) से ऑर्डर {awb} (₹{amount}) के लिए संपर्क नहीं हो पाया। कृपया पसंदीदा तारीख और समय बताएं, या STOP लिखें।",
        "ta": "வணக்கம்! {brand} (Dellivery) ஆர்டர் {awb} (₹{amount}) தொடர்பு கொள்ள முடியவில்லை. விருப்ப தேதி/நேரத்தை தெரிவிக்கவும் அல்லது STOP என அனுப்பவும்.",
    },
    "ADDRESS_ISSUE": {
        "en": "Hi! This is {brand} via Dellivery. Our courier couldn't locate your address for order {awb} (₹{amount}). Please share house/flat no., landmark, and 6-digit pincode. Reply STOP to opt out.",
        "hinglish": "Namaste! {brand} (Dellivery) order {awb} (₹{amount}) ka address locate nahi hua. House/flat no., landmark aur 6-digit pincode bhejein.",
        "hi": "नमस्ते! {brand} (Dellivery) ऑर्डर {awb} (₹{amount}) का पता नहीं मिल सका। कृपया मकान नंबर, लैंडमार्क और 6 अंकों का पिनकोड भेजें।",
        "ta": "வணக்கம்! {brand} (Dellivery) ஆர்டர் {awb} (₹{amount}) முகவரி கிடைக்கவில்லை. வீட்டு எண், அடையாளம் மற்றும் 6 இலக்க பின்கோடு அனுப்பவும்.",
    },
    "FUTURE_DELIVERY_REQUESTED": {
        "en": "Hi! Order {awb} from {brand} is on hold as requested. Which date within the next 3 days (non-Sunday) and slot works for you?",
        "hinglish": "Namaste! {brand} order {awb} hold par hai. Agle 3 din (Sunday chhodkar) mein kaunsi date aur slot theek rahega?",
        "hi": "नमस्ते! {brand} ऑर्डर {awb} होल्ड पर है। अगले 3 दिनों में (रविवार छोड़कर) कौनसी तारीख और समय ठीक रहेगा?",
        "ta": "வணக்கம்! {brand} ஆர்டர் {awb} நிறுத்தப்பட்டுள்ளது. அடுத்த 3 நாட்களில் (ஞாயிறு தவிர) எந்த தேதி/நேரம் வசதியானது?",
    },
    "CUSTOMER_REFUSED": {
        "en": "Hi! Order {awb} from {brand} was marked refused. Reply if you'd like to re-attempt delivery, switch to prepaid, or confirm RTO.",
        "hinglish": "Namaste! {brand} order {awb} refused mark hua hai. Re-attempt, prepaid link ya RTO confirm karne ke liye reply karein.",
        "hi": "नमस्ते! {brand} ऑर्डर {awb} अस्वीकार किया गया था। री-अटेम्प्ट, प्रीपेड या RTO के लिए उत्तर दें।",
        "ta": "வணக்கம்! {brand} ஆர்டர் {awb} நிராகரிக்கப்பட்டது. மறுமுயற்சி, ப்ரீபெய்ட் அல்லது RTO உறுதிப்படுத்த பதிலளிக்கவும்.",
    },
    "COD_NOT_READY": {
        "en": "Hi! Order {awb} from {brand} (COD ₹{amount}) was paused. Would you like a prepaid link or a delivery re-attempt?",
        "hinglish": "Namaste! {brand} order {awb} (COD ₹{amount}) pause hua hai. Prepaid link bhejein ya re-attempt schedule karein?",
        "hi": "नमस्ते! {brand} ऑर्डर {awb} (COD ₹{amount}) रोका गया है। प्रीपेड लिंक चाहिए या री-अटेम्प्ट?",
        "ta": "வணக்கம்! {brand} ஆர்டர் {awb} (COD ₹{amount}) நிறுத்தப்பட்டுள்ளது. ப்ரீபெய்ட் இணைப்பு வேண்டுமா அல்லது மறுமுயற்சியா?",
    },
}


def build_opener(brand: str, awb: str, reason_code: str, amount_inr: float, language: str = "en") -> str:
    rc = (reason_code or "CUSTOMER_NOT_REACHABLE").upper()
    lang_map = OPENERS.get(rc, OPENERS["CUSTOMER_NOT_REACHABLE"])
    lang = language if language in lang_map else "en"
    return lang_map[lang].format(brand=brand, awb=awb, amount=int(round(amount_inr)))


def infer_slot(text: str) -> str:
    t = (text or "").lower()
    if any(w in t for w in ("morning", "subah", "kaalai", "am", "सुबह", "காலை")):
        return "morning"
    if any(w in t for w in ("evening", "shaam", "maalai", "pm", "शाम", "மாலை")):
        return "evening"
    return "afternoon"


def infer_day_offset(text: str) -> int:
    t = (text or "").lower()
    if any(w in t for w in ("today", "aaj", "inru", "आज", "இன்று")):
        return 0
    if any(w in t for w in ("day after", "parso", "2 day")):
        return 2
    if any(w in t for w in ("3 day", "after 3")):
        return 3
    return 1


def classify_deterministic(text: str, default_lang: str = "en") -> Dict[str, Any]:
    lang = detect_language(text, default_lang)
    if is_stop_opt_out(text):
        return {"intent": "opt_out", "language": lang, "day_offset": None, "slot": None, "has_address_details": False}
    if ABUSE_RE.search(text or ""):
        return {"intent": "abuse", "language": lang, "day_offset": None, "slot": None, "has_address_details": False}
    if has_promise_demand(text):
        return {"intent": "promise_demand", "language": lang, "day_offset": None, "slot": None, "has_address_details": False}
    if OFF_TOPIC_RE.search(text or ""):
        return {"intent": "off_topic", "language": lang, "day_offset": None, "slot": None, "has_address_details": False}
    if YES_RE.match(text or ""):
        return {"intent": "confirm_yes", "language": lang, "day_offset": None, "slot": None, "has_address_details": False}
    if NO_RE.match(text or "") and not RTO_RE.search(text or ""):
        return {"intent": "confirm_no", "language": lang, "day_offset": None, "slot": None, "has_address_details": False}
    if RTO_RE.search(text or ""):
        return {"intent": "rto", "language": lang, "day_offset": None, "slot": None, "has_address_details": False}
    if PREPAID_RE.search(text or ""):
        return {"intent": "payment_mode", "language": lang, "day_offset": None, "slot": None, "has_address_details": False}
    addr = parse_address_fields(text)
    if ADDR_HINT_RE.search(text or "") or addr["pincode"]:
        return {
            "intent": "address_update",
            "language": lang,
            "day_offset": None,
            "slot": None,
            "has_address_details": addr["complete"],
            "address": addr,
        }
    if REATTEMPT_RE.search(text or ""):
        return {
            "intent": "reattempt",
            "language": lang,
            "day_offset": infer_day_offset(text),
            "slot": infer_slot(text),
            "has_address_details": False,
        }
    return {"intent": "clarify", "language": lang, "day_offset": None, "slot": None, "has_address_details": False}


async def classify_hybrid(
    raw_text: str,
    known_entities: Optional[Dict[str, str]] = None,
    default_lang: str = "en",
    use_llm: bool = True,
) -> Tuple[Dict[str, Any], int, int, float]:
    masked = mask_pii(raw_text, known_entities)
    fallback = classify_deterministic(raw_text, default_lang)

    # Hard safety intercepts always run deterministically before LLM
    if fallback["intent"] in ("opt_out", "abuse", "promise_demand", "confirm_yes", "confirm_no"):
        return fallback, 0, 0, 0.0

    if not use_llm or not SETTINGS.llm_api_key:
        return fallback, 0, 0, 0.0

    prompt = (
        "Classify this masked Indian COD courier NDR customer message into strict JSON with keys: "
        "intent (reattempt|address_update|payment_mode|rto|off_topic|clarify), "
        "language (en|hinglish|hi|ta), day_offset (0-3 or null), slot (morning|afternoon|evening or null), "
        "has_address_details (boolean). Message: " + masked
    )
    try:
        async with httpx.AsyncClient(timeout=SETTINGS.llm_timeout_sec) as client:
            resp = await client.post(
                f"{SETTINGS.llm_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {SETTINGS.llm_api_key}", "Content-Type": "application/json"},
                json={
                    "model": SETTINGS.llm_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.0,
                },
            )
            if resp.status_code != 200:
                return fallback, 0, 0, 0.0
            body = resp.json()
            usage = body.get("usage", {})
            in_tok = int(usage.get("prompt_tokens", 0))
            out_tok = int(usage.get("completion_tokens", 0))
            cost = (
                (in_tok / 1000.0) * SETTINGS.llm_cost_inr_per_1k_input
                + (out_tok / 1000.0) * SETTINGS.llm_cost_inr_per_1k_output
            )
            parsed = json.loads(body["choices"][0]["message"]["content"])
            if "intent" not in parsed:
                return fallback, in_tok, out_tok, cost
            parsed.setdefault("language", fallback["language"])
            parsed.setdefault("address", parse_address_fields(raw_text))
            return parsed, in_tok, out_tok, cost
    except Exception:
        return fallback, 0, 0, 0.0


def safe_reply(text: str, language: str = "en") -> str:
    return enforce_no_promise_output(text, language)
