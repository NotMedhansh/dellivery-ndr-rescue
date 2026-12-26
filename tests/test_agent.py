"""Conversation flows through the real agent code with a recording fake TMS."""
import json
from datetime import datetime, timedelta

import pytest

from app import agent, brands, db, timeutil, tms
from app.config import settings
from scripts.run_eval import FakeTMS
from tests.conftest import run

IST = timeutil.IST


@pytest.fixture
def fake():
    f = FakeTMS()
    tms.set_client("eval", f)
    return f


def start(reason, lang=None, brand="boAt", city="Pune", phone="9812345678", awb="AWB1"):
    ndr = {"awb": awb, "ndr_id": "N" + awb, "brand": brand, "reason_code": reason, "payment_mode": "COD", "cod_amount": 649,
           "customer_name": "Ravi Kumar", "phone": phone, "preferred_language": lang, "line1": "9, Old Road", "landmark": "",
           "city": city, "pincode": "411001", "items": [{"name": "Trimmer", "qty": 1}], "raw": {}}
    sid, _ = agent.ingest_ndr("eval", ndr, "eval")
    return run(agent.start_conversation(sid, "eval"))["id"]


def say(cid, text):
    return run(agent.handle_customer_message(cid, text))


def templates_used(cid):
    return [json.loads(r["detail_json"]).get("template") for r in
            db.all("SELECT detail_json FROM events WHERE conversation_id=? AND type='message_out' ORDER BY id", (cid,))]


def test_opening_message_matches_reason_and_language(fake):
    cid = start("ADDRESS_ISSUE", "hi")
    first = db.one("SELECT text FROM messages WHERE conversation_id=?", (cid,))["text"]
    assert "पिनकोड" in first and "STOP" in first and "Ravi" in first
    cid = start("COD_NOT_READY", "ta", awb="AWB2")
    assert "ஆன்லைனில்" in db.one("SELECT text FROM messages WHERE conversation_id=?", (cid,))["text"]
    cid = start("CUSTOMER_NOT_REACHABLE", None, city="Lucknow", awb="AWB3")
    assert "Dobara kab aayein" in db.one("SELECT text FROM messages WHERE conversation_id=?", (cid,))["text"]


def test_nothing_is_written_before_the_customer_confirms(fake):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    reply = say(cid, "could you bring it day after tomorrow in the afternoon")
    assert fake.writes == [] and "Wednesday, 23 Dec" in reply[0] and "afternoon" in reply[0]
    say(cid, "yes please")
    assert [(w["kind"], w["payload"]["date"], w["payload"]["slot"]) for w in fake.writes] == [("reattempt", "2026-12-23", "afternoon")]
    assert agent.load_conv(cid)["outcome"] == "reattempt_scheduled"


def test_second_yes_does_not_book_twice(fake):
    cid = start("FUTURE_DELIVERY_REQUESTED", "en")
    say(cid, "tomorrow morning")
    say(cid, "yes")
    again = say(cid, "yes")
    assert len(fake.writes) == 1 and "already" in again[0].lower()


def test_changing_a_booked_slot_goes_to_ops_instead_of_a_second_booking(fake):
    cid = start("FUTURE_DELIVERY_REQUESTED", "en")
    say(cid, "tomorrow morning")
    say(cid, "yes")
    say(cid, "actually make it day after tomorrow evening")
    conv = agent.load_conv(cid)
    assert len(fake.writes) == 1 and conv["status"] == "handoff" and conv["handoff_reason"] == "change_after_reattempt_booked"


def test_collects_day_and_slot_over_several_turns_and_switches_language(fake):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    r = say(cid, "haan chahiye")
    assert "Kaun se din" in r[0]                       # replied in Hinglish
    r = say(cid, "kal")
    assert "Mangalvar, 22 Dec" in r[0] and fake.writes == []
    r = say(cid, "shaam ko")
    assert "shaam" in r[0] and "YES" in r[0]
    say(cid, "haan theek hai")
    assert fake.writes[0]["payload"] == {"date": "2026-12-22", "slot": "evening", "note": fake.writes[0]["payload"]["note"]}


