"""Background work: NDR polling (the webhook drops events), reminder timers, outbox retries, metrics."""
from __future__ import annotations

import asyncio
import logging
import statistics
from typing import Any, Optional

from . import agent, db, timeutil, tms
from .config import settings

log = logging.getLogger("services")


# ----------------------------------------------------------------------------- NDR intake

def auto_started_count() -> int:
    return db.scalar("SELECT COUNT(*) FROM conversations WHERE source IN ('poll','webhook')") or 0


async def on_ndr(tenant_id: str, n: dict, source: str) -> tuple[bool, Optional[str]]:
    """Called for every NDR from the poller or the webhook. Dedupes on (awb, ndr_id), then contacts the customer."""
    shipment_id, is_new = agent.ingest_ndr(tenant_id, n, source)
    if not is_new or not settings.auto_start:
        return is_new, None
    if auto_started_count() >= settings.auto_start_limit:
        return is_new, None                          # stays in the console's "not contacted yet" queue
    conv = await agent.start_conversation(shipment_id, source)
    return is_new, conv["id"]


async def poll_once(tenant_id: str) -> dict:
    """Walk every page of open NDRs at LOW priority, so live conversations always get the rate-limit budget."""
    client = tms.get_client(tenant_id)
    page: Optional[int] = 1
    seen = new = pages = 0
    while page and pages < 200:
        items, next_page = await client.list_ndr_page("open", page, 50, low=True)
        pages += 1
        for n in items:
            seen += 1
            is_new, _ = await on_ndr(tenant_id, n, "poll")
            new += int(is_new)
        page = next_page if next_page and next_page != page else None
    db.kv_set("last_poll", f"{db.now()}|pages={pages}|seen={seen}|new={new}")
    return {"pages": pages, "seen": seen, "new": new}


