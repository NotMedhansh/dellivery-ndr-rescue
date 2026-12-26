"""Conversation orchestrator. Plain code owns everything that matters:

  state machine . date rules . pincode check . confirmation before any write . idempotent writes .
  STOP / abuse / no-promise rules . reminders . hand-off to ops . silence after human takeover.

The LLM (via app/nlu.py) only turns a masked customer message into an intent + slot hints.
The agent only speaks through app/templates.py.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
from datetime import date, timedelta, timezone
from typing import Optional

from . import brands, db, nlu, nlu_rules, pii, templates, timeutil, tms
from .config import settings
from .nlu_rules import Understanding

log = logging.getLogger("agent")

RESCUE_OUTCOMES = ("reattempt_scheduled", "address_updated", "prepaid_switched")
OUTCOME_FOR = {"reattempt": "reattempt_scheduled", "address": "address_updated",
               "prepaid": "prepaid_switched", "rto": "rto_confirmed"}
ACTIONABLE = ("reschedule", "wants_delivery", "address_update", "pay_online", "refuse_order")
MAX_UNPRODUCTIVE_TURNS = 3
CITY_LANGUAGE = {"chennai": "ta", "coimbatore": "ta", "madurai": "ta", "delhi": "hinglish",
                 "lucknow": "hinglish", "patna": "hinglish", "jaipur": "hinglish"}

_locks: dict[str, asyncio.Lock] = {}


def _lock(conv_id: str) -> asyncio.Lock:
    return _locks.setdefault(conv_id, asyncio.Lock())


class NotFound(Exception):
    pass


# ----------------------------------------------------------------------------- small helpers

def load_conv(conv_id: str) -> dict:
    conv = db.one("SELECT * FROM conversations WHERE id = ?", (conv_id,))
    if not conv:
        raise NotFound(conv_id)
    conv["draft"] = json.loads(conv.get("draft_json") or "{}")
    conv["proposal"] = json.loads(conv["proposal_json"]) if conv.get("proposal_json") else None
    return conv


def load_ship(shipment_id: int) -> dict:
    ship = db.one("SELECT * FROM shipments WHERE id = ?", (shipment_id,))
    if not ship:
        raise NotFound(f"shipment {shipment_id}")
    return ship


def _iso_in(minutes: float) -> str:
    when = timeutil.now_ist().astimezone(timezone.utc) + timedelta(minutes=minutes)
    return when.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def default_language(ship: dict) -> str:
    """First-message language: the TMS preference if present, else a per-city default (kick-off call:
    north replies in Hinglish, Tamil Nadu in Tamil). The agent switches as soon as the customer writes."""
    pref = (ship.get("preferred_language") or "").strip().lower()
    wanted = {"hi": "hi", "hindi": "hi", "en": "en", "english": "en", "ta": "ta", "tamil": "ta",
              "hinglish": "hinglish"}.get(pref) or CITY_LANGUAGE.get((ship.get("city") or "").strip().lower(), "en")
    return brands.pick_language(ship.get("brand"), wanted)


def item_label(ship: dict) -> str:
    try:
        items = json.loads(ship.get("items_json") or "[]")
    except ValueError:
        items = []
    names = [str(i.get("name")) for i in items if isinstance(i, dict) and i.get("name")]
    if not names:
        return "AWB " + str(ship["awb"])[-6:]
    return names[0] + (f" +{len(names) - 1}" if len(names) > 1 else "")


class Turn:
    """One unit of work on a conversation: collects outgoing messages and saves state once at the end."""

    def __init__(self, conv: dict, ship: dict):
        self.conv, self.ship, self.out = conv, ship, []

    @property
    def lang(self) -> str:
        return self.conv.get("language") or "en"

    def event(self, type_: str, detail: Optional[dict] = None) -> None:
        db.add_event(self.conv["tenant_id"], self.conv["awb"], self.conv["id"], type_, detail)

    def send(self, text: str, template: str = "", sender: str = "agent", force: bool = False) -> None:
        """The ONLY way a message leaves the system. Opted-out customers are never messaged (force is used
        exactly once: for the opt-out confirmation itself)."""
        if self.conv.get("opted_out") and not force:
            self.event("message_suppressed", {"reason": "opted_out", "template": template})
            return
        db.execute("INSERT INTO messages(conversation_id, sender, text, created_at) VALUES (?,?,?,?)",
                   (self.conv["id"], sender, text, db.now()))
        self.event("message_out", {"sender": sender, "template": template, "language": self.lang})
        self.out.append(text)

    def say(self, *parts: str, template: str = "") -> None:
        self.send(" ".join(p for p in parts if p), template=template)

    def t(self, key: str, **values: object) -> str:
        return templates.render(key, self.lang, **values)

    def save(self) -> None:
        c = self.conv
        db.update(
            "conversations", c["id"], language=c.get("language"), state=c.get("state"), status=c.get("status"),
            outcome=c.get("outcome"), mode=c.get("mode"), draft_json=json.dumps(c.get("draft") or {}, ensure_ascii=False),
            proposal_json=json.dumps(c["proposal"], ensure_ascii=False) if c.get("proposal") else None,
            clarify_count=c.get("clarify_count") or 0, reminder_count=c.get("reminder_count") or 0,
            opted_out=c.get("opted_out") or 0, handoff_reason=c.get("handoff_reason"),
            next_timer_at=c.get("next_timer_at"), first_reply_at=c.get("first_reply_at"),
            resolved_at=c.get("resolved_at"), updated_at=db.now(),
        )

    def arm_timer(self) -> None:
        c = self.conv
        if c.get("status") == "active" and c.get("mode") == "agent" and not c.get("opted_out"):
            minutes = settings.reminder_after_min if not c.get("reminder_count") else settings.handoff_after_min
            c["next_timer_at"] = _iso_in(minutes)
        else:
            c["next_timer_at"] = None


# ----------------------------------------------------------------------------- ingest + start

def ingest_ndr(tenant_id: str, n: dict, source: str) -> tuple[int, bool]:
    """Store an NDR we learned about (poll, webhook or eval hook). Returns (shipment_id, is_new)."""
    existing = db.one("SELECT id FROM shipments WHERE tenant_id=? AND awb=? AND ndr_id=?",
                      (tenant_id, n["awb"], n.get("ndr_id") or ""))
    fields = dict(
        brand=n.get("brand"), reason_code=n.get("reason_code"), courier_remark=n.get("courier_remark"),
        attempt_no=n.get("attempt_no"), attempted_at=n.get("attempted_at"), payment_mode=n.get("payment_mode"),
        cod_amount=n.get("cod_amount"), customer_name=n.get("customer_name"), phone=n.get("phone"),
        preferred_language=n.get("preferred_language"), line1=n.get("line1"), landmark=n.get("landmark"),
        city=n.get("city"), pincode=n.get("pincode"),
        items_json=json.dumps(n.get("items") or [], ensure_ascii=False),
        raw_json=json.dumps(n.get("raw") or {}, ensure_ascii=False, default=str)[:8000],
    )
    if existing:
        if source == "eval":      # the TMS is the source of truth: refresh what we hold
            db.update("shipments", existing["id"], **fields)
        return existing["id"], False
    cols = ["tenant_id", "awb", "ndr_id", "source", "first_seen_at", *fields.keys()]
    values = [tenant_id, n["awb"], n.get("ndr_id") or "", source, db.now(), *fields.values()]
    shipment_id = db.execute(
        f"INSERT INTO shipments({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", values)
    db.add_event(tenant_id, n["awb"], None, "ndr_received",
                 {"source": source, "reason_code": n.get("reason_code"), "ndr_id": n.get("ndr_id"),
                  "attempt_no": n.get("attempt_no"), "attempted_at": n.get("attempted_at")})
    return shipment_id, True


def _dnc_key(ship: dict) -> str:
    """Key of this customer in the do-not-contact list (see OPT_OUT_SCOPE in app/config.py)."""
    if settings.opt_out_scope == "shipment" or not ship.get("phone"):
        return pii.phone_hash("0", f"{ship['tenant_id']}|awb|{ship['awb']}")
    return pii.phone_hash(ship.get("phone"), ship["tenant_id"])


def is_opted_out(ship: dict) -> bool:
    return db.scalar("SELECT 1 FROM opt_outs WHERE phone_hash = ?", (_dnc_key(ship),)) is not None


def opening_text(ship: dict, lang: str) -> str:
    cfg = brands.for_brand(ship.get("brand"))
    reason = ship.get("reason_code") or ""
    key = f"open_{reason}" if f"open_{reason}" in templates.T else "open_GENERIC"
    return " ".join([
        templates.greeting(cfg["tone"], lang, ship.get("customer_name") or ""),
        templates.render("intro", lang, agent=cfg["agent_name"], brand=ship.get("brand") or "Dellivery", item=item_label(ship)),
        templates.render(key, lang, amount=templates.money(ship.get("cod_amount"))),
        templates.render("stop_hint", lang),
    ])


async def start_conversation(shipment_id: int, source: str) -> dict:
    """Open a conversation for a shipment's NDR and send the opening message for its failure reason."""
    ship = load_ship(shipment_id)
    # one live conversation per shipment: an older one is superseded, never left to send reminders
    for old in db.all("SELECT id FROM conversations WHERE shipment_id=? AND status IN ('active','handoff')", (shipment_id,)):
        async with _lock(old["id"]):
            db.execute("UPDATE conversations SET status='closed', next_timer_at=NULL, handoff_reason='superseded',"
                       " updated_at=? WHERE id=?", (db.now(), old["id"]))
            db.add_event(ship["tenant_id"], ship["awb"], old["id"], "conversation_superseded", {})
    conv_id = secrets.token_urlsafe(9)
    lang = default_language(ship)
    opted = is_opted_out(ship)
    db.execute(
        "INSERT INTO conversations(id, shipment_id, tenant_id, awb, source, language, state, status, mode,"
        " opted_out, created_at, updated_at) VALUES (?,?,?,?,?,?, 'await_intent', 'active', 'agent', ?, ?, ?)",
        (conv_id, shipment_id, ship["tenant_id"], ship["awb"], source, lang, int(opted), db.now(), db.now()),
    )
    async with _lock(conv_id):
        turn = Turn(load_conv(conv_id), ship)
        turn.event("conversation_started", {"source": source, "reason_code": ship.get("reason_code"), "language": lang})
        if opted:
            turn.conv.update(status="closed", outcome="opted_out", state="done")
            turn.event("not_contacted", {"reason": "customer_opted_out_earlier"})
        else:
            turn.send(opening_text(ship, lang), template=f"open_{ship.get('reason_code')}")
            turn.arm_timer()
        turn.save()
        return load_conv(conv_id)


