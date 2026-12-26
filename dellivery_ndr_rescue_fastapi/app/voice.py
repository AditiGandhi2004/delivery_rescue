from __future__ import annotations

import os
import uuid
from typing import Any, Dict, Optional

import httpx


def get_voice_provider() -> str:
    return os.getenv("VOICE_PROVIDER", "mock").strip().lower()


def get_voice_public_base_url() -> str:
    return os.getenv("VOICE_PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")


def build_call_script(awb: str, reason_code: str, cod_amount_inr: float) -> str:
    cod_part = f" with cash on delivery of rupees {int(cod_amount_inr)}" if cod_amount_inr > 0 else ""
    return (
        f"Hello, this is an automated delivery update from Dellivery regarding order {awb}{cod_part}. "
        f"Your last attempt was marked {reason_code.replace('_', ' ').lower()}. "
        "Press 1 to confirm re-attempt tomorrow afternoon. "
        "Press 2 to request an address update message. "
        "Press 9 to opt out of future delivery calls and messages."
    )


def build_twiml_gather(script: str, action_url: str) -> str:
    safe_script = (
        script.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        f'<Gather numDigits="1" action="{action_url}" method="POST" timeout="8">'
        f"<Say>{safe_script}</Say>"
        "</Gather>"
        "<Say>We did not receive your input. We will send you a message instead. Goodbye.</Say>"
        "</Response>"
    )


def build_twiml_say(message: str) -> str:
    safe_msg = (
        message.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Say>{safe_msg}</Say></Response>"
    )


async def place_outbound_call(
    to_phone: Optional[str],
    conversation_id: str,
    awb: str,
    reason_code: str,
    cod_amount_inr: float,
    mock_outcome: Optional[str] = None,
) -> Dict[str, Any]:
    provider = get_voice_provider()
    script = build_call_script(awb, reason_code, cod_amount_inr)

    if provider == "mock":
        sid = f"mock_{uuid.uuid4().hex[:10]}"
        outcome = (mock_outcome or "reschedule").strip().lower()
        status_map = {
            "reschedule": ("completed", "1", 24),
            "address": ("completed", "2", 20),
            "opt_out": ("completed", "9", 14),
            "no_answer": ("no_answer", None, 0),
        }
        status, digit, duration = status_map.get(outcome, ("completed", "1", 22))
        return {
            "provider": "mock",
            "provider_call_sid": sid,
            "status": status,
            "dtmf_digit": digit,
            "duration_sec": duration,
            "script": script,
        }

    if provider == "twilio":
        sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
        token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
        from_number = os.getenv("TWILIO_FROM_NUMBER", "").strip()
        if not (sid and token and from_number and to_phone):
            raise RuntimeError(
                "Twilio requires TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER, and a destination phone number."
            )
        webhook_url = f"{get_voice_public_base_url()}/api/voice/webhook?conversation_id={conversation_id}"
        url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                url,
                auth=(sid, token),
                data={
                    "To": to_phone,
                    "From": from_number,
                    "Url": webhook_url,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            return {
                "provider": "twilio",
                "provider_call_sid": data.get("sid"),
                "status": data.get("status", "initiated"),
                "dtmf_digit": None,
                "duration_sec": 0,
                "script": script,
            }

    raise RuntimeError(f"Unsupported VOICE_PROVIDER: {provider}")
