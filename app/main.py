"""HTTP layer: eval hooks, customer chat, ops console API, TMS webhook."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from . import agent, brands, db, pii, services, timeutil, tms
from .config import settings

logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
pii.install_log_redaction()
logging.getLogger("httpx").setLevel(logging.WARNING)      # httpx logs full URLs; keep them out of the logs
log = logging.getLogger("main")

STATIC = os.path.join(os.path.dirname(__file__), "static")
_tasks: list[asyncio.Task] = []


def default_tenant() -> Optional[str]:
    return tms.register_tenant(settings.tms_api_key, "default") if settings.tms_api_key else None


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    tenant_id = default_tenant()
    if os.environ.get("DISABLE_BACKGROUND") != "1":
        _tasks.append(asyncio.create_task(services.timer_loop()))
        if tenant_id and settings.poll_enabled:
            _tasks.append(asyncio.create_task(services.poll_loop(tenant_id)))
            _tasks.append(asyncio.create_task(services.register_webhook(tenant_id)))
    log.info("started: eval_hooks=%s llm=%s nlu_mode=%s default_tenant=%s", settings.eval_hooks_enabled,
             settings.llm_enabled, settings.nlu_mode, tenant_id or "none")
    yield
    for task in _tasks:
        task.cancel()
    _tasks.clear()


app = FastAPI(title="Dellivery NDR Rescue", lifespan=lifespan, docs_url=None, redoc_url=None)


@app.exception_handler(agent.NotFound)
async def _not_found(_: Request, __: agent.NotFound):
    return JSONResponse({"detail": "not found"}, status_code=404)


# ============================================================================= eval hooks (keep exactly)

class EvalStart(BaseModel):
    awb: str
    tms_api_key: str


class TextIn(BaseModel):
    text: str


def require_eval() -> None:
    if not settings.eval_hooks_enabled:
        raise HTTPException(404, "eval hooks are disabled (set EVAL_HOOKS_ENABLED=true)")


def _agent_texts(conv_id: str) -> list[dict]:
    rows = db.all("SELECT text FROM messages WHERE conversation_id=? AND sender IN ('agent','ops') ORDER BY id", (conv_id,))
    return [{"text": r["text"]} for r in rows]


@app.post("/api/eval/conversations", dependencies=[Depends(require_eval)])
async def eval_start(body: EvalStart):
    """Start the conversation for that shipment's NDR, read from the TMS sandbox with the caller's key."""
    awb, key = body.awb.strip(), body.tms_api_key.strip()
    if not awb or not key:
        raise HTTPException(422, "awb and tms_api_key are required")
    tenant_id = tms.register_tenant(key, "eval")
    try:
        ndr = await tms.get_client(tenant_id).get_ndr_by_awb(awb)
    except tms.TMSRejected as exc:
        raise HTTPException(502 if exc.status >= 500 else 404, f"TMS could not return shipment (status {exc.status})")
    except tms.TMSUnavailable:
        raise HTTPException(503, "TMS unavailable after retries; please retry")
    if not ndr:
        raise HTTPException(404, "no NDR found for this AWB with this key")
    shipment_id, _ = agent.ingest_ndr(tenant_id, ndr, "eval")
    conv = await agent.start_conversation(shipment_id, "eval")
    return {"conversation_id": conv["id"], "messages": _agent_texts(conv["id"])}


@app.post("/api/eval/conversations/{conv_id}/messages", dependencies=[Depends(require_eval)])
async def eval_message(conv_id: str, body: TextIn):
    """Deliver one customer message; respond once the agent has finished acting on it (TMS write-backs included)."""
    replies = await agent.handle_customer_message(conv_id, body.text)
    return {"messages": [{"text": t} for t in replies]}


# ============================================================================= customer chat (WhatsApp-style)

def _chat_view(conv_id: str) -> dict:
    conv = agent.load_conv(conv_id)
    ship = agent.load_ship(conv["shipment_id"])
    msgs = db.all("SELECT id, sender, text, created_at FROM messages WHERE conversation_id=? ORDER BY id", (conv_id,))
    return {"conversation_id": conv_id, "brand": ship.get("brand"), "status": conv["status"],
            "opted_out": bool(conv["opted_out"]),
            "messages": [{"id": m["id"], "from": "customer" if m["sender"] == "customer" else "dellivery",
                          "text": m["text"], "at": m["created_at"]} for m in msgs]}


@app.get("/api/chat/{conv_id}")
async def chat_get(conv_id: str):
    return _chat_view(conv_id)


@app.post("/api/chat/{conv_id}/messages")
async def chat_post(conv_id: str, body: TextIn):
    await agent.handle_customer_message(conv_id, body.text)
    return _chat_view(conv_id)


# ============================================================================= ops console API

def require_ops(x_ops_token: str = Header(default="")) -> None:
    if settings.ops_password and not hmac.compare_digest(x_ops_token, settings.ops_password):
        raise HTTPException(401, "ops password required")


OPS = [Depends(require_ops)]


def _ship_view(ship: dict, reveal: bool) -> dict:
    """PII is masked in the console by default; revealing it is an explicit, logged action."""
    return {
        "awb": ship["awb"], "ndr_id": ship["ndr_id"], "brand": ship["brand"], "reason_code": ship["reason_code"],
        "courier_remark": ship["courier_remark"], "attempt_no": ship["attempt_no"], "attempted_at": ship["attempted_at"],
        "payment_mode": ship["payment_mode"], "cod_amount": ship["cod_amount"], "city": ship["city"],
        "customer_name": ship["customer_name"] if reveal else pii.mask_name(ship["customer_name"]),
        "phone": ship["phone"] if reveal else pii.mask_phone(ship["phone"]),
        "line1": ship["line1"] if reveal else pii.mask_address(ship["line1"]),
        "landmark": ship["landmark"] if reveal else pii.mask_address(ship["landmark"]),
        "pincode": ship["pincode"], "items": json.loads(ship["items_json"] or "[]"),
        "preferred_language": ship["preferred_language"],
    }


@app.get("/api/ops/conversations", dependencies=OPS)
async def ops_list(status: str = "", reason: str = "", brand: str = "", language: str = "", outcome: str = "",
                   mode: str = "", q: str = "", limit: int = Query(200, le=500)):
    sql = ("SELECT c.id, c.awb, c.status, c.state, c.outcome, c.mode, c.language, c.source, c.created_at, c.updated_at,"
           " c.handoff_reason, c.opted_out, s.brand, s.reason_code, s.city, s.customer_name,"
           " (SELECT text FROM messages m WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_text,"
           " (SELECT sender FROM messages m WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_sender"
           " FROM conversations c JOIN shipments s ON s.id = c.shipment_id"
           " WHERE COALESCE(c.handoff_reason,'') != 'superseded'")
    params: list[Any] = []
    for column, value in (("c.status", status), ("s.reason_code", reason), ("s.brand", brand),
                          ("c.language", language), ("c.outcome", outcome), ("c.mode", mode)):
        if value:
            sql += f" AND {column} = ?"
            params.append(value)
    if q:
        sql += " AND (c.awb LIKE ? OR s.city LIKE ? OR s.brand LIKE ?)"
        params += [f"%{q}%"] * 3
    sql += " ORDER BY (c.status = 'handoff') DESC, c.updated_at DESC LIMIT ?"
    params.append(limit)
    rows = db.all(sql, params)
    for r in rows:
        r["customer_name"] = pii.mask_name(r["customer_name"])
        r["last_text"] = (r["last_text"] or "")[:90]
    return {"conversations": rows, "server_time": db.now()}


@app.get("/api/ops/conversations/{conv_id}", dependencies=OPS)
async def ops_detail(conv_id: str, reveal: bool = False):
    conv = agent.load_conv(conv_id)
    ship = agent.load_ship(conv["shipment_id"])
    if reveal and db.kv_get(f"reveal:{conv_id}") != db.now()[:15]:      # log once per 10-minute window, not per refresh
        db.kv_set(f"reveal:{conv_id}", db.now()[:15])
        db.add_event(conv["tenant_id"], conv["awb"], conv_id, "pii_revealed_in_console", {})
    events = db.all("SELECT type, detail_json, created_at, conversation_id FROM events WHERE tenant_id=? AND awb=? ORDER BY id",
                    (conv["tenant_id"], conv["awb"]))
    return {
        "conversation": {k: conv[k] for k in ("id", "awb", "status", "state", "outcome", "mode", "language", "source",
                                              "handoff_reason", "opted_out", "created_at", "resolved_at", "reminder_count")},
        "pending_proposal": conv.get("proposal"),
        "shipment": _ship_view(ship, reveal),
        "brand_config": brands.for_brand(ship.get("brand")),
        "messages": db.all("SELECT id, sender, text, created_at FROM messages WHERE conversation_id=? ORDER BY id", (conv_id,)),
        "timeline": [{"type": e["type"], "at": e["created_at"], "detail": json.loads(e["detail_json"] or "{}"),
                      "this_conversation": e["conversation_id"] in (conv_id, None)} for e in events],
        "writes": db.all("SELECT kind, status, attempts, http_status, idem_key, updated_at FROM actions WHERE conversation_id=? ORDER BY id", (conv_id,)),
        "bookable_dates": [d.isoformat() for d in timeutil.bookable_dates()],
        "chat_url": f"/chat/{conv_id}",
    }


@app.post("/api/ops/conversations/{conv_id}/takeover", dependencies=OPS)
async def ops_takeover(conv_id: str):
    conv = await agent.takeover(conv_id)
    return {"mode": conv["mode"]}


@app.post("/api/ops/conversations/{conv_id}/release", dependencies=OPS)
async def ops_release(conv_id: str):
    conv = await agent.release(conv_id)
    return {"mode": conv["mode"], "status": conv["status"]}


@app.post("/api/ops/conversations/{conv_id}/messages", dependencies=OPS)
async def ops_send(conv_id: str, body: TextIn):
    return await agent.ops_message(conv_id, body.text)


class ActionIn(BaseModel):
    kind: str
    date: Optional[str] = None
    slot: Optional[str] = None
    line1: Optional[str] = None
    landmark: Optional[str] = None
    city: Optional[str] = None
    pincode: Optional[str] = None
    reason: Optional[str] = None
    notify_customer: bool = True


@app.post("/api/ops/conversations/{conv_id}/actions", dependencies=OPS)
async def ops_do_action(conv_id: str, body: ActionIn):
    return await agent.ops_action(conv_id, body.kind, body.model_dump())


@app.get("/api/ops/metrics", dependencies=OPS)
async def ops_metrics():
    return services.metrics()


@app.get("/api/ops/queue", dependencies=OPS)
async def ops_queue(limit: int = Query(50, le=200)):
    """NDRs we know about that have not been contacted yet (auto-start is capped by AUTO_START_LIMIT)."""
    rows = db.all(
        "SELECT s.id, s.awb, s.brand, s.reason_code, s.city, s.attempted_at, s.preferred_language FROM shipments s"
        " WHERE NOT EXISTS (SELECT 1 FROM conversations c WHERE c.shipment_id = s.id) ORDER BY s.id LIMIT ?", (limit,))
    total = db.scalar("SELECT COUNT(*) FROM shipments s WHERE NOT EXISTS (SELECT 1 FROM conversations c WHERE c.shipment_id = s.id)")
    return {"queue": rows, "total": total}


@app.post("/api/ops/queue/{shipment_id}/start", dependencies=OPS)
async def ops_start(shipment_id: int):
    conv = await agent.start_conversation(shipment_id, "manual")
    return {"conversation_id": conv["id"]}


class SimulateIn(BaseModel):
    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    language: Optional[str] = None
    customer_name: str = "Test Customer"


@app.post("/api/ops/simulate", dependencies=OPS)
async def ops_simulate(body: SimulateIn):
    """Create a fresh NDR in the TMS sandbox (POST /v1/sandbox/ndr) and open its conversation."""
    tenant_id = default_tenant()
    if not tenant_id:
        raise HTTPException(400, "TMS_API_KEY is not configured")
    client = tms.get_client(tenant_id)
    try:
        created = await client.create_sandbox_ndr(body.reason_code, body.language, body.customer_name)
    except tms.TMSRejected as exc:
        raise HTTPException(400, f"TMS rejected the request (status {exc.status})")
    except tms.TMSUnavailable:
        raise HTTPException(503, "TMS unavailable; try again")
    inner = created.get("data") if isinstance(created, dict) and isinstance(created.get("data"), dict) else created
    ndr = tms.normalize_ndr(inner) if isinstance(inner, dict) else None
    if ndr and not ndr.get("reason_code"):
        ndr = await client.get_ndr_by_awb(ndr["awb"]) or ndr
    if not ndr:
        raise HTTPException(502, "TMS created the NDR but the response had no AWB we could read")
    shipment_id, _ = agent.ingest_ndr(tenant_id, ndr, "manual")
    conv = await agent.start_conversation(shipment_id, "manual")
    return {"conversation_id": conv["id"], "awb": ndr["awb"]}


@app.post("/api/ops/poll", dependencies=OPS)
async def ops_poll_now():
    tenant_id = default_tenant()
    if not tenant_id:
        raise HTTPException(400, "TMS_API_KEY is not configured")
    asyncio.create_task(services.poll_once(tenant_id))
    return {"started": True}


@app.get("/api/ops/tms/{conv_id}", dependencies=OPS)
async def ops_tms_view(conv_id: str):
    """What the TMS itself says about the shipment right now (status + its own timeline)."""
    conv = agent.load_conv(conv_id)
    try:
        return {"tms": await tms.get_client(conv["tenant_id"]).get_shipment(conv["awb"])}
    except tms.TMSError as exc:
        raise HTTPException(503, f"TMS did not answer ({type(exc).__name__})")


@app.get("/api/ops/brands", dependencies=OPS)
async def ops_brands():
    return brands.load(force=True)


@app.get("/api/ops/llm-audit", dependencies=OPS)
async def ops_llm_audit(limit: int = Query(30, le=200)):
    """The exact (masked) text that was sent to the LLM, for the legal/PII audit."""
    return {"calls": db.all("SELECT conversation_id, model, prompt_masked, response, prompt_tokens, completion_tokens,"
                            " cost_inr, latency_ms, ok, error, created_at FROM llm_calls ORDER BY id DESC LIMIT ?", (limit,))}


# ============================================================================= TMS webhook

@app.post("/api/webhooks/tms")
async def tms_webhook(request: Request, secret: str = ""):
    if settings.webhook_secret and not hmac.compare_digest(secret, settings.webhook_secret):
        raise HTTPException(401, "bad secret")
    tenant_id = default_tenant()
    try:
        body = await request.json()
    except ValueError:
        body = None
    ndrs = services.webhook_ndrs(body)
    if tenant_id:
        for n in ndrs:
            if not n.get("reason_code"):
                # thin event: fetch the full NDR. Scheduled so the webhook returns fast.
                asyncio.create_task(_fetch_and_ingest(tenant_id, n["awb"]))
            else:
                await services.on_ndr(tenant_id, n, "webhook")
    return {"received": len(ndrs)}


async def _fetch_and_ingest(tenant_id: str, awb: str) -> None:
    try:
        ndr = await tms.get_client(tenant_id).get_ndr_by_awb(awb)
        if ndr:
            await services.on_ndr(tenant_id, ndr, "webhook")
    except tms.TMSError as exc:
        log.warning("webhook follow-up fetch failed: %s (the poller will pick it up)", type(exc).__name__)


# ============================================================================= pages

@app.get("/healthz")
async def healthz():
    return {"ok": True, "time": db.now(), "eval_hooks": settings.eval_hooks_enabled, "llm": settings.llm_enabled,
            "nlu_mode": settings.nlu_mode, "tms_key_configured": bool(settings.tms_api_key)}


@app.get("/")
async def root():
    return RedirectResponse("/console")


@app.get("/console")
async def console_page():
    return FileResponse(os.path.join(STATIC, "console.html"))


@app.get("/chat/{conv_id}")
async def chat_page(conv_id: str):
    return FileResponse(os.path.join(STATIC, "chat.html"))
