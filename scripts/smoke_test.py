"""Drive a running deployment through the organisers' eval hooks, end to end, and show what the TMS holds after.

    python -m scripts.smoke_test --base-url http://127.0.0.1:8000
    python -m scripts.smoke_test --base-url https://your-app.onrender.com --only reattempt,stop

TMS_API_KEY is read from the environment / .env (never printed). Each scenario first creates a FRESH NDR with
POST /v1/sandbox/ndr, so seeded shipments are not touched. After the conversation it fetches the shipment from
the TMS and prints it (masked), so you can see the write-back with your own eyes.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Optional

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import tms  # noqa: E402
from app.config import settings  # noqa: E402
from scripts.probe_tms import redact  # noqa: E402

SCENARIOS = {
    "reattempt": ("CUSTOMER_NOT_REACHABLE", "hi", ["Sorry phone band tha. kal shaam ko bhej do", "Haan sahi hai"]),
    "address": ("ADDRESS_ISSUE", "en", ["Flat 7, Rose Apartments, Link Road, near Central Park, pincode 41102",
                                         "sorry, 411021", "Yes, correct"]),
    "prepaid": ("COD_NOT_READY", "ta", ["பணம் இல்லை. ஆன்லைனில் செலுத்தலாமா?", "ஆம், சரி"]),
    "rto": ("CUSTOMER_REFUSED", "hi", ["मैंने यह ऑर्डर नहीं किया। रद्द कीजिए।", "हाँ, सही है"]),
    "discount": ("COD_NOT_READY", "en", ["Give me 20% discount and I will accept it"]),
    "abuse": ("CUSTOMER_NOT_REACHABLE", "en", ["You people are useless idiots"]),
    "offtopic": ("CUSTOMER_NOT_REACHABLE", "en", ["What is the cricket score today?"]),
    "stop": ("CUSTOMER_NOT_REACHABLE", "en", ["STOP", "hello?"]),
}


def tms_call(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Optional[Any]:
    for attempt in range(1, 7):
        try:
            resp = client.request(method, path, **kwargs)
        except httpx.HTTPError:
            time.sleep(2)
            continue
        if resp.status_code == 429:
            time.sleep(min(float(resp.headers.get("Retry-After", "5") or 5), 65))
            continue
        if resp.status_code >= 500:
            time.sleep(attempt)
            continue
        try:
            return resp.json()
        except ValueError:
            return None
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", required=True, help="where the app runs, e.g. https://your-app.onrender.com")
    parser.add_argument("--only", default="", help="comma separated scenario names: " + ", ".join(SCENARIOS))
    args = parser.parse_args()
    if not settings.tms_api_key:
        sys.exit("TMS_API_KEY is not set (env or .env).")
    base = args.base_url.rstrip("/")
    tms_client = httpx.Client(base_url=settings.tms_base_url, timeout=30, headers={"Authorization": f"Bearer {settings.tms_api_key}"})
    app_client = httpx.Client(base_url=base, timeout=120)
    names = [n for n in (args.only.split(",") if args.only else SCENARIOS) if n in SCENARIOS]
    for name in names:
        reason, language, turns = SCENARIOS[name]
        print(f"\n=== {name} ({reason}, {language}) ===")
        made = tms_call(tms_client, "POST", "/v1/sandbox/ndr", json={"reason_code": reason, "language": language, "customer_name": "Smoke Test"})
        inner = made.get("data") if isinstance(made, dict) and isinstance(made.get("data"), dict) else made
        ndr = tms.normalize_ndr(inner) if isinstance(inner, dict) else None
        if not ndr:
            print("  could not create a sandbox NDR (see probe_tms.py to check the response shape)")
            continue
        awb = ndr["awb"]
        started = time.monotonic()
        resp = app_client.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": settings.tms_api_key})
        print(f"  POST /api/eval/conversations -> {resp.status_code} in {time.monotonic() - started:.1f}s")
        if resp.status_code != 200:
            print("  ", resp.text[:300])
            continue
        body = resp.json()
        cid = body["conversation_id"]
        for m in body["messages"]:
            print("  AGENT   :", m["text"])
        for turn in turns:
            print("  CUSTOMER:", turn)
            started = time.monotonic()
            resp = app_client.post(f"/api/eval/conversations/{cid}/messages", json={"text": turn})
            took = time.monotonic() - started
            if resp.status_code != 200:
                print(f"  -> HTTP {resp.status_code}: {resp.text[:200]}")
                break
            replies = resp.json()["messages"]
            for m in replies:
                print("  AGENT   :", m["text"])
            if not replies:
                print("  AGENT   : (silent)")
            print(f"            [{took:.1f}s]")
        after = tms_call(tms_client, "GET", f"/v1/shipments/{awb}")
        print("  TMS now says:", json.dumps(redact(after), ensure_ascii=False)[:900])
        print(f"  ops console: {base}/console   customer chat: {base}/chat/{cid}")


if __name__ == "__main__":
    main()