# ----------------------------------------------------------------------------- inbound message

async def handle_customer_message(conv_id: str, text: str) -> list[str]:
    """Process one customer message. Returns the agent's replies, only after every TMS write has finished."""
    async with _lock(conv_id):
        conv = load_conv(conv_id)
        ship = load_ship(conv["shipment_id"])
        turn = Turn(conv, ship)
        text = (text or "").strip()[:2000]
        db.execute("INSERT INTO messages(conversation_id, sender, text, created_at) VALUES (?,?,?,?)",
                   (conv_id, "customer", text, db.now()))
        turn.event("message_in", {"chars": len(text)})
        if not conv.get("first_reply_at"):
            conv["first_reply_at"] = db.now()
        if conv.get("opted_out") or not text:
            turn.save()
            return []

        ctx = {
            "state": conv["state"], "reason_code": ship.get("reason_code"), "brand": ship.get("brand"),
            "language": conv.get("language"), "proposal_kind": (conv.get("proposal") or {}).get("kind"),
            "known_values": [ship.get("customer_name"), ship.get("phone"), ship.get("line1")],
        }
        waiting_for_ops = conv["status"] == "handoff" and conv.get("handoff_reason") != "no_reply"
        if conv["mode"] == "human" or waiting_for_ops:
            # After a human takeover, or once the agent has told the customer "our team will reply here",
            # the agent is silent: a later "yes" is an answer to a person, not consent to anything the agent
            # might guess. The one exception is legal: STOP is always honoured.
            # A "no_reply" hand-off is different: nobody promised a human, the customer was just silent,
            # so when they finally write the agent picks the conversation up again (see _route).
            if nlu_rules.is_stop(text):
                await _opt_out(turn)
            else:
                turn.event("customer_message_for_ops", {})
            conv["next_timer_at"] = None
            turn.save()
            return turn.out

        und = _capture_address_reply(conv, text, ctx) or await nlu.understand(text, ctx, conv_id)
        if und.language:
            conv["language"] = brands.pick_language(ship.get("brand"), und.language)
        turn.event("understood", und.summary())
        try:
            await _route(turn, und, text)
        except tms.TMSError as exc:
            log.error("conversation %s: TMS error %s", conv_id, type(exc).__name__)
            _handoff(turn, "tms_error", say="write_pending")
        turn.arm_timer()
        turn.save()
        return turn.out


