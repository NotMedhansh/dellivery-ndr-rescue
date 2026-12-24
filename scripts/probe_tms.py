"""Probe the real TMS sandbox to learn its response formats (the docs do not show them).

    python -m scripts.probe_tms --create-tenant     # once: creates your key and saves it to .env (never printed)
    python -m scripts.probe_tms                     # read-only probe (about 7 requests)
    python -m scripts.probe_tms --writes            # also exercises every write on a FRESH sandbox NDR

The key is read from the TMS_API_KEY environment variable (or .env). It is never printed or written to the
output. Results go to probe_output.json with phone numbers, names and address lines masked, so the file is
safe to paste into a chat. Compare it with the "RESPONSE PARSING" section of app/tms.py.

--writes only touches a brand-new NDR created through POST /v1/sandbox/ndr, never a seeded shipment.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import timedelta
from typing import Any, Optional

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import pii, timeutil, tms  # noqa: E402
from app.config import settings  # noqa: E402

OUT = "probe_output.json"
results: list[dict] = []


def redact(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value]
    if isinstance(value, str):
        low = key.lower()
        if "key" in low or "token" in low or "secret" in low:
            return "[REDACTED]"
        if "phone" in low or "mobile" in low:
            return pii.mask_phone(value)
        if low in ("name", "customer_name"):
            return pii.mask_name(value)
        if low in ("line1", "line2", "landmark", "address_line1"):
            return "[address]"
    return value


def call(client: httpx.Client, label: str, method: str, path: str, **kwargs: Any) -> Optional[Any]:
    """One request with a small retry on 5xx and a wait on 429. Everything is recorded."""
    headers = kwargs.pop("headers", {})
    for attempt in range(1, 6):
        try:
            resp = client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            print(f"  {label}: network error {type(exc).__name__} (attempt {attempt})")
            time.sleep(2)
            continue
        try:
            body: Any = resp.json()
        except ValueError:
            body = {"_non_json_body": resp.text[:300]}
        entry = {"label": label, "request": f"{method} {path}", "params": kwargs.get("params"),
                 "request_body": redact(kwargs.get("json")), "sent_idempotency_key": bool(headers.get("Idempotency-Key")),
                 "attempt": attempt, "status": resp.status_code,
                 "headers": {k: v for k, v in resp.headers.items() if k.lower() in ("retry-after", "content-type", "x-ratelimit-remaining", "x-ratelimit-limit", "x-ratelimit-reset", "idempotent-replayed")},
                 "body": redact(body)}
        results.append(entry)
        print(f"  {label}: HTTP {resp.status_code} (attempt {attempt})")
        if resp.status_code == 429:
            wait = float(resp.headers.get("Retry-After", "5") or 5)
            print(f"    rate limited; waiting {wait:.0f}s")
            time.sleep(min(wait, 65))
            continue
        if resp.status_code >= 500:
            time.sleep(1.5 * attempt)
            continue
        return body
    return None


def create_tenant(name: str) -> None:
    if settings.tms_api_key:
        print("TMS_API_KEY is already set; not creating another tenant.")
        return
    resp = httpx.post(settings.tms_base_url + "/v1/sandbox/tenants", json={"name": name}, timeout=30)
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    key = None
    for holder in (body, body.get("data") if isinstance(body.get("data"), dict) else {}, body.get("tenant") if isinstance(body.get("tenant"), dict) else {}):
        for field in ("api_key", "key", "token", "apiKey", "secret"):
            if isinstance(holder.get(field), str):
                key = holder[field]
    results.append({"label": "create tenant", "request": "POST /v1/sandbox/tenants", "status": resp.status_code, "body": redact(body)})
    if not key:
        print(f"HTTP {resp.status_code}. Could not find the key in the response; field names seen: {sorted(body)}")
        print("Open probe_output.json to see the (redacted) shape, then set TMS_API_KEY in .env by hand.")
        return
    with open(".env", "a", encoding="utf-8") as fh:
        fh.write(f"\nTMS_API_KEY={key}\n")
    print("Tenant created. The key was appended to .env as TMS_API_KEY (not shown here). Keep .env out of git.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--create-tenant", action="store_true")
    parser.add_argument("--name", default="ndr-rescue")
    parser.add_argument("--writes", action="store_true", help="also test write endpoints on a fresh sandbox NDR")
    args = parser.parse_args()
    try:
        if args.create_tenant:
            create_tenant(args.name)
            return
        if not settings.tms_api_key:
            sys.exit("TMS_API_KEY is not set. Run: python -m scripts.probe_tms --create-tenant")
        client = httpx.Client(base_url=settings.tms_base_url, timeout=30,
                              headers={"Authorization": f"Bearer {settings.tms_api_key}"})
        print("Read-only probe")
        page = call(client, "ndr list page 1", "GET", "/v1/ndr", params={"status": "open", "page": 1, "per_page": 2})
        items = tms.extract_list(page)
        print(f"    parsed {len(items)} NDRs; next_page -> {tms.extract_next_page(page)!r}")
        first = tms.normalize_ndr(items[0]) if items else None
        if first:
            print(f"    normalised fields found: {sorted(k for k, v in first.items() if v not in (None, '', []) and k != 'raw')}")
            one = call(client, "ndr by awb", "GET", "/v1/ndr", params={"awb": first["awb"]})
            print(f"    ?awb= returned {len(tms.extract_list(one))} item(s)")
            call(client, "shipment", "GET", f"/v1/shipments/{first['awb']}")
            if first["pincode"]:
                body = call(client, "pincode (shipment's own)", "GET", f"/v1/pincodes/{first['pincode']}")
                print(f"    parse_serviceable -> {tms.parse_serviceable(body)!r}")
        body = call(client, "pincode 999999", "GET", "/v1/pincodes/999999")
        print(f"    parse_serviceable -> {tms.parse_serviceable(body)!r} (None here means: adjust parse_serviceable)")
        call(client, "pincode malformed", "GET", "/v1/pincodes/12345")
        call(client, "closed ndr page", "GET", "/v1/ndr", params={"status": "closed", "page": 1, "per_page": 1})

        if args.writes:
            print("Write probe on a fresh sandbox NDR")
            made = call(client, "create sandbox ndr", "POST", "/v1/sandbox/ndr",
                        json={"reason_code": "ADDRESS_ISSUE", "language": "en", "customer_name": "Probe Test"})
            inner = made.get("data") if isinstance(made, dict) and isinstance(made.get("data"), dict) else made
            fresh = tms.normalize_ndr(inner) if isinstance(inner, dict) else None
            if not fresh:
                print("    could not read an AWB from the response; stopping the write probe")
            else:
                awb = fresh["awb"]
                dates = timeutil.bookable_dates("evening")
                good = (dates[1] if len(dates) > 1 else dates[0]).isoformat()
                today = timeutil.today_ist()
                sunday = today + timedelta(days=(6 - today.weekday()) % 7)
                key = "probe-" + awb + "-reattempt"
                body = {"date": good, "slot": "evening", "note": "probe"}
                call(client, "reattempt (valid)", "POST", f"/v1/shipments/{awb}/reattempt", json=body, headers={"Idempotency-Key": key})
                call(client, "reattempt (SAME key again: how does dedupe look?)", "POST", f"/v1/shipments/{awb}/reattempt", json=body, headers={"Idempotency-Key": key})
                call(client, "reattempt (Sunday: error shape)", "POST", f"/v1/shipments/{awb}/reattempt",
                     json={"date": sunday.isoformat(), "slot": "morning", "note": "probe"}, headers={"Idempotency-Key": key + "-sun"})
                call(client, "reattempt (10 days ahead: error shape)", "POST", f"/v1/shipments/{awb}/reattempt",
                     json={"date": (today + timedelta(days=10)).isoformat(), "slot": "morning", "note": "probe"}, headers={"Idempotency-Key": key + "-far"})
                call(client, "address (bad pincode: error shape)", "POST", f"/v1/shipments/{awb}/address",
                     json={"line1": "1, Probe Street", "landmark": "Probe Park", "city": fresh["city"], "pincode": "999999"}, headers={"Idempotency-Key": "probe-" + awb + "-addr-bad"})
                call(client, "address (valid)", "POST", f"/v1/shipments/{awb}/address",
                     json={"line1": "1, Probe Street", "landmark": "Probe Park", "city": fresh["city"], "pincode": fresh["pincode"]}, headers={"Idempotency-Key": "probe-" + awb + "-addr"})
                call(client, "payment-mode prepaid", "POST", f"/v1/shipments/{awb}/payment-mode", json={"mode": "prepaid"}, headers={"Idempotency-Key": "probe-" + awb + "-pay"})
                call(client, "shipment after writes (timeline shape)", "GET", f"/v1/shipments/{awb}")
            made2 = call(client, "create sandbox ndr #2", "POST", "/v1/sandbox/ndr",
                         json={"reason_code": "CUSTOMER_REFUSED", "language": "hi", "customer_name": "Probe Two"})
            inner2 = made2.get("data") if isinstance(made2, dict) and isinstance(made2.get("data"), dict) else made2
            fresh2 = tms.normalize_ndr(inner2) if isinstance(inner2, dict) else None
            if fresh and fresh2 and fresh["phone"] and fresh["phone"] == fresh2["phone"]:
                print("    NOTE: both sandbox NDRs have the SAME phone number. With OPT_OUT_SCOPE=phone one STOP would")
                print("    silence every other sandbox-created NDR in this account. Consider OPT_OUT_SCOPE=shipment.")
            elif fresh and fresh2:
                print("    sandbox NDRs have different phone numbers: OPT_OUT_SCOPE=phone is safe.")
            if fresh2:
                call(client, "rto", "POST", f"/v1/shipments/{fresh2['awb']}/rto", json={"reason": "customer_refused"}, headers={"Idempotency-Key": "probe-" + fresh2["awb"] + "-rto"})
                call(client, "opt-out", "POST", f"/v1/shipments/{fresh2['awb']}/opt-out", json={}, headers={"Idempotency-Key": "probe-" + fresh2["awb"] + "-opt"})
                call(client, "shipment #2 after rto + opt-out", "GET", f"/v1/shipments/{fresh2['awb']}")
    finally:
        with open(OUT, "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=2, ensure_ascii=False)
        print(f"Wrote {OUT} ({len(results)} calls, key and personal data masked).")


if __name__ == "__main__":
    main()
