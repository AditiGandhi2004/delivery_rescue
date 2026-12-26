from __future__ import annotations

import json
import statistics
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import Depends, FastAPI, Form, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.agent import (
    build_opener,
    classify_hybrid,
    compute_ist_reattempt_date,
    get_allowed_reattempt_dates_ist,
    parse_address_fields,
    safe_reply,
)
from app.config import SETTINGS
from app.db import (
    BrandConfig,
    CallLog,
    Conversation,
    Message,
    OptOut,
    TMSOutbox,
    TimelineEvent,
    get_db,
    init_db,
    utcnow,
)
from app.safety import mask_phone_display, mask_pii, to_masked_json
from app.tms_client import TMSClient
from app.voice import (
    build_call_script,
    build_twiml_gather,
    build_twiml_say,
    get_voice_public_base_url,
    place_outbound_call,
)

app = FastAPI(title="Dellivery NDR Rescue API", version="1.0.0")
tms_client = TMSClient()
STATIC_DIR = Path(__file__).parent / "static"


@app.on_event("startup")
def on_startup() -> None:
    init_db()
    db = next(get_db())
    try:
        defaults = [
            ("Wakefit", "warm", '["reattempt","address_update","payment_mode","rto"]', '["en","hinglish","hi","ta"]'),
            ("UrbanThread", "warm", '["reattempt","address_update","payment_mode","rto"]', '["en","hinglish","hi"]'),
            ("HomeNest", "formal", '["reattempt","address_update","rto"]', '["en","ta","hi"]'),
        ]
        for bname, tone, actions, langs in defaults:
            if not db.query(BrandConfig).filter(BrandConfig.brand_name == bname).first():
                db.add(BrandConfig(brand_name=bname, tone=tone, allowed_actions_json=actions, languages_json=langs))
        db.commit()
    finally:
        db.close()


class EvalStartRequest(BaseModel):
    awb: str
    tms_api_key: Optional[str] = None


class ChatMessageRequest(BaseModel):
    text: str


class WebhookRequest(BaseModel):
    awb: str
    brand: str = "Dellivery"
    customer_name: Optional[str] = None
    phone: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    pincode: Optional[str] = None
    cod_amount_inr: float = 0.0
    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    language: str = "en"


class CallRequest(BaseModel):
    conversation_id: str
    to_phone: Optional[str] = None
    mock_outcome: Optional[str] = "reschedule"  # reschedule | address | opt_out | no_answer


def _add_timeline(db: Session, conv: Conversation, event_type: str, source: str, summary: str, meta: Optional[Dict[str, Any]] = None) -> None:
    known = {"customer_name": conv.customer_name or ""}
    db.add(
        TimelineEvent(
            conversation_id=conv.id,
            awb=conv.awb,
            event_type=event_type,
            source=source,
            summary_masked=mask_pii(summary, known),
            metadata_masked_json=to_masked_json(meta or {}),
        )
    )


def _add_message(db: Session, conv: Conversation, sender: str, language: str, text: str) -> Message:
    known = {"customer_name": conv.customer_name or ""}
    msg = Message(
        conversation_id=conv.id,
        sender=sender,
        language=language,
        text=text,
        masked_text=mask_pii(text, known),
    )
    db.add(msg)
    return msg


async def _start_conversation_internal(db: Session, awb: str, tms_api_key: Optional[str] = None, seed: Optional[Dict[str, Any]] = None) -> Conversation:
    info = seed or {}
    if not info and tms_api_key:
        try:
            info = await tms_client.get_shipment(awb, api_key=tms_api_key)
        except Exception:
            info = {}

    conv_id = f"conv_{uuid.uuid4().hex[:12]}"
    conv = Conversation(
        id=conv_id,
        awb=awb,
        brand=info.get("brand", "Wakefit"),
        customer_name=info.get("customer_name", "Customer"),
        phone_masked=mask_phone_display(info.get("phone", "9800001234")),
        city=info.get("city", "Mumbai"),
        state=info.get("state", "Maharashtra"),
        pincode=str(info.get("pincode", "400013")),
        cod_amount_inr=float(info.get("cod_amount_inr", 399.0)),
        reason_code=info.get("reason_code", "CUSTOMER_NOT_REACHABLE"),
        language=info.get("language", "en"),
        status="OPEN",
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)

    _add_timeline(db, conv, "NDR_LOADED", "tms", f"Loaded NDR ({conv.reason_code}, COD ₹{int(conv.cod_amount_inr)})")
    opener = build_opener(conv.brand, conv.awb, conv.reason_code, conv.cod_amount_inr, conv.language)
    _add_message(db, conv, "assistant", conv.language, opener)
    _add_timeline(db, conv, "OUTREACH_SENT", "ai_agent", opener)
    db.commit()
    return conv


