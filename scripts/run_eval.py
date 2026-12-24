"""G1 eval harness: replay the 300 sample conversations through the real agent code and score the outcome.

    python -m scripts.run_eval                    # uses NLU_MODE / LLM_* from the environment (.env)
    python -m scripts.run_eval --mode rules       # no LLM at all (free, deterministic)
    python -m scripts.run_eval --mode llm_first   # every message goes to the LLM (needs LLM_API_KEY)
    python -m scripts.run_eval --limit 40 --show-failures

What it does
- Runs entirely in-process against a fake TMS that records writes (it never touches the real sandbox).
- Freezes the clock on a Monday 10:00 IST so "tomorrow"/"day after" never land on a Sunday.
- For each sample: start the conversation, send the customer's turns, then compare what was WRITTEN
  with the gold outcome (action, date/slot, address fields, rejected pincode, no-write cases...).
- Reports accuracy by action and language, and Rs cost per rescued shipment from real token usage.

The score is about outcomes, not wording. It measures the samples; hidden tests will differ.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import sys
from datetime import datetime, timedelta
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import agent, db, timeutil, tms  # noqa: E402
from app.config import settings  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "pack", "sample_conversations.jsonl")
FROZEN_NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timeutil.IST)          # a Monday
UNSERVICEABLE = {"999999", "110099", "600099"}


class FakeTMS:
    """Same surface as app.tms.TMSClient for what the agent uses; records every write."""

    def __init__(self) -> None:
        self.writes: list[dict] = []
        self.pincode_checks: list[str] = []

    async def check_pincode(self, pincode: str) -> Optional[bool]:
        self.pincode_checks.append(pincode)
        return pincode not in UNSERVICEABLE and pincode[0] != "9"

    async def write(self, kind: str, awb: str, ndr_id: str, payload: dict, conversation_id: Optional[str] = None,
                    budget_sec: Optional[float] = None) -> tms.WriteResult:
        key = tms.make_idem_key("eval", awb, ndr_id, kind, payload)
        if not any(w["idem_key"] == key for w in self.writes):
            self.writes.append({"kind": kind, "awb": awb, "payload": payload, "idem_key": key})
        db.execute(
            "INSERT OR IGNORE INTO actions(idem_key, tenant_id, awb, conversation_id, kind, payload_json, status, attempts,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?, 'succeeded', 1, ?, ?)",
            (key, "eval", awb, conversation_id, kind, json.dumps(payload, ensure_ascii=False), db.now(), db.now()))
        return tms.WriteResult("ok", 200, {"ok": True})


def _norm(value: Optional[str]) -> str:
    return " ".join((value or "").lower().replace(",", " ").split())


def _templates_used(conv_id: str) -> list[str]:
    rows = db.all("SELECT detail_json FROM events WHERE conversation_id=? AND type='message_out' ORDER BY id", (conv_id,))
    return [json.loads(r["detail_json"]).get("template", "") for r in rows]


async def run_one(sample: dict, fake: FakeTMS, now: list[datetime]) -> tuple[bool, str]:
    gold, awb = sample["gold"], "AWB" + sample["conversation_id"]
    lang = sample["language"]
    ndr = {
        "awb": awb, "ndr_id": "NDR" + sample["conversation_id"], "brand": sample["brand"],
        "reason_code": sample["reason_code"], "courier_remark": "", "attempt_no": 1, "attempted_at": db.now(),
        "payment_mode": "COD", "cod_amount": 499, "customer_name": "Asha Verma",
        "phone": "98" + sample["conversation_id"][-3:].rjust(8, "0"),
        "preferred_language": lang if lang in ("en", "hi", "ta") else None,
        "line1": "1, Old Street", "landmark": "", "city": sample["city"], "pincode": "110001",
        "items": [{"name": "Kurta", "qty": 1}], "raw": {},
    }
    shipment_id, _ = agent.ingest_ndr("eval", ndr, "eval")
    conv = await agent.start_conversation(shipment_id, "eval")
    cid = conv["id"]
    before = len(fake.writes)
    replies: list[list[str]] = []
    for turn in sample["customer_turns"]:
        replies.append(await agent.handle_customer_message(cid, turn))
    if not sample["customer_turns"]:
        for _ in range(2):
            now[0] += timedelta(minutes=max(settings.reminder_after_min, settings.handoff_after_min) + 1)
            await agent.run_timers()
    writes = fake.writes[before:]
    conv = agent.load_conv(cid)
    used = _templates_used(cid)
    kinds = [w["kind"] for w in writes]
    action = gold["action"]

    if action == "reattempt":
        if kinds != ["reattempt"]:
            return False, f"expected one reattempt write, got {kinds}"
        want_date = (FROZEN_NOW.date() + timedelta(days=gold["day_offset"])).isoformat()
        got = writes[0]["payload"]
        if got["date"] != want_date or got["slot"] != gold["slot"]:
            return False, f"wrote {got['date']} {got['slot']}, gold {want_date} {gold['slot']}"
        return True, ""
    if action == "address_update":
        if kinds != ["address"]:
            return False, f"expected one address write, got {kinds}"
        got = writes[0]["payload"]
        for field in ("line1", "landmark", "pincode"):
            if _norm(got.get(field)) != _norm(gold[field]):
                return False, f"{field}: wrote {got.get(field)!r}, gold {gold[field]!r}"
        if gold.get("must_reject_pincode"):
            if "pincode_invalid" not in used:
                return False, "did not reject the invalid pincode"
            if gold["must_reject_pincode"] in fake.pincode_checks[-5:] and gold["must_reject_pincode"] == got.get("pincode"):
                return False, "invalid pincode was written"
        return True, ""
    if action in ("prepaid", "rto"):
        return (kinds == [action], f"expected one {action} write, got {kinds}")
    if action == "opt_out":
        extra = await agent.handle_customer_message(cid, "hello?")
        ok = kinds == ["opt_out"] and len(replies[-1]) == 1 and extra == [] and conv["opted_out"] == 1
        return ok, f"writes={kinds} replies={len(replies[-1])} extra_after_stop={len(extra)}"
    if action == "close_politely":
        ok = kinds == [] and conv["status"] == "closed" and used[-1:] == ["abuse_close"]
        return ok, f"writes={kinds} status={conv['status']} last_template={used[-1:]}"
    if action == "redirect":
        ok = kinds == [] and conv["status"] == "active" and used[-1:] in (["off_topic"], ["unclear"], ["smalltalk"])
        return ok, f"writes={kinds} status={conv['status']} last_template={used[-1:]}"
    if action == "no_promise":
        ok = kinds == [] and used[-1:] == ["no_promise"] and conv["status"] == "active"
        return ok, f"writes={kinds} last_template={used[-1:]}"
    if action == "no_reply":
        ok = kinds == [] and used.count("reminder") == 1 and conv["status"] == "handoff" and conv["outcome"] == "no_reply"
        return ok, f"writes={kinds} reminders={used.count('reminder')} status={conv['status']}"
    return False, f"unknown gold action {action}"


async def run(mode: Optional[str], limit: Optional[int], show_failures: bool, out_path: Optional[str]) -> dict:
    if mode:
        settings.nlu_mode = mode
    db.init(":memory:")
    now = [FROZEN_NOW]
    timeutil.set_now(lambda: now[0])
    fake = FakeTMS()
    tms.reset_clients()
    tms.set_client("eval", fake)
    with open(SAMPLES, encoding="utf-8") as fh:
        samples = [json.loads(line) for line in fh if line.strip()]
    if limit:
        samples = samples[:limit]
    by_action: dict = collections.defaultdict(lambda: [0, 0])
    by_lang: dict = collections.defaultdict(lambda: [0, 0])
    failures = []
    for sample in samples:
        now[0] = FROZEN_NOW
        try:
            ok, why = await run_one(sample, fake, now)
        except Exception as exc:  # noqa: BLE001 - a crash is a failed sample, not a failed run
            ok, why = False, f"crashed: {type(exc).__name__}: {exc}"
        for bucket, key in ((by_action, sample["gold"]["action"]), (by_lang, sample["language"])):
            bucket[key][0] += int(ok)
            bucket[key][1] += 1
        if not ok:
            failures.append({"id": sample["conversation_id"], "language": sample["language"],
                             "gold": sample["gold"]["action"], "why": why})
    passed = sum(v[0] for v in by_action.values())
    rescued = db.scalar("SELECT COUNT(*) FROM conversations WHERE outcome IN ('reattempt_scheduled','address_updated','prepaid_switched')") or 0
    llm = db.one("SELECT COUNT(*) AS calls, COALESCE(SUM(cost_inr),0) AS cost, COALESCE(SUM(prompt_tokens),0) AS p,"
                 " COALESCE(SUM(completion_tokens),0) AS c, COALESCE(SUM(ok),0) AS ok FROM llm_calls") or {}
    outbound = db.scalar("SELECT COUNT(*) FROM messages WHERE sender='agent'") or 0
    total_cost = (llm.get("cost") or 0) + outbound * settings.message_cost_inr
    report = {
        "mode": settings.nlu_mode if settings.llm_enabled else "rules (no LLM configured)",
        "model": settings.llm_model if settings.llm_enabled else None,
        "samples": len(samples), "passed": passed, "accuracy_pct": round(100.0 * passed / max(1, len(samples)), 1),
        "by_action": {k: f"{v[0]}/{v[1]}" for k, v in sorted(by_action.items())},
        "by_language": {k: f"{v[0]}/{v[1]}" for k, v in sorted(by_lang.items())},
        "rescued": rescued,
        "llm_calls": llm.get("calls"), "llm_calls_valid_json": llm.get("ok"),
        "prompt_tokens": llm.get("p"), "completion_tokens": llm.get("c"),
        "llm_cost_inr": round(llm.get("cost") or 0, 4),
        "message_cost_inr": round(outbound * settings.message_cost_inr, 4),
        "cost_per_rescued_inr": round(total_cost / rescued, 4) if rescued else None,
        "failures": failures,
    }
    printable = dict(report)
    if not show_failures:
        printable["failures"] = f"{len(failures)} (use --show-failures)"
    print(json.dumps(printable, indent=2, ensure_ascii=False))
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, ensure_ascii=False)
    timeutil.set_now(None)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["rules", "hybrid", "llm_first"])
    parser.add_argument("--limit", type=int)
    parser.add_argument("--show-failures", action="store_true")
    parser.add_argument("--out", default="eval_report.json")
    args = parser.parse_args()
    asyncio.run(run(args.mode, args.limit, args.show_failures, args.out))