def _addr_missing(draft: dict) -> list[str]:
    addr = draft.get("addr") or {}
    return [f for f in ("line1", "landmark", "pincode") if not addr.get(f)]


def _capture_address_reply(conv: dict, text: str, ctx: dict) -> Optional[Understanding]:
    """While we are collecting an address, a short free-text reply IS the missing field ("Hanuman temple").
    It is captured by code and never sent to the LLM."""
    if conv["state"] != "await_address":
        return None
    rules = nlu_rules.parse(text, ctx)
    if rules.hard or rules.intent not in ("unclear", "off_topic", "smalltalk", "wants_delivery", "confirm_no", "confirm_yes"):
        return None
    draft = conv["draft"]
    addr = draft.get("addr") or {}
    words = len(text.split())
    if draft.get("await_house"):
        und = Understanding(intent="address_update", confidence=1.0, language=rules.language, hard=True)
        number = re.search(r"[A-Za-z]?-?\d+[A-Za-z]?(?:[/-]\d+)?", pii.normalize_digits(text))
        if number and words <= 6:
            und.address = {"line1": f"{text.strip().strip('.,')}, {addr.get('line1', '')}".strip(", "), "house_ok": True}
        else:
            und.address = {"house_ok": True}
        return und
    if rules.intent in ("confirm_no", "confirm_yes") or "?" in text or words > 14:
        return None
    free = [f for f in _addr_missing(draft) if f in ("line1", "landmark")]
    if not free:
        return None
    field = "landmark" if free == ["landmark"] else "line1"
    und = Understanding(intent="address_update", confidence=1.0, language=rules.language, hard=True)
    und.address = {field: text.strip().strip(".,;:")}
    return und


# ----------------------------------------------------------------------------- routing