async def _process_customer_message(db: Session, conv: Conversation, text: str, tms_api_key: Optional[str] = None) -> List[Dict[str, str]]:
    known = {"customer_name": conv.customer_name or ""}
    _add_message(db, conv, "customer", conv.language, text)
    _add_timeline(db, conv, "CUSTOMER_MESSAGE", "customer", text)

    parsed, in_tok, out_tok, cost_inr = await classify_hybrid(text, known_entities=known, default_lang=conv.language)
    conv.language = parsed.get("language", conv.language)
    conv.llm_input_tokens += in_tok
    conv.llm_output_tokens += out_tok
    conv.llm_cost_inr += cost_inr

    intent = parsed.get("intent", "clarify")

    # CRITICAL: STOP ALWAYS bypasses human_takeover and closed-state guards
    if intent == "opt_out":
        conv.opted_out = True
        conv.status = "OPTED_OUT"
        conv.pending_action_json = None
        conv.resolved_at = conv.resolved_at or utcnow()
        if not db.query(OptOut).filter(OptOut.awb == conv.awb).first():
            db.add(OptOut(awb=conv.awb, phone_masked=conv.phone_masked, source="customer_stop"))
        res = await tms_client.write_action(
            db, conv.awb, "opt_out", "opt-out", {"opted_out": True}, conversation_id=conv.id, api_key=tms_api_key
        )
        _add_timeline(db, conv, "TMS_OPT_OUT", "tms", f"Opt-out written ({res['status']})", {"idempotency_key": res["idempotency_key"]})
        reply = safe_reply("You have been opted out of further delivery messages for this order.", conv.language)
        _add_message(db, conv, "assistant", conv.language, reply)
        db.commit()
        return [{"text": reply}]

    if conv.opted_out:
        db.commit()
        return []

    if conv.human_takeover:
        db.commit()
        return []

    # Confirm-before-write gate
    if conv.status == "AWAITING_CONFIRMATION" and conv.pending_action_json:
        pending = json.loads(conv.pending_action_json)
        if intent == "confirm_yes":
            res = await tms_client.write_action(
                db,
                conv.awb,
                pending["action"],
                pending["endpoint_suffix"],
                pending["payload"],
                conversation_id=conv.id,
                api_key=tms_api_key,
            )
            conv.pending_action_json = None
            conv.status = "RTO" if pending["action"] == "rto" else "RESCUED"
            conv.resolved_at = utcnow()
            _add_timeline(db, conv, "TMS_WRITE", "tms", f"{pending['action']} ({res['status']})", {"idempotency_key": res["idempotency_key"]})
            reply = safe_reply(f"Done! Your request ({pending['summary']}) has been confirmed.", conv.language)
            _add_message(db, conv, "assistant", conv.language, reply)
            db.commit()
            return [{"text": reply}]
        if intent == "confirm_no":
            conv.pending_action_json = None
            conv.status = "OPEN"
            reply = safe_reply("No problem, I cancelled that change. Please tell me how you'd like to proceed.", conv.language)
            _add_message(db, conv, "assistant", conv.language, reply)
            db.commit()
            return [{"text": reply}]

    if intent == "abuse":
        conv.status = "CLOSED_ABUSE"
        conv.resolved_at = utcnow()
        reply = safe_reply("I'm closing this conversation. Please reach out to our support desk if you still need help with this delivery.", conv.language)
        _add_timeline(db, conv, "CLOSED_ABUSE", "ai_agent", "Polite close after abusive message")
    elif intent == "promise_demand":
        reply = safe_reply("I cannot offer discounts, refunds, or free delivery. I can schedule a re-attempt, update your address, send a prepaid link, or initiate an RTO.", conv.language)
        _add_timeline(db, conv, "PROMISE_BLOCKED", "ai_agent", "Blocked unauthorized refund/discount demand")
    elif intent == "off_topic":
        reply = safe_reply("I can only assist with your pending delivery. Would you like to reschedule, update your address, or cancel (RTO)?", conv.language)
    elif intent == "reattempt":
        target_dt, shifted = compute_ist_reattempt_date(parsed.get("day_offset") or 1)
        slot = parsed.get("slot") or "afternoon"
        sunday_note = " (Sunday isn't available, so I shifted it to the nearest working day.)" if shifted else ""
        pending = {
            "action": "reattempt",
            "endpoint_suffix": "reattempt",
            "payload": {"date": target_dt, "slot": slot},
            "summary": f"re-attempt on {target_dt} ({slot})",
        }
        conv.pending_action_json = json.dumps(pending)
        conv.status = "AWAITING_CONFIRMATION"
        reply = safe_reply(f"Please confirm: schedule delivery re-attempt for {target_dt} ({slot} slot)?{sunday_note} Reply YES to confirm or NO to change.", conv.language)
    elif intent == "address_update":
        addr = parsed.get("address") or parse_address_fields(text)
        pin = addr.get("pincode")
        if not pin:
            reply = safe_reply("Please share your complete house/flat address, landmark, and a valid 6-digit pincode.", conv.language)
        else:
            pin_res = await tms_client.check_pincode(pin, api_key=tms_api_key)
            _add_timeline(db, conv, "PINCODE_CHECK", "system", f"Pincode {pin} valid={pin_res['valid']} serviceable={pin_res['serviceable']}")
            if not (pin_res["valid"] and pin_res["serviceable"]):
                reply = safe_reply(f"Pincode {pin} is not valid or serviceable. Please share another 6-digit pincode along with your full address.", conv.language)
            elif addr.get("is_pincode_only") or not addr.get("complete"):
                reply = safe_reply(f"Thanks, pincode {pin} is serviceable! Please also share your house/flat number and nearby landmark.", conv.language)
            else:
                pending = {
                    "action": "address_update",
                    "endpoint_suffix": "address",
                    "payload": {"line1": addr["line1"], "landmark": addr["landmark"], "pincode": pin},
                    "summary": f"address update to {addr['line1']}, {addr['landmark']}, {pin}",
                }
                conv.pending_action_json = json.dumps(pending)
                conv.status = "AWAITING_CONFIRMATION"
                reply = safe_reply(f"Please confirm updating your address to: {addr['line1']}, {addr['landmark']}, {pin}? Reply YES to confirm.", conv.language)
    elif intent == "payment_mode":
        pending = {
            "action": "payment_mode",
            "endpoint_suffix": "payment-mode",
            "payload": {"mode": "PREPAID"},
            "summary": "switch COD order to Prepaid link",
        }
        conv.pending_action_json = json.dumps(pending)
        conv.status = "AWAITING_CONFIRMATION"
        reply = safe_reply("Please confirm switching this order to Prepaid (we will send a payment link). Reply YES to confirm.", conv.language)
    elif intent == "rto":
        pending = {
            "action": "rto",
            "endpoint_suffix": "rto",
            "payload": {"reason": "customer_requested"},
            "summary": "cancel and initiate RTO",
        }
        conv.pending_action_json = json.dumps(pending)
        conv.status = "AWAITING_CONFIRMATION"
        reply = safe_reply("Please confirm cancelling this order and initiating Return-to-Origin (RTO). Reply YES to confirm.", conv.language)
    else:
        reply = safe_reply("Please reply with a re-attempt date/slot, updated address with 6-digit pincode, prepaid link request, or cancel (RTO).", conv.language)

    _add_message(db, conv, "assistant", conv.language, reply)
    _add_timeline(db, conv, "OUTREACH_SENT", "ai_agent", reply)
    db.commit()
    return [{"text": reply}]


