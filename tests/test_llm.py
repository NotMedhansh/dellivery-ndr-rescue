"""The LLM path with a fake model: what it is sent (masked), how its JSON is validated, and the fallbacks."""
import json

import httpx
import pytest

from app import agent, db, llm, nlu, tms
from app.config import settings
from scripts.run_eval import FakeTMS
from tests.conftest import run


@pytest.fixture
def model(env):
    """Switch the LLM on and capture every request. `model.reply` is what the fake model answers."""
    class Model:
        reply = {"intent": "reschedule", "day": "day_after_tomorrow", "slot": "evening", "language": "hinglish"}
        status = 200
        requests = []

        def handler(self, request):
            self.requests.append(json.loads(request.content))
            if self.status != 200:
                return httpx.Response(self.status, text="upstream error")
            content = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                             "usage": {"prompt_tokens": 400, "completion_tokens": 40}})

    m = Model()
    m.requests = []
    llm.transport = httpx.MockTransport(m.handler)
    settings.llm_api_key, settings.llm_base_url, settings.llm_model = "test-key", "http://llm.test/v1", "test-model"
    settings.nlu_mode = "hybrid"
    settings.llm_price_in, settings.llm_price_out, settings.usd_inr = 0.5, 1.0, 90.0
    tms.set_client("eval", FakeTMS())
    return m


def start(reason="CUSTOMER_NOT_REACHABLE"):
    ndr = {"awb": "AWBL", "ndr_id": "NL", "brand": "Plum", "reason_code": reason, "payment_mode": "COD", "cod_amount": 500,
           "customer_name": "Meena Iyer", "phone": "9840012345", "preferred_language": "en", "line1": "5, Temple Street",
           "city": "Chennai", "pincode": "600020", "items": [], "raw": {}}
    sid, _ = agent.ingest_ndr("eval", ndr, "eval")
    return run(agent.start_conversation(sid, "eval"))["id"]


def test_confident_rule_result_does_not_call_the_llm_in_hybrid_mode(model):
    cid = start()
    run(agent.handle_customer_message(cid, "tomorrow evening please"))
    assert model.requests == []


def test_unsure_message_goes_to_llm_and_code_computes_the_date(model):
    cid = start()
    reply = run(agent.handle_customer_message(cid, "kal nahi ho payega, parso shaam ko aana"))
    assert len(model.requests) == 1 and "Wednesday" not in reply[0] and "Budhvar, 23 Dec" in reply[0] and "shaam" in reply[0]
    row = db.one("SELECT * FROM llm_calls")
    assert row["ok"] == 1 and row["prompt_tokens"] == 400 and row["cost_inr"] == pytest.approx((400 * 0.5 + 40 * 1.0) / 1e6 * 90)


def test_llm_never_sees_phone_pincode_name_or_address(model):
    settings.nlu_mode = "llm_first"
    model.reply = {"intent": "address_update", "day": "none", "slot": "none", "language": "en"}
    cid = start("ADDRESS_ISSUE")
    text = ("This is Meena Iyer, my number is 9840012345. Courier came to the wrong place. "
            "Correct one is Door 14, Kamaraj Salai, Mylapore, near Kapaleeshwarar temple, 600004")
    reply = run(agent.handle_customer_message(cid, text))
    sent = json.dumps(model.requests[-1], ensure_ascii=False)
    for secret in ("9840012345", "600004", "Meena", "Kamaraj", "Door 14", "Kapaleeshwarar", "Temple Street"):
        assert secret not in sent, secret
    assert "[ADDRESS]" in sent
    # ...and the address was still captured, by code
    assert "Door 14, Kamaraj Salai, Mylapore" in reply[0] and "Kapaleeshwarar temple" in reply[0] and "600004" in reply[0]
    assert "9840012345" not in db.one("SELECT prompt_masked FROM llm_calls ORDER BY id DESC")["prompt_masked"]


@pytest.mark.parametrize("bad", ["not json at all", '{"intent": "give_refund", "slot": "evening"}',
                                 '{"intent": "reschedule", "slot": "midnight"}', '{"day": "tomorrow"}', ""])
def test_invalid_llm_output_is_discarded_and_rules_answer_instead(model, bad):
    model.reply = bad
    und = run(nlu.understand("kal nahi, parso shaam ko aana", {"state": "await_intent"}))
    assert und.source == "rules" and und.day_offset == 2 and und.slot == "evening"
    assert db.one("SELECT ok FROM llm_calls")["ok"] == 0


def test_llm_outage_falls_back_to_rules(model):
    model.status = 500
    cid = start()
    reply = run(agent.handle_customer_message(cid, "kal nahi, parso shaam ko aana"))
    assert reply and "23 Dec" in reply[0]


def test_stop_is_decided_by_code_even_in_llm_first_mode(model):
    settings.nlu_mode = "llm_first"
    model.reply = {"intent": "smalltalk"}
    cid = start()
    reply = run(agent.handle_customer_message(cid, "STOP"))
    assert model.requests == [] and len(reply) == 1 and agent.load_conv(cid)["opted_out"] == 1


def test_llm_cannot_make_the_agent_write_without_confirmation_or_promise_anything(model):
    settings.nlu_mode = "llm_first"
    fake = tms.get_client("eval")
    model.reply = {"intent": "confirm_yes"}                    # a wrong/hostile model says "yes" to the opening message
    cid = start()
    run(agent.handle_customer_message(cid, "hmm"))
    assert fake.writes == []
    model.reply = {"intent": "ask_incentive"}
    reply = run(agent.handle_customer_message(cid, "kuch kam karo na"))
    assert fake.writes == [] and "nahi de sakta" in reply[0]


def test_json_in_code_fence_is_accepted():
    assert llm.parse_llm_json('```json\n{"intent": "pay_online", "day": null, "slot": null}\n```').intent == "pay_online"
    assert llm.LLMResult(intent="reschedule", day="weekday", weekday="fri").day_fields() == {"weekday": 4}
    assert llm.LLMResult(intent="reschedule", day="in_n_days", n_days=3).day_fields() == {"day_offset": 3}