async def _route(turn: Turn, und: Understanding, text: str) -> None:
    conv, ship = turn.conv, turn.ship
    intent = und.intent

    if intent == "opt_out":
        await _opt_out(turn)
        return
    if intent == "abuse":
        _close_abuse(turn)
        return
    if conv["status"] == "closed":
        if intent not in ACTIONABLE:
            turn.event("ignored_after_close", {"intent": intent})
            return                                   # closed chats stay quiet unless the customer asks for something
        conv.update(status="active", state="await_intent", handoff_reason=None)
        turn.event("reopened_by_customer", {"intent": intent})
    if intent == "ask_incentive":
        conv["clarify_count"] = 0
        turn.say(turn.t("no_promise"), template="no_promise")
        return
    if intent == "ask_human":
        _handoff(turn, "customer_asked_for_human", say="handoff")
        return
    if conv["status"] == "handoff":
        # only reachable for a "no_reply" hand-off (every other hand-off is kept silent by the caller)
        conv.update(status="active", handoff_reason=None)
        if conv.get("outcome") == "no_reply":
            conv["outcome"] = None
        turn.event("resumed_after_no_reply", {})
    if conv["status"] == "resolved":
        await _after_resolved(turn, und)
        return

    state = conv["state"]
    reason = ship.get("reason_code") or ""
    wants_schedule = und.has_day or und.slot is not None

    if intent in ("off_topic", "smalltalk", "unclear"):
        _unproductive(turn, intent)
        return
    conv["clarify_count"] = 0

    if intent == "confirm_yes":
        if state == "await_confirm" and conv.get("proposal"):
            await _execute(turn)
        elif state == "await_intent" and reason == "COD_NOT_READY":
            _propose(turn, {"kind": "prepaid"})
        elif state == "await_intent" and reason == "ADDRESS_ISSUE":
            conv["state"] = "await_address"
            turn.say(turn.t("ask_address_full"), template="ask_address_full")
        elif state == "await_intent":
            conv["state"] = "await_slot"
            turn.say(turn.t("ask_day_slot"), template="ask_day_slot")
        else:
            _restate(turn)
        return

    if intent == "confirm_no":
        proposal = conv.get("proposal")
        if state == "await_confirm" and proposal:
            conv["proposal"] = None
            turn.event("proposal_declined", {"kind": proposal["kind"]})
            if proposal["kind"] == "rto":
                conv["state"] = "await_slot"
                turn.say(turn.t("ask_day_slot"), template="ask_day_slot")
            elif proposal["kind"] == "reattempt":
                conv["draft"].pop("date", None)
                conv["draft"].pop("slot", None)
                conv["state"] = "await_slot"
                turn.say(turn.t("confirm_no"), turn.t("restate_slot"), template="confirm_no")
            elif proposal["kind"] == "address":
                conv["draft"]["addr"] = {}
                conv["state"] = "await_address"
                turn.say(turn.t("confirm_no"), turn.t("ask_address_full"), template="confirm_no")
            else:
                conv["state"] = "await_intent"
                turn.say(turn.t("confirm_no"), turn.t("restate_slot"), template="confirm_no")
        elif state == "await_intent" and reason == "CUSTOMER_REFUSED":
            _propose(turn, {"kind": "rto", "reason": "customer_refused"})
        elif state == "await_intent" and reason == "COD_NOT_READY":
            conv["state"] = "await_slot"
            turn.say(turn.t("ask_day_slot"), template="ask_day_slot")
        else:
            _unproductive(turn, "unclear")
        return

    if intent == "refuse_order":
        _propose(turn, {"kind": "rto", "reason": "customer_refused"})
        return
    if intent == "pay_online":
        if (ship.get("payment_mode") or "").lower() == "prepaid":
            turn.say(turn.t("already_prepaid"), turn.t("restate_slot"), template="already_prepaid")
            conv["state"] = "await_slot"
        else:
            _propose(turn, {"kind": "prepaid"})
        return
    if intent == "address_update":
        if wants_schedule:
            _merge_schedule(conv, und)               # remembered; proposed right after the address is saved
        await _advance_address(turn, und)
        return
    if intent in ("reschedule", "wants_delivery"):
        if not wants_schedule and state == "await_confirm" and conv.get("proposal"):
            _restate(turn)
            return
        _merge_schedule(conv, und)
        _advance_schedule(turn)
        return
    _unproductive(turn, "unclear")


def _unproductive(turn: Turn, intent: str) -> None:
    conv = turn.conv
    conv["clarify_count"] = (conv.get("clarify_count") or 0) + 1
    if conv["clarify_count"] >= MAX_UNPRODUCTIVE_TURNS:
        _handoff(turn, "could_not_understand", say="handoff")
        return
    if intent == "off_topic":
        lead = turn.t("redirect", brand=turn.ship.get("brand") or "Dellivery")
    elif intent == "smalltalk":
        lead = ""
    else:
        lead = turn.t("clarify")
    _restate(turn, lead=lead, template=intent)


def _restate(turn: Turn, lead: str = "", template: str = "restate") -> None:
    """Repeat the question we are waiting on, so every detour ends back at the delivery."""
    conv, reason = turn.conv, turn.ship.get("reason_code") or ""
    state = conv["state"]
    if state == "await_confirm" and conv.get("proposal"):
        turn.say(lead, _confirm_text(turn, conv["proposal"]), template=template)
    elif state == "await_address":
        missing = _addr_missing(conv["draft"])
        if conv["draft"].get("await_house"):
            turn.say(lead, turn.t("ask_house_no"), template=template)
        elif len(missing) in (0, 3):
            turn.say(lead, turn.t("ask_address_full"), template=template)
        else:
            turn.say(lead, turn.t("ask_address_missing", missing=templates.missing_fields(missing, turn.lang)), template=template)
    elif state == "await_slot":
        turn.say(lead, turn.t("restate_slot"), template=template)
    elif reason == "CUSTOMER_REFUSED":
        turn.say(lead, turn.t("restate_refused"), template=template)
    elif reason == "COD_NOT_READY":
        turn.say(lead, turn.t("restate_cod"), template=template)
    elif reason == "ADDRESS_ISSUE":
        turn.say(lead, turn.t("ask_address_full"), template=template)
    else:
        turn.say(lead, turn.t("restate_slot"), template=template)


# ----------------------------------------------------------------------------- re-attempt scheduling