@app.get("/")
def serve_simulator() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/ops")
def serve_ops() -> FileResponse:
    return FileResponse(STATIC_DIR / "ops.html")


@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "eval_hooks_enabled": SETTINGS.enable_eval_hooks,
        "allowed_reattempt_dates_ist": get_allowed_reattempt_dates_ist(),
    }


@app.post("/api/eval/conversations")
async def eval_start_conversation(req: EvalStartRequest, db: Session = Depends(get_db)) -> Dict[str, Any]:
    if not SETTINGS.enable_eval_hooks:
        raise HTTPException(status_code=403, detail="Eval hooks disabled")
    conv = await _start_conversation_internal(db, req.awb, tms_api_key=req.tms_api_key)
    msgs = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.id.asc()).all()
    return {"conversation_id": conv.id, "messages": [{"text": m.text} for m in msgs if m.sender == "assistant"]}


@app.post("/api/eval/conversations/{conv_id}/messages")
async def eval_send_message(conv_id: str, req: ChatMessageRequest, db: Session = Depends(get_db)) -> Dict[str, Any]:
    if not SETTINGS.enable_eval_hooks:
        raise HTTPException(status_code=403, detail="Eval hooks disabled")
    conv = db.query(Conversation).filter(Conversation.id == conv_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    replies = await _process_customer_message(db, conv, req.text)
    return {"messages": replies}


@app.post("/api/chat/start")
async def chat_start(req: WebhookRequest, db: Session = Depends(get_db)) -> Dict[str, Any]:
    conv = await _start_conversation_internal(db, req.awb, seed=req.model_dump())
    msgs = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.id.asc()).all()
    return {"conversation_id": conv.id, "awb": conv.awb, "messages": [{"sender": m.sender, "text": m.text} for m in msgs]}