async def poll_loop(tenant_id: str) -> None:
    while True:
        try:
            result = await poll_once(tenant_id)
            log.info("poll done: %s", result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the loop must survive anything
            log.warning("poll failed: %s", type(exc).__name__)
            db.kv_set("last_poll_error", f"{db.now()}|{type(exc).__name__}")
        await asyncio.sleep(settings.poll_interval_sec)


async def timer_loop() -> None:
    while True:
        try:
            await agent.run_timers()
            await agent.retry_pending_actions()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("timer loop error: %s", type(exc).__name__)
        await asyncio.sleep(15)


async def register_webhook(tenant_id: str) -> None:
    """Best effort. Polling is the source of truth; the webhook only makes first contact faster."""
    if not settings.public_base_url:
        return
    url = f"{settings.public_base_url}/api/webhooks/tms?secret={settings.webhook_secret}"
    if db.kv_get("webhook_registered") == settings.public_base_url:
        return
    try:
        await tms.get_client(tenant_id).register_webhook(url)
        db.kv_set("webhook_registered", settings.public_base_url)
        log.info("webhook registered")
    except Exception as exc:  # noqa: BLE001
        log.warning("webhook registration failed: %s", type(exc).__name__)


def webhook_ndrs(body: Any) -> list[dict]:
    """Pull NDR objects out of a webhook body whose exact shape we have not seen yet."""
    candidates: list[Any] = []
    if isinstance(body, dict):
        for key in ("data", "ndr", "payload", "event", "object"):
            if isinstance(body.get(key), (dict, list)):
                candidates.append(body[key])
        candidates.append(body)
    elif isinstance(body, list):
        candidates.append(body)
    out: list[dict] = []
    for cand in candidates:
        for item in (cand if isinstance(cand, list) else [cand]):
            n = tms.normalize_ndr(item) if isinstance(item, dict) else None
            if n and not any(o["awb"] == n["awb"] and o["ndr_id"] == n["ndr_id"] for o in out):
                out.append(n)
        if out:
            break
    return out


# ----------------------------------------------------------------------------- metrics

def _minutes(a: Optional[str], b: Optional[str]) -> Optional[float]:
    da, dbb = timeutil.parse_iso(a), timeutil.parse_iso(b)
    if not da or not dbb:
        return None
    return (dbb - da).total_seconds() / 60.0


def metrics(tenant_id: Optional[str] = None) -> dict:
    where, params = ("WHERE c.tenant_id = ?", [tenant_id]) if tenant_id else ("", [])
    rows = db.all(
        "SELECT c.id, c.status, c.outcome, c.mode, c.created_at, c.first_reply_at, c.resolved_at, c.language,"
        " c.handoff_reason, s.reason_code, s.brand, s.attempted_at FROM conversations c"
        f" JOIN shipments s ON s.id = c.shipment_id {where}", params)
    rows = [r for r in rows if r["handoff_reason"] != "superseded"]
    contacted = len(rows)
    rescued = [r for r in rows if r["outcome"] in agent.RESCUE_OUTCOMES]
    resolved = [r for r in rows if r["outcome"] in agent.RESCUE_OUTCOMES + ("rto_confirmed",)]
    times = [m for m in (_minutes(r["created_at"], r["resolved_at"]) for r in resolved) if m is not None]
    contact_delay = [m for m in (_minutes(r["attempted_at"], r["created_at"]) for r in rows) if m is not None and m >= 0]
    conv_ids = {r["id"] for r in rows}
    llm_rows = db.all("SELECT conversation_id, cost_inr, ok FROM llm_calls")
    if tenant_id:
        llm_rows = [l for l in llm_rows if l["conversation_id"] in conv_ids]
    llm_cost = sum(l["cost_inr"] or 0 for l in llm_rows)
    outbound = db.scalar(
        "SELECT COUNT(*) FROM messages m JOIN conversations c ON c.id = m.conversation_id"
        f" WHERE m.sender IN ('agent','ops') {'AND c.tenant_id = ?' if tenant_id else ''}", params) or 0
    message_cost = outbound * settings.message_cost_inr
    total_cost = llm_cost + message_cost

    def breakdown(key: str) -> dict:
        out: dict[str, dict] = {}
        for r in rows:
            bucket = out.setdefault(r[key] or "unknown", {"contacted": 0, "rescued": 0})
            bucket["contacted"] += 1
            bucket["rescued"] += int(r["outcome"] in agent.RESCUE_OUTCOMES)
        return out

    writes = {r["status"]: r["n"] for r in db.all(
        "SELECT status, COUNT(*) AS n FROM actions " + ("WHERE tenant_id = ? " if tenant_id else "") + "GROUP BY status", params)}
    return {
        "ndr_seen": db.scalar("SELECT COUNT(*) FROM shipments " + ("WHERE tenant_id = ?" if tenant_id else ""), params) or 0,
        "contacted": contacted,
        "replied": sum(1 for r in rows if r["first_reply_at"]),
        "resolved": len(resolved),
        "rescued": len(rescued),
        "rescued_pct": round(100.0 * len(rescued) / contacted, 1) if contacted else 0.0,
        "rto_confirmed": sum(1 for r in rows if r["outcome"] == "rto_confirmed"),
        "opted_out": sum(1 for r in rows if r["outcome"] == "opted_out"),
        "closed_abuse": sum(1 for r in rows if r["outcome"] == "closed_abuse"),
        "waiting_for_ops": sum(1 for r in rows if r["status"] == "handoff"),
        "human_mode": sum(1 for r in rows if r["mode"] == "human"),
        "median_minutes_to_resolve": round(statistics.median(times), 1) if times else None,
        "median_minutes_ndr_to_first_message": round(statistics.median(contact_delay), 1) if contact_delay else None,
        "llm_calls": len(llm_rows),
        "llm_cost_inr": round(llm_cost, 4),
        "message_cost_inr": round(message_cost, 4),
        "cost_per_rescued_inr": round(total_cost / len(rescued), 4) if rescued else None,
        "tms_writes": writes,
        "by_reason": breakdown("reason_code"),
        "by_language": breakdown("language"),
        "last_poll": db.kv_get("last_poll"),
    }