def _merge_schedule(conv: dict, und: Understanding) -> None:
    draft = conv["draft"]
    if und.has_day:
        requested = timeutil.resolve_day(und.day_offset, und.weekday, und.day_of_month, und.month)
        if requested is not None:
            draft["date"] = requested.isoformat()
    if und.slot:
        draft["slot"] = und.slot


def _advance_schedule(turn: Turn) -> None:
    conv, draft, lang = turn.conv, turn.conv["draft"], turn.lang
    slot = draft.get("slot")
    lead = ""
    if not draft.get("date") and not slot:
        conv["state"] = "await_slot"
        turn.say(turn.t("ask_day_slot"), template="ask_day_slot")
        return
    if draft.get("date"):
        requested = date.fromisoformat(draft["date"])
        problem = timeutil.check_bookable(requested, slot)
        if problem:
            turn.event("date_not_bookable", {"requested": draft["date"], "slot": slot, "reason": problem})
            lead = turn.t({"sunday": "date_sunday", "too_far": "date_too_far"}.get(problem, "date_past"))
            alternative = timeutil.suggest_alternative(requested, slot)
            if alternative is None:
                _handoff(turn, "no_bookable_dates", say="no_dates")
                return
            if slot:
                draft["date"] = alternative.isoformat()      # offered, and still needs the customer's YES
            else:
                draft.pop("date", None)
                conv["state"] = "await_slot"
                turn.say(lead, turn.t("options", options=templates.format_options(timeutil.bookable_dates(), lang)),
                         template="date_options")
                return
    if not slot:
        conv["state"] = "await_slot"
        turn.say(turn.t("ask_slot", date=templates.format_date(date.fromisoformat(draft["date"]), lang)), template="ask_slot")
        return
    if not draft.get("date"):
        options = timeutil.bookable_dates(slot)
        if not options:
            _handoff(turn, "no_bookable_dates", say="no_dates")
            return
        conv["state"] = "await_slot"
        turn.say(turn.t("ask_day", slot=templates.slot_name(slot, lang), options=templates.format_options(options, lang)),
                 template="ask_day")
        return
    _propose(turn, {"kind": "reattempt", "date": draft["date"], "slot": slot}, lead=lead)


# ----------------------------------------------------------------------------- address

async def _advance_address(turn: Turn, und: Understanding) -> None:
    conv, draft, ship = turn.conv, turn.conv["draft"], turn.ship
    addr = draft.setdefault("addr", {})
    new = und.address or {}
    conv["proposal"] = None
    if new.get("line1"):
        addr["line1"] = new["line1"][:200]
        draft.pop("await_house", None)
    if new.get("landmark"):
        addr["landmark"] = new["landmark"][:120]
    if new.get("house_ok"):
        addr["house_ok"] = True
        draft.pop("await_house", None)
    if new.get("pincode"):
        addr["pincode"] = new["pincode"]
    elif new.get("bad_pincodes"):
        addr.pop("pincode", None)
        conv["state"] = "await_address"
        turn.event("pincode_rejected", {"reason": "not_6_digits"})
        turn.say(turn.t("pincode_invalid", pin=new["bad_pincodes"][-1]), template="pincode_invalid")
        return

    if addr.get("pincode") and addr.get("pin_checked") != addr["pincode"]:
        verdict = await tms.get_client(conv["tenant_id"]).check_pincode(addr["pincode"])
        turn.event("pincode_check", {"serviceable": verdict})
        if verdict is False:
            bad = addr.pop("pincode")
            conv["state"] = "await_address"
            turn.say(turn.t("pincode_unserviceable", pin=bad), template="pincode_unserviceable")
            return
        if verdict is True:
            addr["pin_checked"] = addr["pincode"]
        # verdict None: the TMS could not answer. We continue; the address write itself will reject a bad pincode.

    missing = _addr_missing(draft)
    if missing:
        conv["state"] = "await_address"
        if len(missing) == 3:
            turn.say(turn.t("ask_address_full"), template="ask_address_full")
        else:
            turn.say(turn.t("ask_address_missing", missing=templates.missing_fields(missing, turn.lang)),
                     template="ask_address_missing")
        return
    if not re.search(r"\d", pii.normalize_digits(addr["line1"])) and not addr.get("house_ok"):
        # the desk needs a house number (kick-off call); ask once, accept "none"
        draft["await_house"] = True
        conv["state"] = "await_address"
        turn.say(turn.t("ask_house_no"), template="ask_house_no")
        return
    _propose(turn, {"kind": "address", "line1": addr["line1"], "landmark": addr["landmark"],
                    "city": ship.get("city") or "", "pincode": addr["pincode"]})


# ----------------------------------------------------------------------------- propose / confirm / execute

def _confirm_text(turn: Turn, proposal: dict) -> str:
    lang, kind = turn.lang, proposal["kind"]
    if kind == "reattempt":
        return turn.t("confirm_reattempt", date=templates.format_date(date.fromisoformat(proposal["date"]), lang),
                      slot=templates.slot_name(proposal["slot"], lang))
    if kind == "address":
        return turn.t("confirm_address", line1=proposal["line1"], landmark=proposal["landmark"],
                      city=proposal.get("city") or "", pincode=proposal["pincode"])
    if kind == "prepaid":
        return turn.t("confirm_prepaid", amount=templates.money(turn.ship.get("cod_amount")))
    return turn.t("confirm_rto")


