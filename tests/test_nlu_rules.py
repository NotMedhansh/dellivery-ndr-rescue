"""Phrasings here are deliberately NOT the ones in the sample file."""
import pytest

from app import nlu_rules as R


def parse(text, **ctx):
    return R.parse(text, {"state": "await_intent", **ctx})


@pytest.mark.parametrize("text", ["STOP", "stop", "Stop.", "please stop", "Stop messaging me", "unsubscribe",
                                  "don't message me again", "mujhe message mat karo", "मुझे संदेश मत भेजो",
                                  "ok fine but STOP now", "stop bhejna band karo"])
def test_stop_variants_opt_out(text):
    und = parse(text)
    assert und.intent == "opt_out" and und.hard


@pytest.mark.parametrize("text", ["You people are useless idiots, stop wasting my time", "bakwas service hai tumhari",
                                  "तुम सब पागल हो", "நீங்கள் முட்டாள்"])
def test_abuse_is_not_opt_out(text):
    assert parse(text).intent == "abuse"


def test_brand_name_bewakoof_is_not_abuse():
    assert parse("mera Bewakoof order kal subah bhej do", brand="Bewakoof").intent == "reschedule"
    assert parse("tum bewakoof ho", brand="Plum").intent == "abuse"


@pytest.mark.parametrize("text,offset,slot", [
    ("can you come tomorrow evening", 1, "evening"),
    ("day after tomorrow, morning please", 2, "morning"),
    ("aaj shaam ko aa jao", 0, "evening"),
    ("parso dopahar tak bhej dena", 2, "afternoon"),
    ("कल सुबह आ जाइए", 1, "morning"),
    ("நாளை மறுநாள் காலை அனுப்புங்கள்", 2, "morning"),
    ("in 3 days around 5 pm", 3, "evening"),
    ("teen din baad subah", 3, "morning"),
])
def test_day_and_slot(text, offset, slot):
    und = parse(text)
    assert (und.intent, und.day_offset, und.slot) == ("reschedule", offset, slot)


def test_weekday_date_and_clock_time():
    und = parse("Friday at 10:30 am works")
    assert und.weekday == 4 and und.slot == "morning"
    und = parse("24th evening")
    assert und.day_of_month == 24 and und.slot == "evening"
    und = parse("deliver on 23 dec afternoon")
    assert (und.day_of_month, und.month, und.slot) == (23, 12, "afternoon")


def test_two_days_in_one_message_is_low_confidence_so_the_llm_is_asked():
    und = parse("kal nahi, parso shaam ko aana")
    assert und.intent == "reschedule" and und.confidence < 0.8 and und.day_offset == 2


def test_day_word_in_an_unrelated_question_is_off_topic():
    assert parse("who is winning the election today?").intent == "off_topic"


@pytest.mark.parametrize("text,intent", [
    ("I didn't order anything like this", "refuse_order"), ("mujhe nahi chahiye, wapas kar do", "refuse_order"),
    ("இது வேண்டாம்", "refuse_order"), ("can I do gpay?", "pay_online"), ("card se payment kar dunga", "pay_online"),
    ("any coupon or cashback?", "ask_incentive"), ("free delivery do toh lunga", "ask_incentive"),
    ("10% kam karo", "ask_incentive"), ("I want to talk to a human", "ask_human"), ("haan ji", "confirm_yes"),
    ("சரி", "confirm_yes"), ("nahi", "confirm_no"), ("that's wrong", "confirm_no"), ("thanks", "smalltalk"),
    ("yes I want it", "wants_delivery"),
])
def test_other_intents(text, intent):
    assert parse(text).intent == intent


def test_address_parser_variants():
    a = R.parse_address("my address is H.No. 45/2, Nehru Street, T Nagar, opp. Apollo pharmacy, Chennai 600017")
    assert a["pincode"] == "600017" and a["landmark"] == "Apollo pharmacy" and a["line1"].startswith("H.No. 45/2, Nehru Street")
    a = R.parse_address("Naya pata: 12-B, Rajendra Nagar, Durga mandir ke saamne, pin 800016")
    assert (a["line1"], a["landmark"], a["pincode"]) == ("12-B, Rajendra Nagar", "Durga mandir", "800016")
    a = R.parse_address("புதிய முகவரி: 7, காந்தி தெரு, பஸ் ஸ்டாண்ட் அருகில், பின்கோடு 641001")
    assert a["pincode"] == "641001" and a["landmark"] == "பஸ் ஸ்டாண்ட்" and "காந்தி தெரு" in a["line1"]
    a = R.parse_address("Flat 4B Rose Villa near water tank 600042")
    assert (a["line1"], a["landmark"], a["pincode"]) == ("Flat 4B Rose Villa", "water tank", "600042")


def test_bad_pincodes_are_flagged_not_accepted():
    assert R.parse_address("pincode 41102")["bad_pincodes"] == ["41102"]
    assert R.parse_address("Flat 2, MG Road, near zoo, pin 5600381")["bad_pincodes"] == ["5600381"]
    assert "pincode" not in R.parse_address("pin 012345")
    assert parse("Sorry, 411021 hai", state="await_address").address["pincode"] == "411021"
    assert parse("पिनकोड ४११०२१", state="await_address").address["pincode"] == "411021"


def test_house_number_is_not_mistaken_for_a_date_or_pincode():
    und = parse("Address: House 14, 2nd Cross, Kamaraj Nagar, near Hanuman temple, 411021", reason_code="ADDRESS_ISSUE")
    assert und.intent == "address_update" and und.day_of_month is None and und.address["line1"] == "House 14, 2nd Cross, Kamaraj Nagar"


def test_address_plus_slot_in_one_message():
    und = parse("deliver to 12, MG Road, opp. city mall, 560001 tomorrow morning")
    assert und.intent == "address_update" and und.address["line1"] == "12, MG Road" and (und.day_offset, und.slot) == (1, "morning")


@pytest.mark.parametrize("text,lang", [("कल शाम को", "hi"), ("நாளை காலை", "ta"), ("kal subah aa jao", "hinglish"),
                                       ("please deliver tomorrow", "en"), ("naalai kaalai vaanga", "ta")])
def test_language_detection(text, lang):
    assert R.detect_language(text) == lang


def test_language_is_kept_when_message_has_no_signal():
    assert R.detect_language("STOP", "hi") == "hi" and R.detect_language("560038", "ta") == "ta"


@pytest.mark.parametrize("text", ["no no dont return it", "I never said cancel", "cancel mat karo", "कैंसिल मत करो"])
def test_negated_refusal_is_not_a_refusal(text):
    assert R.parse(text, {"reason_code": "CUSTOMER_REFUSED"}).intent == "wants_delivery"


def test_rejected_slot_is_not_taken_as_the_choice():
    assert R.parse("ok but not morning", {}).intent == "confirm_no"


def test_already_paid_does_not_offer_a_payment_switch():
    assert R.parse("I already paid online", {}).intent != "pay_online"