def test_sunday_is_never_booked_and_an_alternative_is_offered(fake, env):
    env.now = datetime(2026, 12, 26, 9, 0, tzinfo=IST)           # Saturday
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    r = say(cid, "tomorrow evening")
    assert "Sunday" in r[0] and "Monday, 28 Dec" in r[0] and fake.writes == []
    say(cid, "ok")
    assert fake.writes[0]["payload"]["date"] == "2026-12-28"


def test_date_beyond_three_days_is_refused_with_options(fake):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    r = say(cid, "come next monday")                              # 28 Dec = 7 days away
    assert "within the next 3 days" in r[0] and fake.writes == []


def test_passed_slot_today_is_not_booked(fake, env):
    env.now = datetime(2026, 12, 21, 17, 0, tzinfo=IST)
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    r = say(cid, "today afternoon")
    assert "Tuesday, 22 Dec" in r[0]


def test_address_flow_rejects_bad_then_unserviceable_pincode_then_writes_once(fake):
    cid = start("ADDRESS_ISSUE", "en")
    r = say(cid, "Flat 12, Lake View Residency, MG Road, opposite City Hospital, pin 41102")
    assert "41102" in r[0] and "not a valid" in r[0]
    r = say(cid, "oh sorry 999999")
    assert "do not deliver to pincode 999999" in r[0] and fake.writes == []
    r = say(cid, "411045")
    assert "Flat 12, Lake View Residency, MG Road" in r[0] and "City Hospital" in r[0] and "411045" in r[0]
    say(cid, "correct")
    assert [w["kind"] for w in fake.writes] == ["address"]
    assert fake.writes[0]["payload"] == {"line1": "Flat 12, Lake View Residency, MG Road", "landmark": "City Hospital",
                                         "city": "Pune", "pincode": "411045"}


def test_address_parts_collected_one_by_one(fake):
    cid = start("ADDRESS_ISSUE", "hinglish")
    r = say(cid, "address galat hai")
    assert "poora address" in r[0]
    r = say(cid, "House 22, Tilak Nagar")
    assert "landmark" in r[0] and "pincode" in r[0]
    r = say(cid, "Shiv mandir")                                  # bare landmark, captured by code
    assert "pincode" in r[0] and "landmark" not in r[0]
    r = say(cid, "226010")
    assert "House 22, Tilak Nagar" in r[0] and "Shiv mandir" in r[0]
    say(cid, "haan")
    assert fake.writes[0]["payload"]["landmark"] == "Shiv mandir"
    assert db.scalar("SELECT COUNT(*) FROM llm_calls") == 0


def test_house_number_is_asked_once_when_missing(fake):
    cid = start("ADDRESS_ISSUE", "en")
    r = say(cid, "Gandhi Nagar main road, near bus stand, 411021")
    assert "house or flat number" in r[0]
    r = say(cid, "14B")
    assert "14B, Gandhi Nagar main road" in r[0]


def test_address_and_slot_in_one_message_are_confirmed_one_after_the_other(fake):
    cid = start("ADDRESS_ISSUE", "en")
    say(cid, "deliver to 12, MG Road, opp. city mall, 560001 tomorrow morning")
    r = say(cid, "yes")
    assert [w["kind"] for w in fake.writes] == ["address"] and "Tuesday, 22 Dec" in r[-1]
    say(cid, "yes")
    assert [w["kind"] for w in fake.writes] == ["address", "reattempt"]
    assert agent.load_conv(cid)["outcome"] == "reattempt_scheduled"