def _propose(turn: Turn, proposal: dict, lead: str = "") -> None:
    """Nothing is written to the TMS until the customer has confirmed this summary."""
    conv = turn.conv
    if not brands.action_allowed(turn.ship.get("brand"), proposal["kind"]):
        turn.event("action_not_allowed_for_brand", {"kind": proposal["kind"], "brand": turn.ship.get("brand")})
        _handoff(turn, f"brand_disallows_{proposal['kind']}", say="handoff")
        return
    conv["proposal"] = proposal
    conv["state"] = "await_confirm"
    turn.event("proposed", {"kind": proposal["kind"], **tms._safe_payload(proposal["kind"], proposal)})
    turn.say(lead, _confirm_text(turn, proposal), template=f"confirm_{proposal['kind']}")


def _payload(proposal: dict) -> dict:
    kind = proposal["kind"]
    if kind == "reattempt":
        return {"date": proposal["date"], "slot": proposal["slot"], "note": "Rescheduled with customer on chat (NDR Rescue)"}
    if kind == "address":
        return {k: proposal.get(k, "") for k in ("line1", "landmark", "city", "pincode")}
    if kind == "rto":
        return {"reason": proposal.get("reason") or "customer_refused"}
    return {}


async def _execute(turn: Turn) -> None:
    conv, ship = turn.conv, turn.ship
    proposal = conv["proposal"]
    kind = proposal["kind"]
    if kind == "reattempt":
        # re-check at confirmation time: the customer may confirm hours later
        problem = timeutil.check_bookable(date.fromisoformat(proposal["date"]), proposal["slot"])
        if problem:
            conv["proposal"] = None
            conv["draft"]["date"] = proposal["date"]
            conv["draft"]["slot"] = proposal["slot"]
            _advance_schedule(turn)
            return
    turn.event("confirmed_by_customer", {"kind": kind})
    result = await tms.get_client(conv["tenant_id"]).write(kind, conv["awb"], ship.get("ndr_id") or "", _payload(proposal), conv["id"])
    if result.status == "ok":
        _apply_success(turn, proposal)
    elif result.status == "rejected":
        _apply_rejection(turn, proposal, result.http_status)
    else:
        # outcome unknown: never tell the customer it is booked. The outbox worker retries with the same key.
        _handoff(turn, "tms_write_pending", say="write_pending", keep_proposal=True)


def _apply_success(turn: Turn, proposal: dict, announce: bool = True) -> None:
    conv, ship, lang, kind = turn.conv, turn.ship, turn.lang, proposal["kind"]
    conv.update(proposal=None, state="done", status="resolved", handoff_reason=None, outcome=OUTCOME_FOR[kind])
    conv["resolved_at"] = conv.get("resolved_at") or db.now()
    turn.event("outcome", {"outcome": OUTCOME_FOR[kind]})
    if kind == "reattempt":
        conv["draft"].pop("date", None)
        conv["draft"].pop("slot", None)
        text = turn.t("done_reattempt", date=templates.format_date(date.fromisoformat(proposal["date"]), lang),
                      slot=templates.slot_name(proposal["slot"], lang))
    elif kind == "address":
        db.update("shipments", ship["id"], line1=proposal["line1"], landmark=proposal["landmark"], pincode=proposal["pincode"])
        conv["draft"]["addr"] = {}
        text = turn.t("done_address")
    elif kind == "prepaid":
        db.update("shipments", ship["id"], payment_mode="prepaid")
        ship["payment_mode"] = "prepaid"
        text = turn.t("done_prepaid")
    else:
        text = turn.t("done_rto")
    if announce:
        turn.say(text, template=f"done_{kind}")
    if kind == "address" and conv["draft"].get("date") and conv["draft"].get("slot") and conv["mode"] == "agent":
        conv["status"] = "active"                    # the customer also gave a day and time: confirm that next
        _advance_schedule(turn)


def _apply_rejection(turn: Turn, proposal: dict, http_status: Optional[int]) -> None:
    conv, kind = turn.conv, proposal["kind"]
    conv["proposal"] = None
    turn.event("tms_said_no", {"kind": kind, "http_status": http_status})
    if kind == "reattempt":
        conv["draft"].pop("date", None)
        conv["state"] = "await_slot"
        options = timeutil.bookable_dates(proposal["slot"])
        turn.say(turn.t("reattempt_rejected"), turn.t("options", options=templates.format_options(options, turn.lang)) if options else "",
                 template="reattempt_rejected")
    elif kind == "address":
        conv["draft"]["addr"] = {}
        conv["state"] = "await_address"
        turn.say(turn.t("address_rejected"), template="address_rejected")
    else:
        _handoff(turn, f"tms_rejected_{kind}", say="handoff")


