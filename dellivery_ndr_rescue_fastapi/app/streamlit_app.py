from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import streamlit as st

st.set_page_config(
    page_title="Dellivery NDR Rescue · Streamlit",
    layout="wide",
)

DEFAULT_API_URL = (
    os.getenv("NDR_API_BASE_URL")
    or st.secrets.get("NDR_API_BASE_URL", "")
    if hasattr(st, "secrets")
    else os.getenv("NDR_API_BASE_URL", "")
)
DEFAULT_API_URL = str(DEFAULT_API_URL).strip().rstrip("/")
DEFAULT_DB_PATH = os.getenv("NDR_SQLITE_PATH", "dellivery_ndr_rescue_fastapi/app/ndr_rescue.db")


def _api_get(base_url: str, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(f"{base_url}{path}", params=params)
        resp.raise_for_status()
        return resp.json()


def _api_post(base_url: str, path: str, payload: Dict[str, Any]) -> Any:
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(f"{base_url}{path}", json=payload)
        resp.raise_for_status()
        return resp.json()


def _db_rows(db_path: str, query: str, params: tuple = ()) -> List[Dict[str, Any]]:
    path = Path(db_path)
    if not path.exists():
        return []
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(query, params)
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def load_metrics(base_url: str, db_path: str) -> Dict[str, Any]:
    if base_url:
        return _api_get(base_url, "/api/metrics")
    convs = _db_rows(db_path, "SELECT status, llm_cost_inr FROM conversations")
    outbox = _db_rows(db_path, "SELECT status FROM tms_outbox")
    contacted = len(convs)
    rescued = sum(1 for c in convs if c.get("status") == "RESCUED")
    resolved = sum(1 for c in convs if c.get("status") in ("RESCUED", "RTO", "OPTED_OUT", "CLOSED_ABUSE"))
    total_cost = sum(float(c.get("llm_cost_inr") or 0.0) for c in convs)
    return {
        "contacted": contacted,
        "resolved": resolved,
        "rescued": rescued,
        "rescued_pct": round((rescued / contacted) * 100.0, 1) if contacted else 0.0,
        "median_resolve_sec": 0.0,
        "llm_cost_per_rescue_inr": round(total_cost / rescued, 2) if rescued else 0.0,
        "est_rto_saved_inr": round(rescued * 175.0, 2),
        "tms_writes": len(outbox),
    }


def load_conversations(base_url: str, db_path: str, q: str) -> List[Dict[str, Any]]:
    if base_url:
        return _api_get(base_url, "/api/conversations", params={"q": q} if q else None)
    rows = _db_rows(db_path, "SELECT * FROM conversations ORDER BY updated_at DESC")
    if q:
        ql = q.lower()
        rows = [
            r
            for r in rows
            if ql in f"{r.get('awb', '')} {r.get('city', '')} {r.get('customer_name', '')}".lower()
        ]
    for r in rows:
        r["messages"] = _db_rows(
            db_path,
            "SELECT sender, language, text, masked_text, created_at FROM messages WHERE conversation_id = ? ORDER BY id ASC",
            (r["id"],),
        )
        r["timeline"] = _db_rows(
            db_path,
            "SELECT event_type, source, summary_masked AS summary, created_at FROM timeline_events WHERE conversation_id = ? ORDER BY id DESC",
            (r["id"],),
        )
    return rows


def load_calls(base_url: str, db_path: str) -> List[Dict[str, Any]]:
    if base_url:
        return _api_get(base_url, "/api/calls")
    return _db_rows(db_path, "SELECT * FROM call_logs ORDER BY id DESC")


def load_outbox(base_url: str, db_path: str) -> List[Dict[str, Any]]:
    if base_url:
        return _api_get(base_url, "/api/outbox")
    return _db_rows(db_path, "SELECT * FROM tms_outbox ORDER BY id DESC")


st.title("Dellivery NDR Rescue · Ops Console")

with st.sidebar:
    st.header("Connection")
    api_url = st.text_input(
        "FastAPI Backend URL",
        value=DEFAULT_API_URL,
        placeholder="https://your-api.onrender.com",
    ).strip().rstrip("/")
    db_path = st.text_input("Local SQLite Fallback", value=DEFAULT_DB_PATH)
    mask_pii = st.checkbox("Show PII-masked view", value=True)
    if st.button("Refresh", use_container_width=True):
        st.rerun()

if not api_url:
    st.warning(
        "Set `NDR_API_BASE_URL` in Streamlit Secrets or the sidebar to enable live actions "
        "(Mock Calls, Take Over, Reminder, Chat, and Voice transcripts)."
    )

try:
    metrics = load_metrics(api_url, db_path)
except Exception as exc:
    st.error(f"Failed to load metrics: {exc}")
    metrics = {}

k1, k2, k3, k4, k5, k6 = st.columns(6)
k1.metric("Contacted", metrics.get("contacted", 0))
k2.metric("Resolved", metrics.get("resolved", 0))
k3.metric("Rescued %", f"{metrics.get('rescued_pct', 0.0)}%")
k4.metric("Median Resolve", f"{metrics.get('median_resolve_sec', 0.0)}s")
k5.metric("Cost / Rescue", f"₹{metrics.get('llm_cost_per_rescue_inr', 0.0)}")
k6.metric("Est. RTO Saved", f"₹{metrics.get('est_rto_saved_inr', 0.0)}")

tab_queue, tab_calls, tab_outbox, tab_voice = st.tabs(
    ["Live Queue", "Call Logs", "TMS Outbox", "Voice Call Agent"]
)

with tab_queue:
    search_q = st.text_input("Search AWB / city / name", value="")
    try:
        convs = load_conversations(api_url, db_path, search_q)
    except Exception as exc:
        st.error(f"Failed to load conversations: {exc}")
        convs = []

    if not convs:
        st.info("No conversations found.")
    else:
        left, mid, right = st.columns([1.1, 2.2, 1.1])
        labels = [
            f"{c['awb']} · ₹{c.get('cod_amount_inr', 0)} · {c.get('status', '')}"
            for c in convs
        ]
        with left:
            idx = st.radio("Shipments", range(len(convs)), format_func=lambda i: labels[i])
        conv = convs[idx]

        with mid:
            st.subheader(f"{conv.get('brand', '')} · {conv.get('awb', '')}")
            c_call, c_take, c_rem = st.columns(3)
            with c_call:
                outcome = st.selectbox(
                    "Mock DTMF",
                    ["reschedule", "address", "opt_out", "no_answer"],
                    key="dtmf_sel",
                )
                if st.button("Log Mock Call", disabled=not api_url, use_container_width=True):
                    try:
                        res = _api_post(
                            api_url,
                            "/api/calls/start",
                            {"conversation_id": conv["id"], "mock_outcome": outcome},
                        )
                        st.success(f"Call {res.get('status')} (DTMF: {res.get('dtmf_digit')})")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Call failed: {exc}")
            with c_take:
                if st.button("Take Over", disabled=not api_url, use_container_width=True):
                    try:
                        _api_post(api_url, f"/api/conversations/{conv['id']}/takeover", {})
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Takeover failed: {exc}")
            with c_rem:
                if st.button("Send Reminder", disabled=not api_url, use_container_width=True):
                    try:
                        _api_post(api_url, f"/api/conversations/{conv['id']}/reminder", {})
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Reminder failed: {exc}")

            for m in conv.get("messages", []):
                role = "assistant" if m.get("sender") != "customer" else "user"
                body = (
                    m.get("masked_text")
                    if (mask_pii and m.get("masked_text"))
                    else m.get("text", "")
                )
                with st.chat_message(role):
                    st.write(body)

            msg_text = st.chat_input("Send customer message (requires FastAPI backend)")
            if msg_text and api_url:
                try:
                    _api_post(api_url, f"/api/chat/{conv['id']}/messages", {"text": msg_text})
                    st.rerun()
                except Exception as exc:
                    st.error(f"Message failed: {exc}")

        with right:
            st.caption("PER-SHIPMENT TIMELINE")
            for t in conv.get("timeline", []):
                st.markdown(
                    f"**{t.get('event_type')}** ({t.get('source')})  \n{t.get('summary')}"
                )

with tab_calls:
    try:
        st.dataframe(load_calls(api_url, db_path), use_container_width=True)
    except Exception as exc:
        st.error(f"Failed to load call logs: {exc}")

with tab_outbox:
    try:
        st.dataframe(load_outbox(api_url, db_path), use_container_width=True)
    except Exception as exc:
        st.error(f"Failed to load outbox: {exc}")

with tab_voice:
    st.markdown(
        "Browser microphone/TTS (`SpeechRecognition` + `speechSynthesis`) cannot run inside "
        "Streamlit's sandboxed Python iframe with full DOM access—use your hosted FastAPI "
        "`/ops` page for live mic calls, or send transcripts below to "
        "`POST /api/chat/{conv_id}/messages`."
    )
    if api_url:
        try:
            convs_v = load_conversations(api_url, db_path, "")
        except Exception as exc:
            st.error(f"Failed to load conversations: {exc}")
            convs_v = []
        if convs_v:
            v_map = {f"{c['awb']} ({c['id']})": c["id"] for c in convs_v}
            chosen = st.selectbox("Target Conversation", list(v_map.keys()))
            transcript = st.text_input(
                "Simulated Voice Transcript", placeholder="Deliver tomorrow afternoon"
            )
            if st.button("Send Voice Transcript") and transcript.strip():
                try:
                    out = _api_post(
                        api_url,
                        f"/api/chat/{v_map[chosen]}/messages",
                        {"text": transcript.strip()},
                    )
                    replies = [m.get("text", "") for m in out.get("messages", [])]
                    st.success(" / ".join(replies) or "Processed.")
                except Exception as exc:
                    st.error(f"Transcript failed: {exc}")