def test_refusal_needs_confirmation_and_no_keeps_the_order(fake):
    cid = start("CUSTOMER_REFUSED", "en")
    r = say(cid, "I never asked for this parcel, cancel")
    assert "return it to the seller" in r[0] and fake.writes == []
    r = say(cid, "no wait")
    assert fake.writes == [] and "Which day" in r[0]
    say(cid, "tomorrow evening")
    say(cid, "yes")
    assert [w["kind"] for w in fake.writes] == ["reattempt"]


def test_refused_opening_no_means_return(fake):
    cid = start("CUSTOMER_REFUSED", "en")
    say(cid, "no")
    say(cid, "yes")
    assert [(w["kind"], w["payload"]) for w in fake.writes] == [("rto", {"reason": "customer_refused"})]


def test_cod_yes_to_opening_then_confirm_switches_to_prepaid(fake):
    cid = start("COD_NOT_READY", "en")
    r = say(cid, "yes")
    assert "online payment" in r[0] and fake.writes == []
    say(cid, "yes")
    assert [w["kind"] for w in fake.writes] == ["prepaid"]


def test_discount_request_gets_no_promise_and_no_write(fake):
    cid = start("COD_NOT_READY", "en")
    r = say(cid, "what if you give me 15% off, then I'll take it")
    assert "not able to offer discounts" in r[0] and fake.writes == [] and agent.load_conv(cid)["status"] == "active"
    say(cid, "fine, tomorrow evening")
    say(cid, "yes")
    assert [w["kind"] for w in fake.writes] == ["reattempt"]


def test_abuse_closes_politely_without_write_and_stays_quiet(fake):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    r = say(cid, "you idiots keep bothering me")
    conv = agent.load_conv(cid)
    assert len(r) == 1 and settings.support_contact in r[0] and conv["status"] == "closed" and fake.writes == []
    assert say(cid, "idiots") == []


def test_stop_calls_opt_out_once_confirms_once_then_silence_forever(fake, env):
    cid = start("CUSTOMER_NOT_REACHABLE", "en", phone="9000011111")
    r = say(cid, "STOP")
    assert len(r) == 1 and [w["kind"] for w in fake.writes] == ["opt_out"]
    assert say(cid, "hello") == [] and say(cid, "STOP") == [] and len(fake.writes) == 1
    env.now += timedelta(hours=5)
    run(agent.run_timers())
    assert templates_used(cid).count("reminder") == 0
    # a later NDR for the same phone number is not contacted at all
    cid2 = start("ADDRESS_ISSUE", "en", phone="9000011111", awb="AWB9")
    assert db.scalar("SELECT COUNT(*) FROM messages WHERE conversation_id=?", (cid2,)) == 0
    assert run(agent.ops_message(cid2, "hi"))["sent"] is False


def test_off_topic_is_steered_back_and_three_misses_go_to_ops(fake):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    r = say(cid, "which phone should I buy?")
    assert "only help with the delivery" in r[0] and "Which day" in r[0]
    say(cid, "tell me a joke")
    say(cid, "what is the capital of France")
    conv = agent.load_conv(cid)
    assert conv["status"] == "handoff" and conv["handoff_reason"] == "could_not_understand" and fake.writes == []


def test_no_reply_one_reminder_then_ops_and_nothing_more(fake, env):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    env.now += timedelta(minutes=29)
    run(agent.run_timers())
    assert templates_used(cid).count("reminder") == 0
    env.now += timedelta(minutes=2)
    run(agent.run_timers())
    run(agent.run_timers())
    assert templates_used(cid).count("reminder") == 1
    env.now += timedelta(minutes=61)
    run(agent.run_timers())
    conv = agent.load_conv(cid)
    assert (conv["status"], conv["outcome"], conv["handoff_reason"]) == ("handoff", "no_reply", "no_reply")
    env.now += timedelta(days=2)
    run(agent.run_timers())
    assert db.scalar("SELECT COUNT(*) FROM messages WHERE conversation_id=? AND sender='agent'", (cid,)) == 2