async def _after_resolved(turn: Turn, und: Understanding) -> None:
    """The request is already written. A change must not create a second booking, so it goes to a person."""
    conv = turn.conv
    done_kinds = {r["kind"] for r in db.all(
        "SELECT kind FROM actions WHERE conversation_id=? AND status='succeeded'", (conv["id"],))}
    intent = und.intent
    if intent not in ACTIONABLE:
        turn.say(turn.t("already_done"), template="already_done")
        return
    if "rto" in done_kinds:
        _handoff(turn, "change_after_rto", say="handoff")
        return
    if intent in ("reschedule", "wants_delivery"):
        if "reattempt" in done_kinds:
            _handoff(turn, "change_after_reattempt_booked", say="handoff")
            return
        conv.update(status="active", state="await_slot")
        _merge_schedule(conv, und)
        _advance_schedule(turn)
    elif intent == "address_update":
        conv.update(status="active", state="await_address")
        await _advance_address(turn, und)
    elif intent == "pay_online":
        if "prepaid" in done_kinds:
            turn.say(turn.t("already_prepaid"), template="already_prepaid")
        else:
            conv["status"] = "active"
            _propose(turn, {"kind": "prepaid"})
    else:
        _handoff(turn, "cancel_after_rescue", say="handoff")


# ----------------------------------------------------------------------------- safety exits

async def _opt_out(turn: Turn) -> None:
    """STOP: confirm once, call the TMS opt-out endpoint, and never message this customer again."""
    conv, ship = turn.conv, turn.ship
    turn.send(templates.render("opt_out_confirm", turn.lang), template="opt_out_confirm", force=True)
    conv.update(opted_out=1, status="closed", state="done", proposal=None, next_timer_at=None)
    conv["outcome"] = conv.get("outcome") if conv.get("outcome") in RESCUE_OUTCOMES + ("rto_confirmed",) else "opted_out"
    conv["resolved_at"] = conv.get("resolved_at") or db.now()
    db.execute("INSERT OR IGNORE INTO opt_outs(phone_hash, awb, created_at) VALUES (?,?,?)", (_dnc_key(ship), conv["awb"], db.now()))
    if settings.opt_out_scope == "phone" and ship.get("phone"):
        # every other chat with the same phone number in this TMS account goes quiet too
        db.execute(
            "UPDATE conversations SET opted_out=1, next_timer_at=NULL WHERE id != ? AND tenant_id = ? AND shipment_id IN"
            " (SELECT id FROM shipments WHERE phone = ? AND tenant_id = ?)",
            (conv["id"], conv["tenant_id"], ship.get("phone"), conv["tenant_id"]))
    turn.event("opted_out", {})
    turn.save()                                       # persist the block before the network call
    result = await tms.get_client(conv["tenant_id"]).write("opt_out", conv["awb"], ship.get("ndr_id") or "", {}, conv["id"])
    if result.status != "ok":
        turn.event("opt_out_write_" + result.status, {"note": "customer is blocked locally; outbox will retry"})


def _close_abuse(turn: Turn) -> None:
    conv = turn.conv
    already_closed = conv["status"] == "closed"
    conv.update(status="closed", proposal=None, next_timer_at=None)
    conv["outcome"] = conv.get("outcome") or "closed_abuse"
    conv["resolved_at"] = conv.get("resolved_at") or db.now()
    turn.event("closed_abuse", {"write_back": False})
    if not already_closed:
        turn.say(turn.t("abuse_close", support=settings.support_contact), template="abuse_close")


def _handoff(turn: Turn, reason: str, say: Optional[str] = None, keep_proposal: bool = False) -> None:
    conv = turn.conv
    conv.update(status="handoff", handoff_reason=reason, next_timer_at=None)
    if not keep_proposal:
        conv["proposal"] = None
    conv["outcome"] = conv.get("outcome") or ("no_reply" if reason == "no_reply" else "needs_ops")
    turn.event("handoff_to_ops", {"reason": reason})
    if say:
        turn.say(turn.t(say), template=say)


# ----------------------------------------------------------------------------- timers (reminder, then ops)

async def run_timers() -> int:
    """One reminder if the customer is silent; if still silent, hand the case to ops. Never more."""
    due = db.all(
        "SELECT id FROM conversations WHERE status='active' AND mode='agent' AND opted_out=0"
        " AND next_timer_at IS NOT NULL AND next_timer_at <= ?", (db.now(),))
    for row in due:
        async with _lock(row["id"]):
            conv = load_conv(row["id"])
            if conv["status"] != "active" or conv["mode"] != "agent" or conv["opted_out"] or not conv["next_timer_at"] \
                    or conv["next_timer_at"] > db.now():
                continue
            turn = Turn(conv, load_ship(conv["shipment_id"]))
            if is_opted_out(turn.ship):
                conv.update(opted_out=1, next_timer_at=None)
            elif not conv["reminder_count"]:
                conv["reminder_count"] = 1
                turn.say(turn.t("reminder", brand=turn.ship.get("brand") or "Dellivery"), turn.t("stop_hint"), template="reminder")
                turn.event("reminder_sent", {})
                turn.arm_timer()
            else:
                _handoff(turn, "no_reply")
            turn.save()
    return len(due)


# ----------------------------------------------------------------------------- outbox completion