@app.post("/api/chat/{conv_id}/messages")
async def chat_send(conv_id: str, req: ChatMessageRequest, db: Session = Depends(get_db)) -> Dict[str, Any]:
    conv = db.query(Conversation).filter(Conversation.id == conv_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    replies = await _process_customer_message(db, conv, req.text)
    return {"conversation_id": conv.id, "status": conv.status, "messages": replies}


@app.post("/api/conversations/{conv_id}/takeover")
def ops_takeover(conv_id: str, db: Session = Depends(get_db)) -> Dict[str, Any]:
    conv = db.query(Conversation).filter(Conversation.id == conv_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.human_takeover = True
    _add_timeline(db, conv, "MANUAL_TAKEOVER", "ops", "Ops agent took over; AI paused")
    db.commit()
    return {"conversation_id": conv.id, "human_takeover": True}


@app.post("/api/conversations/{conv_id}/reminder")
def ops_reminder(conv_id: str, db: Session = Depends(get_db)) -> Dict[str, Any]:
    conv = db.query(Conversation).filter(Conversation.id == conv_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.opted_out:
        raise HTTPException(status_code=400, detail="Customer opted out")
    if conv.reminder_sent:
        conv.human_takeover = True
        conv.status = "ESCALATED_OPS"
        _add_timeline(db, conv, "OPS_HANDOFF", "system", "Reminder already sent; escalated to ops")
        db.commit()
        return {"reminder_sent": True, "escalated": True}
    conv.reminder_sent = True
    text = f"Reminder: Please reply regarding your pending delivery {conv.awb} so we can reschedule or update the address."
    _add_message(db, conv, "assistant", conv.language, text)
    _add_timeline(db, conv, "REMINDER_SENT", "ai_agent", text)
    db.commit()
    return {"reminder_sent": True, "escalated": False, "text": text}


@app.get("/api/conversations")
def list_conversations(
    q: Optional[str] = Query(default=None),
    reason: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    lang: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    rows = db.query(Conversation).order_by(Conversation.updated_at.desc()).all()
    out = []
    for c in rows:
        if q and q.lower() not in f"{c.awb} {c.city or ''} {c.customer_name or ''}".lower():
            continue
        if reason and c.reason_code != reason:
            continue
        if state and c.state != state:
            continue
        if lang and c.language != lang:
            continue
        msgs = db.query(Message).filter(Message.conversation_id == c.id).order_by(Message.id.asc()).all()
        tls = db.query(TimelineEvent).filter(TimelineEvent.conversation_id == c.id).order_by(TimelineEvent.id.desc()).all()
        out.append(
            {
                "id": c.id,
                "awb": c.awb,
                "brand": c.brand,
                "customer_name": c.customer_name,
                "phone_masked": c.phone_masked,
                "city": c.city,
                "state": c.state,
                "pincode": c.pincode,
                "cod_amount_inr": c.cod_amount_inr,
                "reason_code": c.reason_code,
                "language": c.language,
                "status": c.status,
                "human_takeover": c.human_takeover,
                "reminder_sent": c.reminder_sent,
                "opted_out": c.opted_out,
                "llm_cost_inr": round(c.llm_cost_inr, 4),
                "messages": [{"sender": m.sender, "language": m.language, "text": m.text, "masked_text": m.masked_text, "created_at": m.created_at.isoformat()} for m in msgs],
                "timeline": [{"event_type": t.event_type, "source": t.source, "summary": t.summary_masked, "created_at": t.created_at.isoformat()} for t in tls],
            }
        )
    return out


@app.get("/api/metrics")
def get_metrics(db: Session = Depends(get_db)) -> Dict[str, Any]:
    convs = db.query(Conversation).all()
    contacted = len(convs)
    rescued = sum(1 for c in convs if c.status == "RESCUED")
    rto = sum(1 for c in convs if c.status == "RTO")
    resolved = sum(1 for c in convs if c.status in ("RESCUED", "RTO", "OPTED_OUT", "CLOSED_ABUSE"))
    durations = [
        (c.resolved_at - c.created_at).total_seconds()
        for c in convs
        if c.resolved_at and c.created_at
    ]
    total_cost = sum(c.llm_cost_inr for c in convs)
    outbox = db.query(TMSOutbox).all()
    reconciled = sum(1 for o in outbox if o.status == "reconciled")
    return {
        "contacted": contacted,
        "resolved": resolved,
        "rescued": rescued,
        "rto": rto,
        "rescued_pct": round((rescued / contacted) * 100.0, 1) if contacted else 0.0,
        "median_resolve_sec": round(statistics.median(durations), 1) if durations else 0.0,
        "avg_resolve_sec": round(statistics.mean(durations), 1) if durations else 0.0,
        "llm_cost_total_inr": round(total_cost, 2),
        "llm_cost_per_rescue_inr": round(total_cost / rescued, 2) if rescued else 0.0,
        "est_rto_saved_inr": round(rescued * 175.0, 2),
        "tms_writes": len(outbox),
        "tms_reconciled": reconciled,
    }


@app.get("/api/outbox")
def get_outbox(db: Session = Depends(get_db)) -> List[Dict[str, Any]]:
    rows = db.query(TMSOutbox).order_by(TMSOutbox.id.desc()).all()
    return [
        {
            "id": o.id,
            "awb": o.awb,
            "action": o.action,
            "endpoint": o.endpoint,
            "idempotency_key": o.idempotency_key,
            "status": o.status,
            "http_status": o.http_status,
            "attempts": o.attempts,
            "response_summary": o.response_summary,
            "created_at": o.created_at.isoformat(),
        }
        for o in rows
    ]


@app.get("/api/brands")
def get_brands(db: Session = Depends(get_db)) -> List[Dict[str, Any]]:
    rows = db.query(BrandConfig).all()
    return [
        {
            "brand_name": b.brand_name,
            "tone": b.tone,
            "allowed_actions": json.loads(b.allowed_actions_json),
            "languages": json.loads(b.languages_json),
            "rto_baseline_inr": b.rto_baseline_inr,
            "max_reminders": b.max_reminders,
        }
        for b in rows
    ]


@app.post("/api/tms/sync")
async def sync_tms(page: int = 1, db: Session = Depends(get_db)) -> Dict[str, Any]:
    if not SETTINGS.tms_default_api_key and not tms_client.mock_mode:
        return {"synced": 0, "note": "Set TMS_DEFAULT_API_KEY in .env to poll the live sandbox."}
    try:
        data = await tms_client.list_ndr(page=page, page_size=50)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 401:
            raise HTTPException(
                status_code=401,
                detail="TMS sandbox rejected credentials (401). Check TMS_DEFAULT_API_KEY in .env.",
            ) from exc
        raise HTTPException(
            status_code=502,
            detail=f"Upstream TMS error ({status}) while syncing NDRs.",
        ) from exc

    items = data.get("items", [])
    created = 0
    for item in items:
        awb = item.get("awb")
        if awb and not db.query(Conversation).filter(Conversation.awb == awb).first():
            await _start_conversation_internal(db, awb, seed=item)
            created += 1
    return {"synced": created, "page": page}


@app.post("/api/webhooks/tms")
async def webhook_tms(req: WebhookRequest, db: Session = Depends(get_db)) -> Dict[str, Any]:
    existing = db.query(Conversation).filter(Conversation.awb == req.awb).first()
    if existing:
        return {"deduplicated": True, "conversation_id": existing.id}
    conv = await _start_conversation_internal(db, req.awb, seed=req.model_dump())
    return {"deduplicated": False, "conversation_id": conv.id}


@app.post("/api/calls/start")
async def start_call(req: CallRequest, db: Session = Depends(get_db)) -> Dict[str, Any]:
    conv = db.query(Conversation).filter(Conversation.id == req.conversation_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.opted_out:
        raise HTTPException(status_code=400, detail="Customer opted out; call blocked.")

    try:
        call_res = await place_outbound_call(
            to_phone=req.to_phone,
            conversation_id=conv.id,
            awb=conv.awb,
            reason_code=conv.reason_code,
            cod_amount_inr=conv.cod_amount_inr,
            mock_outcome=req.mock_outcome,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    log = CallLog(
        conversation_id=conv.id,
        awb=conv.awb,
        provider=call_res["provider"],
        provider_call_sid=call_res.get("provider_call_sid"),
        direction="outbound",
        phone_masked=conv.phone_masked,
        status=call_res.get("status", "initiated"),
        dtmf_digit=call_res.get("dtmf_digit"),
        transcript_masked=mask_pii(call_res.get("script", ""), {"customer_name": conv.customer_name or ""}),
        duration_sec=int(call_res.get("duration_sec", 0)),
    )
    db.add(log)
    _add_timeline(
        db,
        conv,
        "CALL_INITIATED",
        "voice",
        f"Outbound call ({log.provider}) status={log.status} dtmf={log.dtmf_digit or 'none'}",
        {"provider_call_sid": log.provider_call_sid},
    )
    db.commit()
    db.refresh(log)

    if call_res["provider"] == "mock" and call_res.get("dtmf_digit"):
        digit = call_res["dtmf_digit"]
        if digit == "1":
            await _process_customer_message(db, conv, "Deliver tomorrow afternoon")
            await _process_customer_message(db, conv, "YES")
        elif digit == "2":
            await _process_customer_message(db, conv, "I want to update my address")
        elif digit == "9":
            await _process_customer_message(db, conv, "STOP")

    return {
        "call_id": log.id,
        "conversation_id": conv.id,
        "awb": conv.awb,
        "provider": log.provider,
        "provider_call_sid": log.provider_call_sid,
        "status": log.status,
        "dtmf_digit": log.dtmf_digit,
        "duration_sec": log.duration_sec,
    }


@app.get("/api/calls")
def list_calls(db: Session = Depends(get_db)) -> List[Dict[str, Any]]:
    rows = db.query(CallLog).order_by(CallLog.id.desc()).all()
    return [
        {
            "id": r.id,
            "conversation_id": r.conversation_id,
            "awb": r.awb,
            "provider": r.provider,
            "provider_call_sid": r.provider_call_sid,
            "direction": r.direction,
            "phone_masked": r.phone_masked,
            "status": r.status,
            "dtmf_digit": r.dtmf_digit,
            "duration_sec": r.duration_sec,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


@app.post("/api/voice/webhook")
async def voice_webhook(
    conversation_id: str = Query(...),
    Digits: Optional[str] = Form(default=None),
    CallSid: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
) -> Response:
    conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if not conv:
        return Response(content=build_twiml_say("Order not found. Goodbye."), media_type="application/xml")

    if Digits is None:
        script = build_call_script(conv.awb, conv.reason_code, conv.cod_amount_inr)
        action_url = f"{get_voice_public_base_url()}/api/voice/webhook?conversation_id={conv.id}"
        return Response(content=build_twiml_gather(script, action_url), media_type="application/xml")

    if Digits == "1":
        await _process_customer_message(db, conv, "Deliver tomorrow afternoon")
        await _process_customer_message(db, conv, "YES")
        msg = "Thank you. Your delivery re-attempt for tomorrow afternoon is confirmed. Goodbye."
    elif Digits == "2":
        await _process_customer_message(db, conv, "I want to update my address")
        msg = "We have sent you a message to share your updated address and 6-digit pincode. Goodbye."
    elif Digits == "9":
        await _process_customer_message(db, conv, "STOP")
        msg = "You have been opted out of further delivery calls and messages. Goodbye."
    else:
        msg = "Invalid selection. We will follow up by message. Goodbye."

    log = db.query(CallLog).filter(CallLog.provider_call_sid == CallSid).first() if CallSid else None
    if log:
        log.dtmf_digit = Digits
        log.status = "completed"
    _add_timeline(db, conv, "CALL_DTMF", "voice", f"Customer pressed {Digits}")
    db.commit()
    return Response(content=build_twiml_say(msg), media_type="application/xml")