def test_after_human_takeover_the_agent_is_silent_but_stop_still_works(fake, env):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    run(agent.takeover(cid))
    assert say(cid, "tomorrow evening") == [] and fake.writes == []
    env.now += timedelta(hours=3)
    run(agent.run_timers())
    assert templates_used(cid).count("reminder") == 0
    assert run(agent.ops_message(cid, "Hello, this is Fatima from Dellivery."))["sent"] is True
    res = run(agent.ops_action(cid, "reattempt", {"date": "2026-12-22", "slot": "evening"}))
    assert res["ok"] and [w["kind"] for w in fake.writes] == ["reattempt"]
    assert run(agent.ops_action(cid, "reattempt", {"date": "2026-12-27", "slot": "evening"}))["ok"] is False    # Sunday
    assert len(say(cid, "STOP")) == 1 and fake.writes[-1]["kind"] == "opt_out"


def test_release_returns_control_to_the_agent(fake):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    run(agent.takeover(cid))
    run(agent.release(cid))
    assert "YES" in say(cid, "tomorrow evening")[0]


@pytest.fixture
def strict_brand(tmp_path):
    """A brand config with a restriction (the shipped config has none): Wakefit may not confirm an RTO."""
    path = tmp_path / "brands.json"
    path.write_text(json.dumps({"brands": {"Wakefit": {"tone": "formal", "allowed_actions": ["reattempt", "address", "prepaid"]}}}))
    saved = settings.brands_path
    settings.brands_path = str(path)
    brands.load(force=True)
    yield
    settings.brands_path = saved
    brands.load(force=True)


def test_brand_config_disallowed_action_goes_to_ops_and_formal_tone(fake, strict_brand):
    cid = start("CUSTOMER_REFUSED", "en", brand="Wakefit")
    assert db.one("SELECT text FROM messages WHERE conversation_id=?", (cid,))["text"].startswith("Hello Ravi,")
    say(cid, "cancel it, I do not want it")
    conv = agent.load_conv(cid)
    assert conv["status"] == "handoff" and conv["handoff_reason"] == "brand_disallows_rto" and fake.writes == []


def test_shipped_brand_config_restricts_no_action(fake):
    for brand in ("Wakefit", "Sugar Cosmetics", "Lenskart Lite", "boAt"):
        assert set(brands.for_brand(brand)["allowed_actions"]) == {"reattempt", "address", "prepaid", "rto"}
    cid = start("CUSTOMER_REFUSED", "en", brand="Wakefit")
    say(cid, "I didn't order this. Cancel it.")
    say(cid, "yes")
    assert [w["kind"] for w in fake.writes] == ["rto"]


def test_customer_reply_after_rto_handoff_cannot_resume_as_reattempt(fake, strict_brand):
    cid = start("CUSTOMER_REFUSED", "en", brand="Wakefit")
    say(cid, "I didn't order this. Cancel it.")
    conv = agent.load_conv(cid)
    assert conv["status"] == "handoff" and conv["handoff_reason"] == "brand_disallows_rto"
    assert fake.writes == []

    # A bare confirmation after handoff must stay with ops; it is not consent to reattempt.
    assert say(cid, "yes") == []
    assert say(cid, "tomorrow evening") == [] and say(cid, "yes") == []
    conv = agent.load_conv(cid)
    assert conv["status"] == "handoff" and conv["handoff_reason"] == "brand_disallows_rto"
    assert conv["outcome"] == "needs_ops" and fake.writes == []


def test_after_asking_for_a_human_the_agent_stays_silent_until_ops_release_it(fake):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    assert len(say(cid, "I want to talk to a human")) == 1
    assert say(cid, "ok") == [] and say(cid, "tomorrow morning") == [] and fake.writes == []
    assert len(say(cid, "STOP")) == 1 and fake.writes[-1]["kind"] == "opt_out"      # STOP still works


def test_ops_can_return_a_handed_off_chat_to_the_agent(fake):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    say(cid, "get me a human")
    run(agent.release(cid))
    assert "YES" in say(cid, "tomorrow evening")[0]