async def retry_pending_actions(max_rows: int = 20) -> int:
    """Background retry of writes whose outcome is unknown. Same row => same Idempotency-Key => no double booking."""
    rows = db.all("SELECT * FROM actions WHERE status='pending' ORDER BY id LIMIT ?", (max_rows,))
    for row in rows:
        if row["attempts"] >= 12:
            db.execute("UPDATE actions SET status='failed', updated_at=? WHERE id=?", (db.now(), row["id"]))
            db.add_event(row["tenant_id"], row["awb"], row["conversation_id"], "tms_write_failed",
                         {"kind": row["kind"], "note": "gave up after 12 attempts; ops must check the TMS"})
            continue
        try:
            client = tms.get_client(row["tenant_id"])
        except tms.TMSError:
            continue
        result = await client.send_action(row, budget_sec=20)
        if result.status == "pending" or not row["conversation_id"] or row["kind"] == "opt_out":
            continue
        async with _lock(row["conversation_id"]):
            try:
                conv = load_conv(row["conversation_id"])
            except NotFound:
                continue
            proposal = conv.get("proposal")
            if conv["handoff_reason"] != "tms_write_pending" or not proposal or proposal["kind"] != row["kind"]:
                continue
            turn = Turn(conv, load_ship(conv["shipment_id"]))
            if result.status == "ok":
                _apply_success(turn, proposal, announce=conv["mode"] == "agent")
            else:
                conv["handoff_reason"] = f"tms_rejected_{row['kind']}"
                turn.event("tms_said_no", {"kind": row["kind"], "http_status": result.http_status})
            turn.save()
    return len(rows)


# ----------------------------------------------------------------------------- ops desk

async def takeover(conv_id: str, by: str = "ops") -> dict:
    async with _lock(conv_id):
        conv = load_conv(conv_id)
        turn = Turn(conv, load_ship(conv["shipment_id"]))
        conv.update(mode="human", next_timer_at=None)
        turn.event("human_takeover", {"by": by})
        turn.save()
        return conv


async def release(conv_id: str) -> dict:
    async with _lock(conv_id):
        conv = load_conv(conv_id)
        turn = Turn(conv, load_ship(conv["shipment_id"]))
        conv["mode"] = "agent"
        if conv["status"] == "handoff":
            conv.update(status="active", handoff_reason=None)
        turn.event("released_to_agent", {})
        turn.arm_timer()
        turn.save()
        return conv


PROMISE_WORDS = re.compile(r"refund|discount|cashback|free delivery|free shipping|% off|छूट|रिफंड|தள்ளுபடி", re.IGNORECASE)


async def ops_message(conv_id: str, text: str) -> dict:
    """A person on the desk writes to the customer. Sending takes the conversation over."""
    async with _lock(conv_id):
        conv = load_conv(conv_id)
        turn = Turn(conv, load_ship(conv["shipment_id"]))
        if conv["opted_out"]:
            return {"sent": False, "error": "customer has opted out (STOP); messaging is blocked"}
        text = (text or "").strip()[:2000]
        if not text:
            return {"sent": False, "error": "empty message"}
        if conv["mode"] != "human":
            conv.update(mode="human", next_timer_at=None)
            turn.event("human_takeover", {"by": "ops", "via": "message"})
        warning = None
        if PROMISE_WORDS.search(text):
            warning = "This message mentions a refund/discount/free delivery. Brands do not allow such promises."
            turn.event("ops_promise_word_flag", {})
        turn.send(text, template="ops_free_text", sender="ops")
        turn.save()
        return {"sent": True, "warning": warning}


async def ops_action(conv_id: str, kind: str, params: dict) -> dict:
    """A person on the desk performs a write-back. Same validation and the same idempotent path as the agent."""
    async with _lock(conv_id):
        conv = load_conv(conv_id)
        ship = load_ship(conv["shipment_id"])
        turn = Turn(conv, ship)
        client = tms.get_client(conv["tenant_id"])
        if kind == "reattempt":
            try:
                when = date.fromisoformat(str(params.get("date")))
            except ValueError:
                return {"ok": False, "error": "date must be YYYY-MM-DD"}
            slot = params.get("slot")
            if slot not in timeutil.SLOTS:
                return {"ok": False, "error": "slot must be morning, afternoon or evening"}
            problem = timeutil.check_bookable(when, slot)
            if problem:
                return {"ok": False, "error": f"date not bookable: {problem}"}
            proposal = {"kind": "reattempt", "date": when.isoformat(), "slot": slot}
        elif kind == "address":
            pin = pii.normalize_digits(str(params.get("pincode") or "")).strip()
            if not nlu_rules.valid_pincode(pin):
                return {"ok": False, "error": "pincode must be 6 digits"}
            if not (params.get("line1") or "").strip():
                return {"ok": False, "error": "line1 is required"}
            if await client.check_pincode(pin) is False:
                return {"ok": False, "error": f"pincode {pin} is not serviceable"}
            proposal = {"kind": "address", "line1": params["line1"].strip(), "landmark": (params.get("landmark") or "").strip(),
                        "city": (params.get("city") or ship.get("city") or "").strip(), "pincode": pin}
        elif kind == "prepaid":
            proposal = {"kind": "prepaid"}
        elif kind == "rto":
            proposal = {"kind": "rto", "reason": (params.get("reason") or "customer_refused").strip()}
        else:
            return {"ok": False, "error": "unknown action"}
        turn.event("ops_action", {"kind": kind})
        result = await client.write(kind, conv["awb"], ship.get("ndr_id") or "", _payload(proposal), conv_id)
        if result.status == "ok":
            _apply_success(turn, proposal, announce=bool(params.get("notify_customer", True)))
        turn.save()
        return {"ok": result.status == "ok", "status": result.status, "http_status": result.http_status,
                "deduped": result.deduped, "detail": result.body if result.status == "rejected" else None}
