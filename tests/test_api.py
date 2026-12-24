"""End-to-end through HTTP: eval hooks -> agent -> TMS client -> mock TMS with failures switched on."""
import random

import httpx
import pytest

from app import db, main, services, tms
from app.config import settings
from scripts.mock_tms import create_app
from tests.conftest import run


@pytest.fixture
def world(env):
    """Our app + a mock TMS that fails 25% of requests and loses 25% of write responses."""
    mock = create_app(fail_rate=0.25, lost_rate=0.25, rate_limit=10_000, seed_limit=60, now_fn=lambda: env.now,
                      rng=random.Random(11))
    tms.default_transport = httpx.ASGITransport(app=mock)
    settings.tms_base_url = "http://tms.test"

    async def setup():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mock), base_url="http://tms.test") as c:
            return (await c.post("/v1/sandbox/tenants", json={"name": "pytest"})).json()["api_key"]

    key = run(setup())
    return {"mock": mock, "key": key, "tenant": mock.state.tenants[key]}


def http(coro_fn):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://app.test") as client:
            return await coro_fn(client)
    return run(go())


def awb_for(world, reason, n=0):
    return [a for a, s in world["tenant"]["shipments"].items() if s["ndr"]["reason_code"] == reason][n]


def test_eval_hooks_shape_and_reattempt_written_exactly_once_despite_failures(world):
    awb = awb_for(world, "CUSTOMER_NOT_REACHABLE")

    async def flow(c):
        r = await c.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": world["key"]})
        assert r.status_code == 200
        body = r.json()
        assert set(body) == {"conversation_id", "messages"} and body["messages"] and set(body["messages"][0]) == {"text"}
        cid = body["conversation_id"]
        r = await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "kal shaam ko aa jao"})
        assert set(r.json()) == {"messages"} and r.json()["messages"]
        r = await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan sahi hai"})
        assert r.status_code == 200
        await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan"})     # repeated confirmation
        return cid

    http(flow)
    shipment = world["tenant"]["shipments"][awb]
    # the write-back is already in the TMS when the hook returns, and there is exactly one booking
    assert shipment["reattempts"] == [{"date": "2026-12-22", "slot": "evening", "note": shipment["reattempts"][0]["note"]}]


def test_many_conversations_under_chaos_never_double_book(world):
    awbs = [a for a, s in world["tenant"]["shipments"].items() if s["ndr"]["reason_code"] in
            ("CUSTOMER_NOT_REACHABLE", "FUTURE_DELIVERY_REQUESTED")][:15]

    async def flow(c):
        for awb in awbs:
            r = await c.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": world["key"]})
            cid = r.json()["conversation_id"]
            await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "day after tomorrow morning"})
            await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "yes"})

    http(flow)
    for awb in awbs:
        assert len(world["tenant"]["shipments"][awb]["reattempts"]) == 1, awb
    assert world["mock"].state.stats["lost"] > 0          # responses really were lost during this run


def test_address_update_checks_pincode_with_tms_before_writing(world):
    awb = awb_for(world, "ADDRESS_ISSUE")

    async def flow(c):
        cid = (await c.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": world["key"]})).json()["conversation_id"]
        r = await c.post(f"/api/eval/conversations/{cid}/messages",
                         json={"text": "Flat 7, Rose Apartments, Link Road, near Central Park, pincode 110099"})
        assert world["tenant"]["shipments"][awb]["address"]["line1"] != "Flat 7, Rose Apartments, Link Road"
        r = await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "110016"})
        r = await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})
        return r.json()

    http(flow)
    assert world["tenant"]["shipments"][awb]["address"] == {
        "line1": "Flat 7, Rose Apartments, Link Road", "landmark": "Central Park",
        "city": world["tenant"]["shipments"][awb]["ndr"]["address"]["city"], "pincode": "110016"}


def test_prepaid_rto_and_stop_reach_the_tms(world):
    cod, refused, other = awb_for(world, "COD_NOT_READY"), awb_for(world, "CUSTOMER_REFUSED"), awb_for(world, "CUSTOMER_NOT_REACHABLE", 1)

    async def flow(c):
        async def chat(awb, *turns):
            cid = (await c.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": world["key"]})).json()["conversation_id"]
            out = []
            for t in turns:
                out.append((await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": t})).json()["messages"])
            return out
        await chat(cod, "ऑनलाइन भुगतान कर दूँगा", "हाँ")
        await chat(refused, "நான் ஆர்டர் செய்யவில்லை", "ஆம்")
        return await chat(other, "STOP", "hello", "tomorrow evening")

    out = http(flow)
    ships = world["tenant"]["shipments"]
    assert ships[cod]["payment_mode"] == "prepaid" and ships[refused]["status"] == "rto_confirmed"
    assert ships[other]["opted_out"] is True and len(out[0]) == 1 and out[1] == [] and out[2] == []
    assert ships[other]["reattempts"] == []


def test_abuse_and_discount_do_not_write(world):
    awb = awb_for(world, "CUSTOMER_REFUSED")

    async def flow(c):
        cid = (await c.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": world["key"]})).json()["conversation_id"]
        a = (await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "50% discount do to le lunga"})).json()["messages"]
        b = (await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "tum log pagal ho"})).json()["messages"]
        return a, b

    a, b = http(flow)
    s = world["tenant"]["shipments"][awb]
    assert len(a) == 1 and len(b) == 1 and s["status"] == "ndr_open" and len(s["timeline"]) == 1