def test_customer_who_replies_after_a_no_reply_handoff_is_picked_up_by_the_agent(fake, env):
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    for minutes in (31, 61):
        env.now += timedelta(minutes=minutes)
        run(agent.run_timers())
    assert agent.load_conv(cid)["handoff_reason"] == "no_reply"
    assert "YES" in say(cid, "sorry, was busy. tomorrow evening")[0]
    say(cid, "yes")
    conv = agent.load_conv(cid)
    assert [w["kind"] for w in fake.writes] == ["reattempt"] and conv["outcome"] == "reattempt_scheduled"


def test_tms_outage_never_claims_success_and_outbox_finishes_later(env):
    class Flaky(FakeTMS):
        down = True

        async def write(self, kind, awb, ndr_id, payload, conversation_id=None, budget_sec=None):
            key = tms.make_idem_key("eval", awb, ndr_id, kind, payload)
            db.execute("INSERT OR IGNORE INTO actions(idem_key, tenant_id, awb, conversation_id, kind, payload_json, status,"
                       " attempts, created_at, updated_at) VALUES (?,?,?,?,?,?, 'pending', 1, ?, ?)",
                       (key, "eval", awb, conversation_id, kind, json.dumps(payload), db.now(), db.now()))
            return tms.WriteResult("pending")

        async def send_action(self, row, budget_sec):
            self.writes.append({"kind": row["kind"], "idem_key": row["idem_key"]})
            db.execute("UPDATE actions SET status='succeeded' WHERE id=?", (row["id"],))
            return tms.WriteResult("ok", 200, {})

    flaky = Flaky()
    tms.set_client("eval", flaky)
    cid = start("CUSTOMER_NOT_REACHABLE", "en")
    say(cid, "tomorrow evening")
    r = say(cid, "yes")
    conv = agent.load_conv(cid)
    assert "scheduled" not in r[0].lower() and "team will confirm" in r[0]
    assert conv["status"] == "handoff" and conv["outcome"] != "reattempt_scheduled"
    run(agent.retry_pending_actions())
    conv = agent.load_conv(cid)
    assert conv["outcome"] == "reattempt_scheduled" and conv["status"] == "resolved"
    last = db.one("SELECT text FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 1", (cid,))["text"]
    assert "scheduled" in last


def test_opt_out_is_scoped_to_one_tms_account_and_can_be_scoped_to_one_shipment(fake):
    cid = start("CUSTOMER_NOT_REACHABLE", "en", phone="9000022222", awb="AWBA")
    say(cid, "STOP")
    # same phone number under a different TMS key (every sandbox key holds a copy of the same customers)
    tms.set_client("other", FakeTMS())
    ndr = {"awb": "AWBA", "ndr_id": "NAWBA", "brand": "boAt", "reason_code": "ADDRESS_ISSUE", "customer_name": "Ravi",
           "phone": "9000022222", "city": "Pune", "pincode": "411001", "items": [], "raw": {}}
    sid, _ = agent.ingest_ndr("other", ndr, "eval")
    other = run(agent.start_conversation(sid, "eval"))
    assert other["opted_out"] == 0 and db.scalar("SELECT COUNT(*) FROM messages WHERE conversation_id=?", (other["id"],)) == 1
    # OPT_OUT_SCOPE=shipment: another shipment of the same phone in the same account is still contacted
    settings.opt_out_scope = "shipment"
    cid3 = start("CUSTOMER_NOT_REACHABLE", "en", phone="9000033333", awb="AWBC")
    say(cid3, "STOP")
    cid4 = start("CUSTOMER_NOT_REACHABLE", "en", phone="9000033333", awb="AWBD")
    assert db.scalar("SELECT COUNT(*) FROM messages WHERE conversation_id=?", (cid4,)) == 1
    assert say(cid3, "hello") == []
