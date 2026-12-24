"""TMS client: one shared rate limiter per API key, retries with backoff, Retry-After, pagination,
and idempotent write-backs through an outbox table.

The TMS docs list endpoints but NOT response bodies. Every assumption about response shape is inside the
"RESPONSE PARSING" section below, written to tolerate several likely shapes. After running
scripts/probe_tms.py, that section is the only place that should need editing.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from . import db
from .config import settings

log = logging.getLogger("tms")


class TMSError(Exception):
    pass


class TMSRejected(TMSError):
    """4xx: the TMS understood the request and said no. Retrying will not help."""

    def __init__(self, status: int, body: Any, after_ambiguous: bool = False):
        super().__init__(f"TMS rejected request ({status})")
        self.status, self.body = status, body
        # True when an earlier attempt of the same call ended in 5xx/timeout, i.e. it may have been applied.
        self.after_ambiguous = after_ambiguous


class TMSUnavailable(TMSError):
    """Ran out of attempts or time on 5xx / 429 / network errors. For a write, the outcome is UNKNOWN."""


# ----------------------------------------------------------------------------- rate limiter

class RateLimiter:
    """Sliding window: at most `max_calls` requests in any `window` seconds, shared by everything using a key.

    Two priorities. Low priority (the poller) may only use `max_calls - reserve` of the window and always
    yields to waiting interactive requests, so background polling cannot starve a live conversation.
    """

    def __init__(self, max_calls: int, window: float = 60.0, reserve: int = 0,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = asyncio.sleep):
        self.max_calls, self.window, self.reserve = max(1, max_calls), window, max(0, min(reserve, max_calls - 1))
        self._clock, self._sleep = clock, sleep
        self._calls: list[float] = []
        self._blocked_until = 0.0
        self._hi_waiting = 0
        self._lock = asyncio.Lock()

    def block(self, seconds: float) -> None:
        """Called on 429: nobody sends anything for this key until Retry-After has passed."""
        self._blocked_until = max(self._blocked_until, self._clock() + max(0.0, seconds))

    async def acquire(self, low: bool = False) -> None:
        if not low:
            self._hi_waiting += 1
        try:
            while True:
                async with self._lock:
                    now = self._clock()
                    self._calls = [t for t in self._calls if now - t < self.window]
                    cap = self.max_calls - (self.reserve if low else 0)
                    if now < self._blocked_until:
                        wait = self._blocked_until - now
                    elif low and self._hi_waiting > 0:
                        wait = 0.2
                    elif len(self._calls) < cap:
                        self._calls.append(now)
                        return
                    else:
                        wait = self._calls[len(self._calls) - cap] + self.window - now
                await self._sleep(min(max(wait, 0.05), 2.0 if low else 30.0))
        finally:
            if not low:
                self._hi_waiting -= 1


# ----------------------------------------------------------------------------- idempotency

def make_idem_key(tenant_id: str, awb: str, ndr_id: str, kind: str, payload: dict) -> str:
    """Deterministic key for one logical action: same shipment + NDR + action + payload => same key.

    Because it is derived (not random), a retry after a crash, a lost response or even a wiped database
    sends the same key, so the TMS can dedupe it.
    """
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256("|".join([tenant_id, awb, ndr_id or "", kind, canonical]).encode()).hexdigest()
    return f"ndr-rescue-{kind}-{digest[:32]}"


@dataclass
class WriteResult:
    status: str                    # ok | rejected | pending
    http_status: Optional[int] = None
    body: Any = None
    deduped: bool = False          # True when our own outbox already had this action as succeeded
    action_id: Optional[int] = None


WRITE_PATHS = {
    "reattempt": "/v1/shipments/{awb}/reattempt",
    "address": "/v1/shipments/{awb}/address",
    "prepaid": "/v1/shipments/{awb}/payment-mode",
    "rto": "/v1/shipments/{awb}/rto",
    "opt_out": "/v1/shipments/{awb}/opt-out",
}


def write_body(kind: str, payload: dict) -> dict:
    """Request bodies exactly as in the TMS docs."""
    if kind == "reattempt":
        return {"date": payload["date"], "slot": payload["slot"], "note": payload.get("note", "")}
    if kind == "address":
        return {"line1": payload["line1"], "landmark": payload.get("landmark", ""),
                "city": payload.get("city", ""), "pincode": payload["pincode"]}
    if kind == "prepaid":
        return {"mode": "prepaid"}
    if kind == "rto":
        return {"reason": payload.get("reason", "customer_refused")}
    if kind == "opt_out":
        return {}
    raise ValueError(f"unknown write kind {kind}")


# ============================================================================= RESPONSE PARSING
# Adjust here after you have real responses from scripts/probe_tms.py.

_LIST_KEYS = ("data", "items", "results", "ndrs", "ndr_events", "events", "ndr", "records")


def extract_list(body: Any) -> list[dict]:
    if isinstance(body, list):
        return [x for x in body if isinstance(x, dict)]
    if isinstance(body, dict):
        if "awb" in body:                 # a single NDR/shipment object ("items" there is the order's items)
            return [body]
        for key in _LIST_KEYS:
            if isinstance(body.get(key), list):
                return [x for x in body[key] if isinstance(x, dict)]
        if "ndr_id" in body:
            return [body]
    return []


def extract_next_page(body: Any) -> Optional[int]:
    if not isinstance(body, dict):
        return None
    for holder in (body, body.get("pagination") or {}, body.get("meta") or {}, body.get("paging") or {}):
        if isinstance(holder, dict) and holder.get("next_page") not in (None, "", 0, False):
            try:
                return int(holder["next_page"])
            except (TypeError, ValueError):
                return None
    return None


def _first(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def normalize_ndr(obj: dict) -> Optional[dict]:
    """Map an NDR event / shipment object to our flat fields. The pilot pack's ndr_events.jsonl is the
    documented seed shape; nested 'shipment'/'ndr' wrappers and flat variants are tolerated."""
    if not isinstance(obj, dict):
        return None
    shipment = obj.get("shipment") if isinstance(obj.get("shipment"), dict) else {}
    ndr = obj.get("ndr") if isinstance(obj.get("ndr"), dict) else {}
    if not ndr and isinstance(obj.get("ndrs"), list) and obj["ndrs"]:
        ndr = obj["ndrs"][-1] if isinstance(obj["ndrs"][-1], dict) else {}
    if not ndr and isinstance(obj.get("latest_ndr"), dict):
        ndr = obj["latest_ndr"]
    src = {**shipment, **obj, **ndr}
    customer = _first(src.get("customer"), shipment.get("customer")) or {}
    address = _first(src.get("address"), shipment.get("address"), src.get("delivery_address")) or {}
    if not isinstance(customer, dict):
        customer = {"name": str(customer)}
    if not isinstance(address, dict):
        address = {"line1": str(address)}
    awb = _first(src.get("awb"), src.get("awb_number"), shipment.get("awb"))
    if not awb:
        return None
    return {
        "awb": str(awb),
        "ndr_id": str(_first(src.get("ndr_id"), ndr.get("id"), src.get("id")) or ""),
        "brand": _first(src.get("brand"), src.get("brand_name"), src.get("client")) or "",
        "reason_code": str(_first(src.get("reason_code"), src.get("reason"), src.get("ndr_reason")) or "").upper(),
        "courier_remark": _first(src.get("courier_remark"), src.get("remark"), src.get("remarks")) or "",
        "attempt_no": _first(src.get("attempt_no"), src.get("attempt"), src.get("attempts")),
        "attempted_at": _first(src.get("attempted_at"), src.get("created_at"), src.get("timestamp")),
        "payment_mode": str(_first(src.get("payment_mode"), src.get("payment")) or ""),
        "cod_amount": _first(src.get("cod_amount"), src.get("amount")),
        "customer_name": _first(customer.get("name"), src.get("customer_name")) or "",
        "phone": str(_first(customer.get("phone"), src.get("customer_phone"), src.get("phone")) or ""),
        "preferred_language": _first(customer.get("preferred_language"), src.get("preferred_language"),
                                     customer.get("language"), src.get("language")),
        "line1": _first(address.get("line1"), address.get("line"), src.get("address_line1")) or "",
        "landmark": _first(address.get("landmark"), src.get("landmark")) or "",
        "city": _first(address.get("city"), src.get("city")) or "",
        "pincode": str(_first(address.get("pincode"), src.get("pincode")) or ""),
        "items": src.get("items") if isinstance(src.get("items"), list) else [],
        "raw": obj,
    }


def parse_serviceable(body: Any) -> Optional[bool]:
    """True / False / None (= could not tell)."""
    if isinstance(body, bool):
        return body
    if not isinstance(body, dict):
        return None
    for holder in (body, body.get("data") if isinstance(body.get("data"), dict) else {}):
        for key in ("serviceable", "is_serviceable", "serviceability", "available", "deliverable", "active"):
            value = holder.get(key)
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().lower() in ("true", "yes", "serviceable", "y"):
                return True
            if isinstance(value, str) and value.strip().lower() in ("false", "no", "unserviceable", "not_serviceable", "n"):
                return False
        status = holder.get("status")
        if isinstance(status, str):
            low = status.strip().lower()
            if low in ("serviceable", "active", "ok", "available"):
                return True
            if low in ("unserviceable", "not_serviceable", "inactive", "unavailable", "non_serviceable"):
                return False
    return None

# ============================================================================= end RESPONSE PARSING


class TMSClient:
    def __init__(self, tenant_id: str, api_key: str, base_url: Optional[str] = None,
                 transport: Optional[httpx.AsyncBaseTransport] = None,
                 limiter: Optional[RateLimiter] = None,
                 sleep: Callable[[float], Any] = asyncio.sleep):
        self.tenant_id = tenant_id
        self._key = api_key
        self._sleep = sleep
        self.limiter = limiter or RateLimiter(settings.tms_rate_per_min, 60.0, settings.tms_reserve_interactive)
        self._http = httpx.AsyncClient(
            base_url=(base_url or settings.tms_base_url),
            timeout=settings.tms_timeout_sec,
            transport=transport,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        )
        self._pin_cache: dict[str, tuple[float, bool]] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core request loop
    async def request(self, method: str, path: str, *, params: Optional[dict] = None, json_body: Optional[dict] = None,
                      idem_key: Optional[str] = None, low: bool = False, max_attempts: int = 6,
                      budget_sec: Optional[float] = None) -> Any:
        """Send one logical request. Retries 5xx/network errors with exponential backoff + jitter and waits out
        429s using Retry-After. Raises TMSRejected on other 4xx and TMSUnavailable when attempts/time run out.
        The same Idempotency-Key is sent on every attempt of a write."""
        deadline = None if budget_sec is None else time.monotonic() + budget_sec
        headers = {"Idempotency-Key": idem_key} if idem_key else {}
        attempt, last_error, rate_hits, ambiguous = 0, "no attempt made", 0, False
        while attempt < max_attempts and rate_hits <= 8:
            if deadline is not None and time.monotonic() >= deadline:
                break
            await self.limiter.acquire(low=low)
            attempt += 1
            try:
                resp = await self._http.request(method, path, params=params, json=json_body, headers=headers)
            except httpx.HTTPError as exc:
                last_error = f"network:{type(exc).__name__}"
                ambiguous = True
                log.warning("tms %s %s attempt %d failed: %s", method, path, attempt, last_error)
                await self._backoff(attempt, deadline)
                continue
            if resp.status_code == 429:
                retry_after = _retry_after_seconds(resp)
                self.limiter.block(retry_after)
                last_error = "http_429"
                rate_hits += 1
                log.warning("tms 429 on %s %s; waiting %.1fs (Retry-After)", method, path, retry_after)
                attempt -= 1 if attempt > 1 else 0      # a 429 never reached the handler; don't burn an attempt
                if deadline is not None and time.monotonic() + retry_after >= deadline:
                    break
                continue
            if resp.status_code >= 500:
                last_error = f"http_{resp.status_code}"
                ambiguous = True
                log.warning("tms %s %s attempt %d -> %d", method, path, attempt, resp.status_code)
                await self._backoff(attempt, deadline)
                continue
            body = _safe_json(resp)
            if resp.status_code >= 400:
                raise TMSRejected(resp.status_code, body, after_ambiguous=ambiguous)
            return body
        raise TMSUnavailable(f"{method} {path}: gave up after {attempt} attempts ({last_error})")

    async def _backoff(self, attempt: int, deadline: Optional[float]) -> None:
        delay = min(8.0, 0.5 * (2 ** (attempt - 1))) * (0.7 + 0.6 * random.random())
        if deadline is not None:
            delay = max(0.0, min(delay, deadline - time.monotonic()))
        await self._sleep(delay)

    # ------------------------------------------------------------------ reads
    async def list_ndr_page(self, status: str = "open", page: int = 1, per_page: int = 50,
                            low: bool = True) -> tuple[list[dict], Optional[int]]:
        body = await self.request("GET", "/v1/ndr", params={"status": status, "page": page, "per_page": per_page}, low=low)
        items = [n for n in (normalize_ndr(x) for x in extract_list(body)) if n]
        return items, extract_next_page(body)

    async def get_ndr_by_awb(self, awb: str) -> Optional[dict]:
        """The open NDR for one shipment: GET /v1/ndr?awb=..., falling back to GET /v1/shipments/{awb}."""
        try:
            body = await self.request("GET", "/v1/ndr", params={"awb": awb}, budget_sec=settings.write_budget_sec)
            candidates = [n for n in (normalize_ndr(x) for x in extract_list(body)) if n and n["awb"] == awb]
            if candidates:
                with_reason = [c for c in candidates if c["reason_code"]]
                return (with_reason or candidates)[-1]
        except TMSRejected as exc:
            if exc.status not in (400, 404, 422):
                raise
        try:
            body = await self.request("GET", f"/v1/shipments/{awb}", budget_sec=settings.write_budget_sec)
        except TMSRejected as exc:
            if exc.status == 404:
                return None
            raise
        inner = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
        return normalize_ndr(inner) if isinstance(inner, dict) else None

    async def get_shipment(self, awb: str) -> Any:
        return await self.request("GET", f"/v1/shipments/{awb}", max_attempts=4, budget_sec=15)

    async def check_pincode(self, pincode: str) -> Optional[bool]:
        """True = serviceable, False = not served, None = TMS could not tell us (caller decides)."""
        cached = self._pin_cache.get(pincode)
        if cached and time.monotonic() - cached[0] < 3600:
            return cached[1]
        try:
            body = await self.request("GET", f"/v1/pincodes/{pincode}", max_attempts=4, budget_sec=15)
            verdict = parse_serviceable(body)
        except TMSRejected as exc:
            verdict = False if exc.status in (400, 404, 422) else None
            if verdict is False and isinstance(exc.body, dict) and parse_serviceable(exc.body) is True:
                verdict = True
        except TMSUnavailable:
            verdict = None
        if verdict is not None:
            self._pin_cache[pincode] = (time.monotonic(), verdict)
        return verdict

    # ------------------------------------------------------------------ writes (idempotent)
    async def write(self, kind: str, awb: str, ndr_id: str, payload: dict, conversation_id: Optional[str] = None,
                    budget_sec: Optional[float] = None) -> WriteResult:
        """Idempotent write-back.

        1. Derive the deterministic key and save the action row (status=pending) BEFORE sending anything.
        2. If our outbox already shows this exact action as succeeded, do not call the TMS again.
        3. Send with the Idempotency-Key header; every retry reuses the same key.
        4. If we run out of time the action stays 'pending'; the outbox worker retries it later, same key.
        """
        idem_key = make_idem_key(self.tenant_id, awb, ndr_id, kind, payload)
        db.execute(
            "INSERT OR IGNORE INTO actions(idem_key, tenant_id, awb, conversation_id, kind, payload_json, status,"
            " attempts, created_at, updated_at) VALUES (?,?,?,?,?,?, 'pending', 0, ?, ?)",
            (idem_key, self.tenant_id, awb, conversation_id, kind, json.dumps(payload, ensure_ascii=False), db.now(), db.now()),
        )
        row = db.one("SELECT * FROM actions WHERE idem_key = ?", (idem_key,))
        assert row is not None
        if row["status"] == "succeeded":
            db.add_event(self.tenant_id, awb, conversation_id, "tms_write_deduped", {"kind": kind, "idem_key": idem_key})
            return WriteResult("ok", row["http_status"], _loads(row["response_json"]), deduped=True, action_id=row["id"])
        return await self.send_action(row, budget_sec if budget_sec is not None else settings.write_budget_sec)

    async def send_action(self, row: dict, budget_sec: float) -> WriteResult:
        kind, awb, idem_key = row["kind"], row["awb"], row["idem_key"]
        payload = json.loads(row["payload_json"])
        db.execute("UPDATE actions SET attempts = attempts + 1, updated_at = ? WHERE id = ?", (db.now(), row["id"]))
        db.add_event(self.tenant_id, awb, row["conversation_id"], "tms_write_attempt",
                     {"kind": kind, "idem_key": idem_key, **_safe_payload(kind, payload)})
        try:
            body = await self.request("POST", WRITE_PATHS[kind].format(awb=awb), json_body=write_body(kind, payload),
                                      idem_key=idem_key, budget_sec=budget_sec, max_attempts=7)
        except TMSRejected as exc:
            if exc.status == 409 and (exc.after_ambiguous or row["attempts"] >= 1):
                # ASSUMPTION: a 409 on a *retry* with the same Idempotency-Key means the first try was applied.
                db.execute("UPDATE actions SET status='succeeded', http_status=409, last_error=NULL, response_json=?, updated_at=? WHERE id=?",
                           (json.dumps(exc.body, ensure_ascii=False, default=str)[:2000], db.now(), row["id"]))
                db.add_event(self.tenant_id, awb, row["conversation_id"], "tms_write_ok",
                             {"kind": kind, "idem_key": idem_key, "note": "409 on retry treated as already applied"})
                return WriteResult("ok", 409, exc.body, action_id=row["id"])
            db.execute("UPDATE actions SET status='rejected', http_status=?, last_error=?, response_json=?, updated_at=? WHERE id=?",
                       (exc.status, "rejected", json.dumps(exc.body, ensure_ascii=False, default=str)[:2000], db.now(), row["id"]))
            db.add_event(self.tenant_id, awb, row["conversation_id"], "tms_write_rejected",
                         {"kind": kind, "http_status": exc.status, "idem_key": idem_key})
            return WriteResult("rejected", exc.status, exc.body, action_id=row["id"])
        except TMSUnavailable as exc:
            db.execute("UPDATE actions SET last_error=?, updated_at=? WHERE id=?", (str(exc)[:300], db.now(), row["id"]))
            db.add_event(self.tenant_id, awb, row["conversation_id"], "tms_write_pending",
                         {"kind": kind, "idem_key": idem_key, "note": "outcome unknown; will retry with the same key"})
            return WriteResult("pending", None, None, action_id=row["id"])
        db.execute("UPDATE actions SET status='succeeded', http_status=200, last_error=NULL, response_json=?, updated_at=? WHERE id=?",
                   (json.dumps(body, ensure_ascii=False, default=str)[:2000], db.now(), row["id"]))
        db.add_event(self.tenant_id, awb, row["conversation_id"], "tms_write_ok", {"kind": kind, "idem_key": idem_key})
        return WriteResult("ok", 200, body, action_id=row["id"])

    # ------------------------------------------------------------------ misc
    async def register_webhook(self, url: str) -> Any:
        return await self.request("POST", "/v1/webhooks", json_body={"url": url}, low=True, max_attempts=4)

    async def create_sandbox_ndr(self, reason_code: str, language: Optional[str], customer_name: str) -> Any:
        return await self.request("POST", "/v1/sandbox/ndr", max_attempts=4, budget_sec=20,
                                  json_body={"reason_code": reason_code, "language": language, "customer_name": customer_name})


def _retry_after_seconds(resp: httpx.Response) -> float:
    raw = resp.headers.get("Retry-After", "")
    try:
        return min(max(float(raw), 0.5), 65.0)
    except ValueError:
        return 5.0


def _safe_json(resp: httpx.Response) -> Any:
    """A 2xx with an empty or broken body still means the request was applied."""
    try:
        return resp.json()
    except ValueError:
        return {"_raw": resp.text[:200]}


def _loads(raw: Optional[str]) -> Any:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _safe_payload(kind: str, payload: dict) -> dict:
    """What may appear in the timeline/logs for a write: never the address text itself."""
    if kind == "reattempt":
        return {"date": payload.get("date"), "slot": payload.get("slot")}
    if kind == "address":
        return {"pincode_last2": (payload.get("pincode") or "")[-2:], "has_landmark": bool(payload.get("landmark"))}
    if kind == "rto":
        return {"reason": payload.get("reason")}
    return {}


# ----------------------------------------------------------------------------- registry

_clients: dict[str, Any] = {}


def tenant_id_for(api_key: str) -> str:
    return "t" + hashlib.sha256(api_key.encode()).hexdigest()[:12]


def register_tenant(api_key: str, label: str = "") -> str:
    tenant_id = tenant_id_for(api_key)
    db.execute("INSERT OR IGNORE INTO tenants(id, api_key, label, created_at) VALUES (?,?,?,?)",
               (tenant_id, api_key, label, db.now()))
    return tenant_id


def set_client(tenant_id: str, client: Any) -> None:
    """Tests and the eval harness plug a fake TMS in here."""
    _clients[tenant_id] = client


def get_client(tenant_id: str) -> Any:
    """One client (and so one rate limiter) per API key, shared by every coroutine in the process."""
    if tenant_id not in _clients:
        row = db.one("SELECT api_key FROM tenants WHERE id = ?", (tenant_id,))
        if not row:
            raise TMSError(f"unknown tenant {tenant_id}")
        _clients[tenant_id] = TMSClient(tenant_id, row["api_key"], transport=default_transport, sleep=default_sleep)
    return _clients[tenant_id]


default_transport: Optional[httpx.AsyncBaseTransport] = None      # tests point this at the mock TMS
default_sleep: Callable[[float], Any] = asyncio.sleep              # tests shorten backoff with this


def reset_clients() -> None:
    _clients.clear()