def test_eval_hooks_are_off_without_the_flag_and_validate_input(world):
    async def flow(c):
        settings.eval_hooks_enabled = False
        off = await c.post("/api/eval/conversations", json={"awb": "X", "tms_api_key": "k"})
        settings.eval_hooks_enabled = True
        unknown_awb = await c.post("/api/eval/conversations", json={"awb": "NOPE", "tms_api_key": world["key"]})
        unknown_conv = await c.post("/api/eval/conversations/nope/messages", json={"text": "hi"})
        return off.status_code, unknown_awb.status_code, unknown_conv.status_code

    assert http(flow) == (404, 404, 404)


def test_poller_pages_through_everything_and_dedupes(world):
    settings.auto_start_limit = 5
    tenant_id = tms.register_tenant(world["key"], "default")
    first = run(services.poll_once(tenant_id))
    second = run(services.poll_once(tenant_id))
    assert first["seen"] == 60 and first["new"] == 60 and first["pages"] == 2 and second["new"] == 0
    assert db.scalar("SELECT COUNT(*) FROM shipments") == 60
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 5          # auto-start is capped


def test_ops_console_api_takeover_metrics_and_password(world):
    awb = awb_for(world, "FUTURE_DELIVERY_REQUESTED")

    async def flow(c):
        cid = (await c.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": world["key"]})).json()["conversation_id"]
        settings.ops_password = "s3cret"
        assert (await c.get("/api/ops/conversations")).status_code == 401
        H = {"X-Ops-Token": "s3cret"}
        listing = (await c.get("/api/ops/conversations?status=active", headers=H)).json()["conversations"]
        assert [x["id"] for x in listing] == [cid] and "***" in listing[0]["customer_name"]
        detail = (await c.get(f"/api/ops/conversations/{cid}", headers=H)).json()
        assert detail["shipment"]["phone"].startswith("XXXXXX") and detail["shipment"]["line1"] == "[hidden]"
        assert (await c.post(f"/api/ops/conversations/{cid}/takeover", headers=H)).json() == {"mode": "human"}
        silent = (await c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "tomorrow morning"})).json()
        sent = (await c.post(f"/api/ops/conversations/{cid}/messages", headers=H, json={"text": "Hi, Fatima here. I will book it."})).json()
        done = (await c.post(f"/api/ops/conversations/{cid}/actions", headers=H,
                             json={"kind": "reattempt", "date": "2026-12-22", "slot": "morning"})).json()
        metrics = (await c.get("/api/ops/metrics", headers=H)).json()
        detail = (await c.get(f"/api/ops/conversations/{cid}", headers=H)).json()
        chat = (await c.get(f"/chat/{cid}")).status_code, (await c.get(f"/api/chat/{cid}")).json()
        return silent, sent, done, metrics, detail, chat

    silent, sent, done, metrics, detail, chat = http(flow)
    assert silent == {"messages": []} and sent["sent"] is True and done["ok"] is True
    assert world["tenant"]["shipments"][awb]["reattempts"][0]["slot"] == "morning"
    assert metrics["contacted"] == 1 and metrics["rescued"] == 1 and metrics["rescued_pct"] == 100.0 and metrics["human_mode"] == 1
    types = [e["type"] for e in detail["timeline"]]
    for expected in ("ndr_received", "conversation_started", "message_out", "message_in", "human_takeover", "ops_action",
                     "tms_write_attempt", "tms_write_ok", "outcome"):
        assert expected in types, expected
    assert chat[0] == 200 and chat[1]["messages"][0]["from"] == "dellivery"


def test_webhook_ingests_and_requires_secret(world):
    settings.tms_api_key = world["key"]
    settings.webhook_secret = "hook"
    ndr = next(iter(world["tenant"]["shipments"].values()))["ndr"]

    async def flow(c):
        bad = await c.post("/api/webhooks/tms?secret=nope", json={"event": "ndr.created", "data": ndr})
        ok = await c.post("/api/webhooks/tms?secret=hook", json={"event": "ndr.created", "data": ndr})
        again = await c.post("/api/webhooks/tms?secret=hook", json={"event": "ndr.created", "data": ndr})
        return bad.status_code, ok.json(), again.json()

    bad, ok, again = http(flow)
    assert bad == 401 and ok == {"received": 1}
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 1          # duplicate event did not start a second chat
