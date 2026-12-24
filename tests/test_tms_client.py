"""The TMS client against failures: 500s, 429 + Retry-After, pagination, and lost write responses."""
import asyncio
import json

import httpx

from app import db, tms
from tests.conftest import run


def make_client(handler, limiter=None):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        await asyncio.sleep(0)

    client = tms.TMSClient("t1", "secret-key", base_url="http://tms.test", transport=httpx.MockTransport(handler),
                           limiter=limiter or tms.RateLimiter(1000), sleep=sleep)
    return client, slept


def test_retries_500_with_growing_backoff_then_succeeds():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500) if len(calls) < 4 else httpx.Response(200, json={"awb": "A1", "status": "x"})

    client, slept = make_client(handler)
    assert run(client.request("GET", "/v1/shipments/A1"))["awb"] == "A1"
    assert len(calls) == 4 and len(slept) == 3 and slept[0] < slept[1] < slept[2]
    assert calls[0].headers["authorization"] == "Bearer secret-key"


def test_429_waits_for_retry_after_and_blocks_the_shared_limiter():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "7"}) if len(calls) == 1 else httpx.Response(200, json={})

    waits = []
    now = [0.0]

    async def fake_sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    limiter = tms.RateLimiter(1000, clock=lambda: now[0], sleep=fake_sleep)
    client, _ = make_client(handler, limiter)
    run(client.request("GET", "/v1/ndr"))
    assert len(calls) == 2 and 6.9 <= sum(waits) <= 7.5


def test_4xx_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(422, json={"detail": "bad date"})

    client, _ = make_client(handler)
    try:
        run(client.request("POST", "/v1/shipments/A1/reattempt", json_body={}))
        raise AssertionError("expected TMSRejected")
    except tms.TMSRejected as exc:
        assert exc.status == 422 and len(calls) == 1


def test_pagination_follows_next_page_until_null():
    def handler(request):
        page = int(request.url.params["page"])
        rows = [{"awb": f"A{page}{i}", "ndr_id": f"N{page}{i}", "reason_code": "ADDRESS_ISSUE"} for i in range(2)]
        return httpx.Response(200, json={"data": rows, "next_page": page + 1 if page < 3 else None})

    client, _ = make_client(handler)

    async def walk():
        page, seen = 1, []
        while page:
            items, page = await client.list_ndr_page("open", page)
            seen += [i["awb"] for i in items]
        return seen

    assert len(run(walk())) == 6


def test_lost_response_does_not_double_book():
    """The write succeeds on the server but the response is lost. The retry carries the SAME
    Idempotency-Key, so the server dedupes: exactly one booking exists."""
    bookings, keys_seen, replies = [], [], {}

    def handler(request):
        key = request.headers.get("Idempotency-Key")
        keys_seen.append(key)
        if key in replies:
            return httpx.Response(200, json=replies[key])
        bookings.append(json.loads(request.content))
        replies[key] = {"ok": True}
        if len(bookings) == 1:
            raise httpx.ReadTimeout("response lost")
        return httpx.Response(200, json={"ok": True})

    client, _ = make_client(handler)
    payload = {"date": "2026-12-22", "slot": "evening", "note": "x"}
    result = run(client.write("reattempt", "A1", "N1", payload, "conv1"))
    assert result.status == "ok" and len(bookings) == 1
    assert len(keys_seen) == 2 and keys_seen[0] == keys_seen[1] and keys_seen[0]
    # asking again for the same logical action does not even reach the TMS
    again = run(client.write("reattempt", "A1", "N1", payload, "conv1"))
    assert again.deduped and len(keys_seen) == 2 and len(bookings) == 1


def test_key_is_saved_before_sending_and_reused_by_the_outbox_after_total_failure():
    keys_seen = []
    healthy = [False]

    def handler(request):
        keys_seen.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(200, json={"ok": True}) if healthy[0] else httpx.Response(503)

    client, _ = make_client(handler)
    result = run(client.write("rto", "A2", "N2", {"reason": "customer_refused"}, None, budget_sec=5))
    assert result.status == "pending"
    row = db.one("SELECT * FROM actions WHERE awb='A2'")
    assert row["status"] == "pending" and row["idem_key"] == keys_seen[0]
    healthy[0] = True
    assert run(client.send_action(row, budget_sec=5)).status == "ok"
    assert len(set(keys_seen)) == 1
    assert db.one("SELECT status FROM actions WHERE awb='A2'")["status"] == "succeeded"


def test_idempotency_key_is_deterministic_and_payload_sensitive():
    a = tms.make_idem_key("t", "A", "N", "reattempt", {"date": "2026-12-22", "slot": "evening"})
    b = tms.make_idem_key("t", "A", "N", "reattempt", {"slot": "evening", "date": "2026-12-22"})
    c = tms.make_idem_key("t", "A", "N", "reattempt", {"date": "2026-12-23", "slot": "evening"})
    assert a == b and a != c


def test_low_priority_polling_cannot_use_the_interactive_reserve():
    now = [0.0]

    async def fake_sleep(seconds):
        now[0] += seconds

    limiter = tms.RateLimiter(10, window=60, reserve=4, clock=lambda: now[0], sleep=fake_sleep)

    async def scenario():
        for _ in range(6):
            await limiter.acquire(low=True)       # poller takes all it is allowed
        t0 = now[0]
        for _ in range(4):
            await limiter.acquire()               # live conversations still go through immediately
        assert now[0] == t0
        await limiter.acquire(low=True)           # the poller has to wait for the window to move
        assert now[0] - t0 >= 59

    run(scenario())


def test_never_more_than_limit_in_any_window():
    now = [0.0]
    stamps = []

    async def fake_sleep(seconds):
        now[0] += seconds

    limiter = tms.RateLimiter(27, window=60, clock=lambda: now[0], sleep=fake_sleep)

    async def scenario():
        for _ in range(100):
            await limiter.acquire()
            stamps.append(now[0])

    run(scenario())
    for i, t in enumerate(stamps):
        assert sum(1 for s in stamps[i:] if s - t < 60) <= 27


def test_response_shape_tolerance():
    pack_shape = {"ndr_id": "N1", "awb": "A1", "brand": "Plum", "reason_code": "COD_NOT_READY", "payment_mode": "COD",
                  "cod_amount": 749, "customer": {"name": "Sneha", "phone": "9215336851", "preferred_language": "hi"},
                  "address": {"line1": "332, Gandhi Nagar", "city": "Delhi", "pincode": "110033"}, "items": []}
    n = tms.normalize_ndr(pack_shape)
    assert (n["awb"], n["reason_code"], n["phone"], n["city"], n["preferred_language"]) == ("A1", "COD_NOT_READY", "9215336851", "Delhi", "hi")
    nested = {"awb": "A1", "status": "ndr", "ndr": {"id": "N9", "reason_code": "address_issue"}, "customer": {"name": "X"}}
    assert tms.normalize_ndr(nested)["ndr_id"] == "N9" and tms.normalize_ndr(nested)["reason_code"] == "ADDRESS_ISSUE"
    assert tms.extract_list({"items": [pack_shape]}) and tms.extract_list([pack_shape]) and tms.extract_list(pack_shape)
    assert tms.extract_next_page({"pagination": {"next_page": 3}}) == 3 and tms.extract_next_page({"next_page": None}) is None
    assert tms.parse_serviceable({"serviceable": False}) is False and tms.parse_serviceable({"data": {"is_serviceable": True}}) is True
    assert tms.parse_serviceable({"status": "unserviceable"}) is False and tms.parse_serviceable({"x": 1}) is None
