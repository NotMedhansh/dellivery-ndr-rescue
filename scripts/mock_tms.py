"""A local stand-in for the Dellivery TMS sandbox, for development and tests.

It implements the endpoints listed in the sandbox docs, with the documented behaviours: Bearer auth,
30 requests/min per key (429 + Retry-After), random 5xx, pagination, Idempotency-Key on writes, and
"lost responses" (the write is applied, then a 500 is returned).

IMPORTANT: the real docs do not show response bodies. The JSON shapes returned here are GUESSES based on
the pilot pack's ndr_events.jsonl. Do not treat this file as documentation of the real API.

Run:  uvicorn scripts.mock_tms:app --port 9000
Env:  MOCK_FAIL_RATE (default 0.15), MOCK_LOST_RATE (default 0.10), MOCK_RATE_LIMIT (default 30),
      MOCK_SEED_LIMIT (default 120 NDRs per tenant)
"""
from __future__ import annotations

import json
import os
import random
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

IST = timezone(timedelta(hours=5, minutes=30))
PACK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "pack", "ndr_events.jsonl")
UNSERVICEABLE = {"999999", "110099", "600099"}


def create_app(fail_rate: Optional[float] = None, lost_rate: Optional[float] = None, rate_limit: Optional[int] = None,
               seed_limit: Optional[int] = None, now_fn=None, rng: Optional[random.Random] = None) -> FastAPI:
    fail_rate = float(os.environ.get("MOCK_FAIL_RATE", "0.15")) if fail_rate is None else fail_rate
    lost_rate = float(os.environ.get("MOCK_LOST_RATE", "0.10")) if lost_rate is None else lost_rate
    rate_limit = int(os.environ.get("MOCK_RATE_LIMIT", "30")) if rate_limit is None else rate_limit
    seed_limit = int(os.environ.get("MOCK_SEED_LIMIT", "120")) if seed_limit is None else seed_limit
    rng = rng or random.Random()
    now_fn = now_fn or (lambda: datetime.now(IST))
    app = FastAPI(title="Mock Dellivery TMS (guessed shapes)")
    tenants: dict[str, dict] = {}
    app.state.tenants = tenants
    app.state.stats = {"requests": 0, "failed_500": 0, "lost": 0, "limited_429": 0}

    def seed(prefix: str) -> dict[str, dict]:
        shipments: dict[str, dict] = {}
        if os.path.exists(PACK):
            with open(PACK, encoding="utf-8") as fh:
                for i, line in enumerate(fh):
                    if i >= seed_limit:
                        break
                    ev = json.loads(line)
                    ev["awb"] = ev["awb"].replace("SAMPLE", prefix)
                    ev["ndr_id"] = ev["ndr_id"].replace("SAMPLE", prefix)
                    ev["attempted_at"] = (now_fn() - timedelta(minutes=rng.randint(1, 25))).astimezone(timezone.utc).isoformat()
                    shipments[ev["awb"]] = new_shipment(ev)
        return shipments

    def new_shipment(ev: dict) -> dict:
        return {"ndr": ev, "status": "ndr_open", "reattempts": [], "address": dict(ev["address"]),
                "payment_mode": ev["payment_mode"], "opted_out": False,
                "timeline": [{"event": "ndr.created", "at": ev["attempted_at"], "reason_code": ev["reason_code"]}]}

    def tenant_for(authorization: str) -> dict:
        key = authorization[7:] if authorization.lower().startswith("bearer ") else ""
        if key not in tenants:
            raise HTTPException(401, "invalid api key")
        return tenants[key]

    def gate(t: dict, write: bool = False) -> None:
        """Rate limit, then random failure. Raises to short-circuit the handler."""
        app.state.stats["requests"] += 1
        now = time.monotonic()
        t["calls"] = [c for c in t["calls"] if now - c < 60]
        if len(t["calls"]) >= rate_limit:
            app.state.stats["limited_429"] += 1
            retry = max(1, int(60 - (now - t["calls"][0])) + 1)
            raise HTTPException(429, "rate limit", headers={"Retry-After": str(retry)})
        t["calls"].append(now)
        if rng.random() < fail_rate:
            app.state.stats["failed_500"] += 1
            raise HTTPException(500, "internal error (random)")

    def finish_write(t: dict, idem: Optional[str], response: dict) -> Any:
        if idem:
            t["idem"][idem] = response
        if rng.random() < lost_rate:      # the write happened, the caller never hears about it
            app.state.stats["lost"] += 1
            return JSONResponse({"detail": "gateway timeout (response lost)"}, status_code=500)
        return response

    def shipment(t: dict, awb: str) -> dict:
        if awb not in t["shipments"]:
            raise HTTPException(404, "shipment not found")
        return t["shipments"][awb]

    @app.get("/")
    def docs():
        return {"note": "mock TMS; see scripts/mock_tms.py"}

    @app.post("/v1/sandbox/tenants")
    async def create_tenant(request: Request):
        body = await request.json()
        key = "mock_" + secrets.token_hex(12)
        prefix = secrets.token_hex(2).upper()
        tenants[key] = {"name": body.get("name", ""), "prefix": prefix, "shipments": seed(prefix), "idem": {},
                        "calls": [], "webhooks": []}
        return {"name": body.get("name", ""), "api_key": key}

    @app.get("/v1/ndr")
    def list_ndr(status: str = "open", page: int = 1, per_page: int = 50, awb: Optional[str] = None,
                 authorization: str = Header(default="")):
        t = tenant_for(authorization)
        gate(t)
        rows = [s for s in t["shipments"].values() if (awb is None or s["ndr"]["awb"] == awb)]
        if awb is None:
            rows = [s for s in rows if (s["status"] == "ndr_open") == (status == "open")]
        per_page = max(1, min(per_page, 50))
        start = (page - 1) * per_page
        chunk = rows[start:start + per_page]
        return {"data": [{**s["ndr"], "status": "open" if s["status"] == "ndr_open" else "closed"} for s in chunk],
                "page": page, "per_page": per_page, "next_page": page + 1 if start + per_page < len(rows) else None}

    @app.get("/v1/shipments/{awb}")
    def get_shipment(awb: str, authorization: str = Header(default="")):
        t = tenant_for(authorization)
        gate(t)
        s = shipment(t, awb)
        return {**s["ndr"], "status": s["status"], "address": s["address"], "payment_mode": s["payment_mode"],
                "reattempts": s["reattempts"], "opted_out": s["opted_out"], "timeline": s["timeline"]}

    @app.get("/v1/pincodes/{pincode}")
    def pincode(pincode: str, authorization: str = Header(default="")):
        t = tenant_for(authorization)
        gate(t)
        ok = len(pincode) == 6 and pincode.isdigit() and pincode[0] in "12345678" and pincode not in UNSERVICEABLE
        return {"pincode": pincode, "serviceable": ok}

    async def write(request: Request, awb: str, authorization: str, kind: str):
        t = tenant_for(authorization)
        gate(t, write=True)
        idem = request.headers.get("Idempotency-Key")
        if idem and idem in t["idem"]:
            return {**t["idem"][idem], "idempotent_replay": True}
        s = shipment(t, awb)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        at = now_fn().astimezone(timezone.utc).isoformat()
        if kind == "reattempt":
            try:
                when = date.fromisoformat(str(body.get("date")))
            except ValueError:
                raise HTTPException(422, "date must be YYYY-MM-DD")
            today = now_fn().astimezone(IST).date()
            if not (today <= when <= today + timedelta(days=3)) or when.weekday() == 6:
                raise HTTPException(422, "date must be today to 3 days ahead (IST), not Sunday")
            if body.get("slot") not in ("morning", "afternoon", "evening"):
                raise HTTPException(422, "slot must be morning|afternoon|evening")
            s["reattempts"].append({"date": when.isoformat(), "slot": body["slot"], "note": body.get("note", "")})
            s["status"] = "reattempt_scheduled"
            s["timeline"].append({"event": "reattempt.scheduled", "at": at, "date": when.isoformat(), "slot": body["slot"]})
        elif kind == "address":
            pin = str(body.get("pincode", ""))
            if not (len(pin) == 6 and pin.isdigit() and pin[0] in "12345678" and pin not in UNSERVICEABLE):
                raise HTTPException(422, "pincode not serviceable")
            if not body.get("line1"):
                raise HTTPException(422, "line1 required")
            s["address"] = {k: body.get(k, "") for k in ("line1", "landmark", "city", "pincode")}
            s["timeline"].append({"event": "address.updated", "at": at})
        elif kind == "payment-mode":
            if body.get("mode") != "prepaid":
                raise HTTPException(422, "mode must be prepaid")
            s["payment_mode"] = "prepaid"
            s["timeline"].append({"event": "payment_mode.prepaid", "at": at})
        elif kind == "rto":
            s["status"] = "rto_confirmed"
            s["timeline"].append({"event": "rto.confirmed", "at": at, "reason": body.get("reason", "")})
        elif kind == "opt-out":
            s["opted_out"] = True
            s["timeline"].append({"event": "customer.opted_out", "at": at})
        return finish_write(t, idem, {"awb": awb, "status": s["status"], "ok": True})

    for _kind in ("reattempt", "address", "payment-mode", "rto", "opt-out"):
        def make(kind: str):
            async def handler(awb: str, request: Request, authorization: str = Header(default="")):
                return await write(request, awb, authorization, kind)
            return handler
        app.post(f"/v1/shipments/{{awb}}/{_kind}")(make(_kind))

    @app.post("/v1/webhooks")
    async def webhooks(request: Request, authorization: str = Header(default="")):
        t = tenant_for(authorization)
        gate(t)
        body = await request.json()
        t["webhooks"].append(body.get("url"))
        return {"url": body.get("url"), "events": ["ndr.created"]}

    @app.post("/v1/sandbox/ndr")
    async def sandbox_ndr(request: Request, authorization: str = Header(default="")):
        t = tenant_for(authorization)
        gate(t)
        body = await request.json()
        n = len(t["shipments"]) + 900000
        ev = {"ndr_id": f"NDR{t['prefix']}{n}", "awb": f"DLV{t['prefix']}{n}", "brand": "boAt",
              "reason_code": body.get("reason_code", "CUSTOMER_NOT_REACHABLE"), "courier_remark": "created by sandbox",
              "attempt_no": 1, "attempted_at": now_fn().astimezone(timezone.utc).isoformat(), "payment_mode": "COD",
              "cod_amount": 499, "customer": {"name": body.get("customer_name", "Test Customer"), "phone": "9000000001",
                                               "preferred_language": body.get("language")},
              "address": {"line1": "12, Test Street", "city": "Pune", "pincode": "411021"},
              "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}]}
        t["shipments"][ev["awb"]] = new_shipment(ev)
        return ev

    return app


app = create_app()
