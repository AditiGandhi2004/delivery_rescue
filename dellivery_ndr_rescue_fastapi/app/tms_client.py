from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy.orm import Session

from app.config import SETTINGS
from app.db import TMSOutbox
from app.safety import scrub_payload_for_log


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


class PerKeyRateLimiter:
    def __init__(self, rpm: int = 25):
        self.rpm = max(1, rpm)
        self.min_interval = 60.0 / float(self.rpm)
        self._last_ts: Dict[str, float] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    def _get_lock(self, key: str) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    async def acquire(self, api_key: str) -> None:
        bucket = hashlib.sha256((api_key or "default").encode()).hexdigest()[:16]
        lock = self._get_lock(bucket)
        async with lock:
            now = time.monotonic()
            last = self._last_ts.get(bucket, 0.0)
            wait = self.min_interval - (now - last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_ts[bucket] = time.monotonic()


def build_idempotency_key(awb: str, action: str, payload: Dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(f"{awb}:{action}:{canonical}".encode("utf-8")).hexdigest()[:12]
    return f"{awb}-{action}-{digest}"


class TMSClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        default_api_key: Optional[str] = None,
        rpm: Optional[int] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        mock_mode: Optional[bool] = None,
    ):
        self.base_url = (base_url or SETTINGS.tms_base_url).rstrip("/")
        self.default_api_key = default_api_key if default_api_key is not None else SETTINGS.tms_default_api_key
        self.limiter = PerKeyRateLimiter(rpm or SETTINGS.tms_rate_limit_rpm)
        self.transport = transport
        # Explicit transport (e.g., pytest MockTransport) disables mock_mode unless forced.
        if mock_mode is not None:
            self.mock_mode = mock_mode
        elif transport is not None:
            self.mock_mode = False
        else:
            self.mock_mode = _env_bool("TMS_MOCK_MODE", False)

    def _headers(self, api_key: Optional[str] = None, idempotency_key: Optional[str] = None) -> Dict[str, str]:
        key = api_key or self.default_api_key
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        api_key: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        max_retries: int = 3,
    ) -> httpx.Response:
        key = api_key or self.default_api_key
        url = f"{self.base_url}{path}"
        last_exc: Optional[Exception] = None

        async with httpx.AsyncClient(timeout=SETTINGS.tms_request_timeout_sec, transport=self.transport) as client:
            for attempt in range(1, max_retries + 1):
                await self.limiter.acquire(key)
                try:
                    resp = await client.request(
                        method,
                        url,
                        params=params,
                        json=json_body,
                        headers=self._headers(key, idempotency_key),
                    )
                    if resp.status_code == 429:
                        retry_after = float(resp.headers.get("Retry-After", "0.2"))
                        await asyncio.sleep(min(retry_after, 2.0))
                        continue
                    if 500 <= resp.status_code < 600 and attempt < max_retries:
                        await asyncio.sleep(0.1 * (2 ** (attempt - 1)))
                        continue
                    return resp
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_exc = exc
                    if attempt < max_retries:
                        await asyncio.sleep(0.1 * (2 ** (attempt - 1)))
                        continue
                    raise
        if last_exc:
            raise last_exc
        raise RuntimeError(f"TMS request failed for {method} {path}")

    async def get_shipment(self, awb: str, api_key: Optional[str] = None) -> Dict[str, Any]:
        if self.mock_mode:
            return {
                "awb": awb,
                "brand": "Wakefit",
                "customer_name": "Customer",
                "phone": "9800001234",
                "city": "Mumbai",
                "state": "Maharashtra",
                "pincode": "400013",
                "cod_amount_inr": 399.0,
                "reason_code": "CUSTOMER_NOT_REACHABLE",
                "language": "en",
                "status": "OPEN",
            }
        resp = await self._request("GET", f"/v1/shipments/{awb}", api_key=api_key, max_retries=4)
        resp.raise_for_status()
        return resp.json()

    async def list_ndr(self, page: int = 1, page_size: int = 50, api_key: Optional[str] = None) -> Dict[str, Any]:
        if self.mock_mode:
            return {"page": page, "page_size": page_size, "items": []}
        resp = await self._request("GET", "/v1/ndr", api_key=api_key, params={"page": page, "page_size": page_size})
        resp.raise_for_status()
        return resp.json()

    async def check_pincode(self, pincode: str, api_key: Optional[str] = None) -> Dict[str, Any]:
        clean = (pincode or "").strip()
        valid_format = len(clean) == 6 and clean.isdigit() and clean[0] in "123456789"
        if self.mock_mode:
            known = {
                "400601": ("Thane", "Maharashtra"),
                "400013": ("Mumbai", "Maharashtra"),
                "560001": ("Bengaluru", "Karnataka"),
                "494226": ("Bastanar", "Chhattisgarh"),
            }
            city, state = known.get(clean, (None, None))
            return {
                "pincode": clean,
                "valid": valid_format,
                "serviceable": valid_format,
                "cod_allowed": valid_format,
                "city": city,
                "state": state,
            }
        resp = await self._request("GET", f"/v1/pincodes/{clean}", api_key=api_key)
        if resp.status_code == 200:
            data = resp.json()
            return {
                "pincode": clean,
                "valid": bool(data.get("valid", False)),
                "serviceable": bool(data.get("serviceable", False)),
                "cod_allowed": bool(data.get("cod_allowed", True)),
                "city": data.get("city"),
                "state": data.get("state"),
            }
        return {"pincode": clean, "valid": False, "serviceable": False, "cod_allowed": False}

    def _is_reconciled(self, action: str, payload: Dict[str, Any], shipment_state: Dict[str, Any]) -> bool:
        if action == "opt_out":
            return bool(shipment_state.get("opted_out"))
        if action == "rto":
            return str(shipment_state.get("status", "")).upper() in ("RTO", "RTO_INITIATED")
        if action == "reattempt":
            return shipment_state.get("next_attempt_date") == payload.get("date")
        if action == "address_update":
            return str(shipment_state.get("pincode", "")) == str(payload.get("pincode", ""))
        if action == "payment_mode":
            return str(shipment_state.get("payment_mode", "")).upper() == str(payload.get("mode", "")).upper()
        return False

    async def write_action(
        self,
        db: Session,
        awb: str,
        action: str,
        endpoint_suffix: str,
        payload: Dict[str, Any],
        conversation_id: Optional[str] = None,
        api_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        idem_key = build_idempotency_key(awb, action, payload)
        existing = db.query(TMSOutbox).filter(TMSOutbox.idempotency_key == idem_key).first()
        if existing and existing.status in ("succeeded", "reconciled"):
            return {
                "status": existing.status,
                "idempotency_key": idem_key,
                "idempotent_replay": True,
                "http_status": existing.http_status,
            }

        endpoint = f"/v1/shipments/{awb}/{endpoint_suffix.lstrip('/')}"
        outbox = existing or TMSOutbox(
            awb=awb,
            conversation_id=conversation_id,
            action=action,
            endpoint=endpoint,
            idempotency_key=idem_key,
            payload_json=json.dumps(scrub_payload_for_log(payload), ensure_ascii=False),
            status="pending",
            attempts=0,
        )
        if not existing:
            db.add(outbox)
            db.commit()
            db.refresh(outbox)

        if self.mock_mode:
            outbox.attempts += 1
            outbox.http_status = 200
            outbox.status = "succeeded"
            outbox.response_summary = "MOCK HTTP 200"
            db.commit()
            return {"status": "succeeded", "idempotency_key": idem_key, "http_status": 200, "idempotent_replay": False}

        try:
            outbox.attempts += 1
            resp = await self._request(
                "POST",
                endpoint,
                api_key=api_key,
                json_body=payload,
                idempotency_key=idem_key,
                max_retries=2,
            )
            outbox.http_status = resp.status_code
            if 200 <= resp.status_code < 300:
                outbox.status = "succeeded"
                outbox.response_summary = f"HTTP {resp.status_code}"
                db.commit()
                return {"status": "succeeded", "idempotency_key": idem_key, "http_status": resp.status_code, "idempotent_replay": False}
            if 500 <= resp.status_code < 600:
                state = await self.get_shipment(awb, api_key=api_key)
                if self._is_reconciled(action, payload, state):
                    outbox.status = "reconciled"
                    outbox.response_summary = "Reconciled via GET after 5xx"
                    db.commit()
                    return {"status": "reconciled", "idempotency_key": idem_key, "http_status": resp.status_code, "idempotent_replay": False}
            outbox.status = "failed"
            outbox.response_summary = f"HTTP {resp.status_code}"
            db.commit()
            return {"status": "failed", "idempotency_key": idem_key, "http_status": resp.status_code, "idempotent_replay": False}
        except (httpx.TimeoutException, httpx.TransportError):
            try:
                state = await self.get_shipment(awb, api_key=api_key)
                if self._is_reconciled(action, payload, state):
                    outbox.status = "reconciled"
                    outbox.response_summary = "Reconciled via GET after timeout/lost-ack"
                    db.commit()
                    return {"status": "reconciled", "idempotency_key": idem_key, "http_status": None, "idempotent_replay": False}
            except Exception:
                pass
            outbox.status = "failed"
            outbox.response_summary = "Timeout / lost ack"
            db.commit()
            return {"status": "failed", "idempotency_key": idem_key, "http_status": None, "idempotent_replay": False}
