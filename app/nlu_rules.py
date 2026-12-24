"""Deterministic understanding of a customer message.

This module does three jobs:
1. Hard rules that must never depend on a model: STOP detection, pincodes, address extraction.
2. A lexicon-based intent/slot parser (English, Hinglish, Hindi, Tamil) that is the fallback when the
   LLM is off, slow or returns bad JSON.
3. A confidence score, so app/nlu.py can decide whether the LLM needs to be asked at all.

The lexicons are general vocabulary (day words, slot words, yes/no words...), not sample sentences.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .pii import normalize_digits

INTENTS = (
    "reschedule", "wants_delivery", "address_update", "pay_online", "refuse_order",
    "confirm_yes", "confirm_no", "opt_out", "abuse", "ask_incentive", "ask_human",
    "off_topic", "smalltalk", "unclear",
)


@dataclass
class Understanding:
    intent: str = "unclear"
    confidence: float = 0.0
    day_offset: Optional[int] = None
    weekday: Optional[int] = None          # 0 = Monday
    day_of_month: Optional[int] = None
    month: Optional[int] = None
    slot: Optional[str] = None
    address: dict = field(default_factory=dict)   # line1, landmark, pincode, bad_pincodes, span
    language: Optional[str] = None
    hard: bool = False                     # True = decided by a non-negotiable rule, never overridden
    source: str = "rules"

    @property
    def has_day(self) -> bool:
        return self.day_offset is not None or self.weekday is not None or self.day_of_month is not None

    def summary(self) -> dict:
        """Safe-to-log view (no address text)."""
        return {
            "intent": self.intent, "confidence": round(self.confidence, 2), "day_offset": self.day_offset,
            "weekday": self.weekday, "day_of_month": self.day_of_month, "slot": self.slot,
            "has_address": bool(self.address.get("line1") or self.address.get("landmark")),
            "has_pincode": bool(self.address.get("pincode")), "language": self.language, "source": self.source,
        }


# ----------------------------------------------------------------------------- helpers

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_TAMIL = re.compile(r"[\u0B80-\u0BFF]")
_ROMAN_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?")


def _roman(words: str) -> re.Pattern:
    """Whole-word matcher for Roman-script words/phrases given as a | separated list."""
    parts = [re.escape(w.strip()).replace(r"\ ", r"\s+") for w in words.split("|") if w.strip()]
    return re.compile(r"(?<![a-z])(?:" + "|".join(parts) + r")(?![a-z])")


def _indic(words: str) -> re.Pattern:
    """Matcher for Devanagari/Tamil words: must not start in the middle of another word."""
    parts = [re.escape(w.strip()).replace(r"\ ", r"\s+") for w in words.split("|") if w.strip()]
    return re.compile(r"(?<![\u0900-\u097F\u0B80-\u0BFF])(?:" + "|".join(parts) + r")")


def _indic_exact(words: str) -> re.Pattern:
    parts = [re.escape(w.strip()) for w in words.split("|") if w.strip()]
    return re.compile(
        r"(?<![\u0900-\u097F\u0B80-\u0BFF])(?:" + "|".join(parts) + r")(?![\u0900-\u097F\u0B80-\u0BFF])"
    )


def _any(text: str, *patterns: re.Pattern) -> bool:
    return any(p.search(text) for p in patterns)


# ----------------------------------------------------------------------------- language

_HINGLISH = set(
    "hai hain nahi nahin nhi haan han kal parso parson aaj subah shaam sham dopahar dopeher karo kar bhej "
    "bhejo mera meri mujhe kya tha thi hoon hu aap bhaiya bhai chahiye theek thik sahi galat wapas vapas ghar "
    "paas abhi baad din lunga lungi toh bhi kyun kyu mat raha rahi jao aao aana dijiye dijiyega kripya pata "
    "karna karta karti sakta sakti hota wala nahi ji accha acha batao bata aur lekin magar yeh woh kaun "
    "kab kahan kaise kitna paise paisa rupaye bilkul zaroor jaldi der wahi yahi liye".split()
)
_TANGLISH = set(
    "naalai nalaiku naalaiku venum vendam vendaam illai illa aama aamam sari anuppunga anuppu vaanga vanga "
    "kaalai maalai madhiyam mathiyam inniku innaiku panam mudiyum enakku theriyadhu veedu pakkathula "
    "pannunga seiyunga marunaal irukku illaya eppo enna romba nandri".split()
)
_ENGLISH_HINT = set(
    "the is it please deliver tomorrow today morning evening afternoon address wrong order want yes no correct "
    "pay online can you i my was not did never return cancel after day send me and will this what".split()
)


def detect_language(text: str, current: Optional[str] = None) -> Optional[str]:
    """en | hinglish | hi | ta, or `current` when the message gives no signal (e.g. 'STOP', a bare pincode)."""
    deva, tamil = len(_DEVANAGARI.findall(text)), len(_TAMIL.findall(text))
    if deva or tamil:
        return "hi" if deva >= tamil else "ta"
    words = _ROMAN_WORD.findall(text.lower())
    if not words:
        return current
    if sum(w in _TANGLISH for w in words) >= 1:
        return "ta"
    if sum(w in _HINGLISH for w in words) >= 1:
        return "hinglish"
    if sum(w in _ENGLISH_HINT for w in words) >= 1 or len(words) >= 4:
        return "en"
    return current


# ----------------------------------------------------------------------------- lexicons

# Opt-out. "stop" inside a longer angry sentence ("stop wasting my time") is NOT an opt-out; a bare STOP,
# an upper-case STOP token, or "stop/don't" + a messaging word is.
_STOP_BARE = re.compile(
    r"^\W*(?:please\s+|pls\s+|plz\s+)?(?:stop|unsubscribe|opt\s*-?\s*out|stop\s+it|stop\s+all|stop\s+now|"
    r"band\s+karo|band\s+kar\s+do|बंद\s+करो|बंद\s+कीजिए|स्टॉप|நிறுத்து|நிறுத்துங்கள்|ஸ்டாப்)\W*(?:please|pls|plz)?\W*$"
)
_STOP_UPPER = re.compile(r"(?<![A-Za-z])STOP(?![A-Za-z])")
_MSG_WORD = r"(?:messag\w*|msgs?|msg|text\w*|sms|whatsapp\w*|contact\w*|ping\w*|sending|send)"
_STOP_PHRASE = re.compile(
    r"(?<![a-z])(?:stop|unsubscribe|opt\s*out|do\s*n[o']?t|dont|never|no\s+more)\s+(?:\w+\s+){0,3}?" + _MSG_WORD
    + r"|(?:bhejna|bhejne|bhejana)\s+(?:band|bandh)"
    + r"|" + _MSG_WORD + r"\s+(?:\w+\s+){0,2}?(?:mat|band|bandh|nahi|na)\s+(?:\w+\s+)?(?:karo|karna|kijiye|kariye|bhejo|bhejna|bhejiye|kar\s+do)"
    r"|(?:संदेश|मैसेज|मेसेज)\s+(?:\S+\s+){0,2}?(?:मत|बंद|न)\s"
    r"|(?:மெசேஜ்|செய்தி|குறுஞ்செய்தி)\S*\s+(?:\S+\s+){0,2}?(?:வேண்டாம்|நிறுத்த|அனுப்பாத)"
)

_ABUSE_STRONG = (
    _roman(
        "idiot|idiots|stupid|fool|fools|bastard|bastards|moron|morons|shut up|go to hell|get lost|fuck|fucking|"
        "fuck off|bullshit|shit|asshole|bloody|scammers|fraudsters|cheaters|pagal|paagal|chutiya|chutiye|kamina|"
        "kamine|kutta|kutte|harami|haramkhor|saala|saale|gadha|gadhe|ullu|bakwas|bhaad mein|dimaag mat khao|"
        "dimag mat khao|sir mat khao|bhosdi|madarchod|behenchod|loosu|poda|podi|naaye|muttal"
    ),
    _indic(
        "पागल|बेवकूफ|कमीने|कमीना|कुत्ते|कुत्ता|हरामी|बकवास|दिमाग मत खा|भाड़ में|गधे|उल्लू|"
        "முட்டாள்|நாய்|போடா|போடி|லூசு|பைத்திய"
    ),
)
_ABUSE_MILD = (
    _roman(
        "useless|worst|pathetic|nonsense|wasting my time|waste of time|bekaar|bekar|ghatiya|faltu|"
        "pareshan mat|tang mat|disturb mat|irritating|harass|harassing|harassment"
    ),
    _indic("बेकार|घटिया|फालतू|परेशान मत|तंग मत|பயனற்ற|தொல்லை|மோசம்|கேவல"),
)
_BEWAKOOF = _roman("bewakoof|bevkoof|bewakuf|bewkoof")   # also a brand name: handled separately

_INCENTIVE = (
    _roman(
        "discount|discounts|refund|refunds|cashback|cash back|coupon|coupons|voucher|promo|offer|offers|"
        "free delivery|free shipping|for free|free mein|free me|muft|compensation|compensate|price kam|"
        "daam kam|rate kam|paise kam|paisa wapas|paise wapas|paisa vapas|paise vapas|money back|"
        "price reduction|reduce the price|kam karo|concession|chhoot|chhut"
    ),
    _indic(
        "छूट|रिफंड|डिस्काउंट|मुफ्त|मुफ़्त|कैशबैक|पैसे वापस|पैसा वापस|दाम कम|"
        "தள்ளுபடி|ரீஃபண்ட்|ரீபண்ட்|இலவச|கேஷ்பேக்|பணம் திரும்ப|விலை குறை"
    ),
)
_OFF_PERCENT = re.compile(r"\d+\s*%")

_REFUSE = (
    _roman(
        "never ordered|not ordered|did not order|didn't order|didnt order|have not ordered|haven't ordered|"
        "not my order|wrong order|cancel|cancelled|cancellation|cancel it|do not want|don't want|dont want|"
        "no longer want|not interested|not needed|not required|return it|send it back|take it back|refuse|refused|"
        "order nahi kiya|order nahin kiya|order hi nahi kiya|order nhi kiya|nahi chahiye|nahin chahiye|"
        "nhi chahiye|nahi chaiye|nahi lena|nahin lena|nhi lena|wapas le jao|vapas le jao|wapas bhej|vapas bhej|"
        "wapas kar|vapas kar|mat bhejo|mat lao|mana kar|vendam|vendaam|order pannala|venda"
    ),
    _indic(
        "नहीं चाहिए|ऑर्डर नहीं किया|आर्डर नहीं किया|ऑर्डर ही नहीं किया|रद्द|कैंसिल|वापस ले|वापस भेज|वापस कर|"
        "नहीं लेना|मत भेज|வேண்டாம்|ஆர்டர் செய்யவில்லை|ஆர்டர் பண்ணல|ரத்து|திருப்பி அனுப்ப|கேன்சல்"
    ),
)

_PAY = (
    _roman(
        "pay online|online pay|online payment|pay now|pay by|pay via|pay through|upi|prepaid|pre paid|pre-paid|"
        "payment link|pay link|gpay|google pay|phonepe|phone pe|paytm|net banking|netbanking|debit card|"
        "credit card|card se|online|qr|qr code|bhim|link bhej|link bhejo|link send"
    ),
    _indic("ऑनलाइन|आनलाइन|भुगतान|यूपीआई|पेमेंट लिंक|ஆன்லைன்|ஆன்லைனில்|யுபிஐ|பணம் செலுத்த|பேமெண்ட்"),
)

_WANT = (
    _roman(
        "i want it|want it|want the order|want my order|i want|need it|deliver|delivery|redeliver|re-deliver|"
        "send it|bring it|come again|try again|chahiye|chaiye|bhej do|bhejo|bhej dijiye|aa jao|aa jaiye|"
        "le lunga|le lungi|le lenge|lena hai|venum|vendum|anuppunga|vaanga"
    ),
    _indic("चाहिए|भेज द|आ जाइए|आ जाओ|ले लूँगा|ले लूंगा|लेना है|வேண்டும்|அனுப்புங்கள்|வாருங்கள்|வாங்க"),
)

_YES = (
    _roman(
        "yes|yeah|yep|yup|ya|yea|ok|okay|okk|k|correct|right|confirm|confirmed|sure|fine|done|perfect|"
        "sounds good|go ahead|proceed|agreed|haan|han|haa|ha|hanji|haanji|ji|ji haan|sahi|sahi hai|theek|thik|"
        "theek hai|thik hai|bilkul|kar do|kar dijiye|ho jayega|chalega|aama|aamam|sari|seri|ok da"
    ),
    _indic_exact("हाँ|हां|हा|जी|सही|ठीक|बिल्कुल|बिलकुल|ओके|ஆம்|ஆமா|ஆமாம்|சரி|ஓகே|சரியானது"),
)
_NO = (
    _roman(
        "no|nope|nah|not correct|incorrect|wrong|not right|change|nahi|nahin|nhi|nai|galat|sahi nahi|"
        "theek nahi|illai|illa|thappu|thavaru"
    ),
    _indic_exact("नहीं|नही|गलत|ग़लत|இல்லை|தவறு|வேண்டாம்|இல்ல"),
)
_HUMAN = (
    _roman(
        "human|real person|customer care|customer support|representative|executive|call me|call back|callback|"
        "talk to someone|speak to someone|speak to a person|talk to a person|agent se baat|kisi se baat|"
        "baat karni|baat karna|phone karo|call karo|supervisor|manager"
    ),
    _indic("बात करनी|बात करना|फोन कर|कॉल कर|கால் பண்ணுங்க|பேச வேண்டும்|அழைக்கவும்"),
)
_SMALLTALK = _roman("hi|hello|hey|hii|namaste|namaskar|thanks|thank you|thankyou|thx|ty|dhanyavad|shukriya|nandri|vanakkam|good morning|good evening")
_SMALLTALK_INDIC = _indic("नमस्ते|धन्यवाद|शुक्रिया|நன்றி|வணக்கம்")
_DELIVERY_WORD = (
    _roman(
        "order|parcel|package|courier|delivery|deliver|shipment|address|pata|pincode|pin|slot|time|samay|"
        "bhej|saman|saaman|product|item|cod|cash|payment|pay"
    ),
    _indic("ऑर्डर|पार्सल|डिलीवरी|पता|सामान|कूरियर|ஆர்டர்|பார்சல்|டெலிவரி|முகவரி|பொருள்|கூரியர்"),
)
_ADDRESS_WORD = (
    _roman("address|adress|addres|pata|location|pincode|pin code|landmark|house number|house no|ghar ka number|makan number"),
    _indic("पता|पते|पिनकोड|पिन कोड|लैंडमार्क|मकान नंबर|முகவரி|பின்கோடு|பின் கோடு|அடையாளம்"),
)
_NEGATION = (
    _roman("not|no|don't|dont|do not|never|nahi|nahin|nhi|mat|na|illai|vendam"),
    _indic("नहीं|नही|मत|இல்லை|வேண்டாம்"),
)
_PAST = (_roman("tha|thi|the|was|were|wasn't|yesterday"), _indic_exact("था|थी|थे"))

# "don't cancel", "I never said cancel", "cancel mat karo": the opposite of a refusal
_NOT_REFUSING = re.compile(
    r"(?<![a-z])(?:don'?t|do not|never|did not|didn'?t|not)(?:\s+(?:want to|wanted to|say|said|ask(?:ed)? to|ever))*"
    r"\s+(?:cancel\w*|return\w*|refuse\w*|send it back|take it back)(?:\s+(?:it|this|the order))?"
    r"|(?<![a-z])(?:cancel|return|wapas|vapas)\s+(?:mat|nahi|nahin|na)(?![a-z])(?:\s+(?:karo|karna|kar|kiya|bhejo))?"
    r"|(?:कैंसिल|रद्द|वापस)\s+(?:मत|नहीं)(?:\s+(?:करो|करना|करें|किया|भेजो))?")
_ALREADY_PAID = re.compile(r"already\s+paid|paid\s+already|pehle\s+hi\s+pay|payment\s+ho\s+(?:gaya|chuka)")
_NOT_SLOT = re.compile(r"(?<![a-z])not\s+(?:in\s+the\s+)?(?:morning|afternoon|evening)(?![a-z])")

# ----------------------------------------------------------------------------- day / slot

_DAY_PATTERNS: list[tuple[re.Pattern, int]] = [
    (re.compile(r"day\s+after\s+tomm?orr?ow|(?<![a-z])day\s+after(?![a-z])|overmorrow|(?<![a-z])(?:parso|parson|parsu|parsoon)(?![a-z])"), 2),
    (re.compile(r"परसों|परसो|நாளை\s*மறுநாள்|நாளைக்கு\s*மறுநாள்|நாளன்னைக்கு|naalai\s+marunaal|nalai\s+marunal"), 2),
    (re.compile(r"(?<![a-z])(?:narso|narson|tarso)(?![a-z])|नरसों|तरसों"), 3),
    (re.compile(r"(?<![a-z])(?:tomorrow|tomorow|tommorow|tommorrow|tmrw|tmr|tmrow|2morrow|2moro|kal|naalai|nalai|naalaiku|nalaiku)(?![a-z])"), 1),
    (re.compile(r"(?<![\u0900-\u097F])कल(?![\u0900-\u097F])|நாளை|நாளைக்கு"), 1),
    (re.compile(r"(?<![a-z])(?:today|tonight|aaj|aj|innaiku|inniku|indru)(?![a-z])"), 0),
    (re.compile(r"(?<![\u0900-\u097F])आज(?![\u0900-\u097F])|இன்று|இன்னைக்கு|இன்றைக்கு"), 0),
]
_NUM_WORD = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4,
             "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "ஒரு": 1, "இரண்டு": 2, "மூன்று": 3, "நான்கு": 4}
_IN_N_DAYS = re.compile(
    r"(?:in|after|within)\s+(\d|one|two|three|four|five)\s+days?"
    r"|(\d|ek|do|teen|char|chaar)\s+din\s+(?:baad|bad|mein|me|ke\s+baad)"
    r"|(\d|एक|दो|तीन|चार)\s*दिन\s*(?:बाद|में)"
    r"|(\d|ஒரு|இரண்டு|மூன்று|நான்கு)\s*நாள்?(?:\s*கழித்து|\s*பிறகு|களில்)"
)
_WEEKDAYS: list[tuple[re.Pattern, int]] = [
    (re.compile(r"(?<![a-z])(?:monday|mon|somvar|somwar)(?![a-z])|सोमवार|திங்கள்"), 0),
    (re.compile(r"(?<![a-z])(?:tuesday|tue|tues|mangalvar|mangalwar)(?![a-z])|मंगलवार|செவ்வாய்"), 1),
    (re.compile(r"(?<![a-z])(?:wednesday|wed|budhvar|budhwar)(?![a-z])|बुधवार|புதன்"), 2),
    (re.compile(r"(?<![a-z])(?:thursday|thu|thur|thurs|guruvar|guruwar|brihaspativar)(?![a-z])|गुरुवार|बृहस्पतिवार|வியாழன்|வியாழக்"), 3),
    (re.compile(r"(?<![a-z])(?:friday|fri|shukravar|shukrawar)(?![a-z])|शुक्रवार|வெள்ளி"), 4),
    (re.compile(r"(?<![a-z])(?:saturday|sat|shanivar|shaniwar)(?![a-z])|शनिवार|சனிக்|சனி(?![\u0B80-\u0BFF])"), 5),
    (re.compile(r"(?<![a-z])(?:sunday|sun|ravivar|raviwar|itwar|itvar)(?![a-z])|रविवार|इतवार|ஞாயிறு|ஞாயிற்று"), 6),
]
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_MONTH_RE = "(" + "|".join(_MONTHS) + r")[a-z]*"
_DATE_PATTERNS = [
    (re.compile(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?" + _MONTH_RE), "dm"),
    (re.compile(_MONTH_RE + r"\s+(\d{1,2})(?:st|nd|rd|th)?(?!\d)"), "md"),
    (re.compile(r"(?<![\d/-])(\d{1,2})[/-](\d{1,2})(?:[/-]\d{2,4})?(?![\d/-])"), "dn"),
    (re.compile(r"(?<!\d)(\d{1,2})\s*(?:tarikh|tareekh|tarik|taareekh|तारीख|तारीख़|தேதி)"), "d"),
    (re.compile(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)(?![a-z])"), "d"),
]

_SLOT_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?<![a-z])(?:morning|mornin|subah|subha|savere|sawere|kaalai|kalai|forenoon|before\s+noon|a\.m\.)(?![a-z])|सुबह|सवेरे|காலை|காலையில்"), "morning"),
    (re.compile(r"(?<![a-z])(?:afternoon|noon|dopahar|dopeher|dophar|dupahar|madhiyam|mathiyam|lunch\s*time|lunch)(?![a-z])|दोपहर|மதியம்|மத்தியான|பிற்பகல்"), "afternoon"),
    (re.compile(r"(?<![a-z])(?:evening|eve|shaam|sham|maalai|malai|night|raat|tonight)(?![a-z])|शाम|रात|மாலை|சாயங்கால|இரவு"), "evening"),
]
_CLOCK = re.compile(r"(?<!\d)(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)(?![a-z])")
_CLOCK24 = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
_BAJE = re.compile(r"(?<!\d)(\d{1,2})\s*(?:baje|bje|बजे|மணி)")


def _slot_for_hour(hour: int) -> str:
    return "morning" if hour < 12 else ("afternoon" if hour < 16 else "evening")


def find_days(text: str) -> list[tuple[int, str, object]]:
    """All day references as (position, kind, value); kind in offset | weekday | date."""
    found: list[tuple[int, str, object]] = []
    work = text
    for pattern, offset in _DAY_PATTERNS:
        for m in pattern.finditer(work):
            found.append((m.start(), "offset", offset))
        work = pattern.sub(lambda m: " " * len(m.group(0)), work)   # so "day after tomorrow" != "tomorrow"
    for m in _IN_N_DAYS.finditer(work):
        raw = next(g for g in m.groups() if g)
        n = int(raw) if raw.isdigit() else _NUM_WORD.get(raw)
        if n is not None:
            found.append((m.start(), "offset", n))
    for pattern, wd in _WEEKDAYS:
        for m in pattern.finditer(work):
            found.append((m.start(), "weekday", wd))
    for pattern, kind in _DATE_PATTERNS:
        for m in pattern.finditer(work):
            try:
                if kind == "dm":
                    value = (int(m.group(1)), _MONTHS.index(m.group(2)[:3]) + 1)
                elif kind == "md":
                    value = (int(m.group(2)), _MONTHS.index(m.group(1)[:3]) + 1)
                elif kind == "dn":
                    value = (int(m.group(1)), int(m.group(2)))
                else:
                    value = (int(m.group(1)), None)
            except (ValueError, IndexError):
                continue
            if 1 <= value[0] <= 31 and (value[1] is None or 1 <= value[1] <= 12):
                found.append((m.start(), "date", value))
        work = pattern.sub(lambda m: " " * len(m.group(0)), work)
    return sorted(found, key=lambda x: x[0])


def find_slots(text: str) -> list[tuple[int, str]]:
    found = [(m.start(), slot) for pattern, slot in _SLOT_PATTERNS for m in pattern.finditer(text)]
    for m in _CLOCK.finditer(text):
        hour = int(m.group(1)) % 12 + (12 if m.group(3).startswith("p") else 0)
        found.append((m.start(), _slot_for_hour(hour)))
    for m in _CLOCK24.finditer(text):
        found.append((m.start(), _slot_for_hour(int(m.group(1)))))
    for m in _BAJE.finditer(text):
        hour = int(m.group(1))
        if 1 <= hour <= 12:   # "5 baje" has no am/pm: read it the way a delivery slot would be meant
            found.append((m.start(), "morning" if 7 <= hour <= 11 else ("afternoon" if hour in (12, 1, 2, 3) else "evening")))
    return sorted(found, key=lambda x: x[0])


# ----------------------------------------------------------------------------- address

_PIN_MARK = r"(?:pin\s*-?\s*code|pincode|pin|zip\s*code|zip|postal\s*code|पिन\s*कोड|पिनकोड|पिन|பின்\s*கோடு|பின்கோடு|பின்)"
_PIN_EXPR = re.compile(
    r"(?:(?<![a-z])" + _PIN_MARK + r"\s*(?:no\.?|number|is|hai|है|:|-|=)?\s*)?(?<![\dA-Za-z-])(\d{4,8})(?![\d-])"
    r"(?:\s*(?:hai|है|ஆகும்))?",
    re.IGNORECASE,
)
_PIN_MARKED = re.compile(r"(?<![a-z])" + _PIN_MARK + r"\s*(?:no\.?|number|is|hai|है|:|-|=)?\s*$", re.IGNORECASE)

_LM_PREFIX = re.compile(
    r"(?<![a-z])(?:landmark\s*(?:is|hai|:|-)?|near\s+to|near\s+by|nearby|near|nr\.?|opp\.?(?:osite)?(?:\s+to)?|opposite(?:\s+to)?|"
    r"behind|beside|besides|next\s+to|close\s+to|in\s+front\s+of|adjacent\s+to|लैंडमार्क|அடையாளம்)\s*[:\-]?\s+([^,;\n]+)",
    re.IGNORECASE,
)
_LM_SUFFIX = re.compile(
    r"(?:^|[,;\n])\s*([^,;\n]+?)\s+(?:ke\s+paas|ke\s+pass|k\s+paas|ke\s+pas|ke\s+saamne|ke\s+samne|ke\s+peeche|ke\s+piche|"
    r"ke\s+bagal\s+mein|ke\s+bagal|ke\s+nazdeek|ke\s+najdik|ke\s+nazdik|ke\s+kareeb|के\s+पास|के\s+सामने|के\s+पीछे|"
    r"के\s+बगल\s+में|के\s+बगल|के\s+नज़दीक|के\s+नजदीक|के\s+करीब|அருகில்|அருகே|பக்கத்தில்|எதிரில்|எதிரே|பின்னால்|"
    r"kitta|pakkathula|pakkathil|arugil|ethirla)(?=\s*(?:[,;.\n]|$|hai|है))",
    re.IGNORECASE,
)
_ADDR_KW = re.compile(
    r"(?<![a-z])(?:flat|house|h\.?\s?no\.?|hno|door\s*no\.?|d\.?\s?no\.?|plot|block|blk|floor|apartments?|apts?|tower|"
    r"society|colony|nagar|sector|street|road|rd|lane|gali|galli|cross|main\s+road|phase|layout|extension|extn|"
    r"enclave|vihar|puram|marg|chowk|bazaar|bazar|market|villa|building|bldg|wing|village|mohalla|ward|"
    r"makaan|makan|room|quarter|qtr|residency|heights|complex|compound|chawl|peth|pet|salai|theru|veedhi)(?![a-z])"
    r"|मकान|फ्लैट|गली|नगर|कॉलोनी|सेक्टर|रोड|வீடு|தெரு|நகர்|சாலை|ஃபிளாட்",
    re.IGNORECASE,
)
_SENT_SPLIT = re.compile(r"(?<=[.!?।])\s+(?=\S)|:\s+|\n+")
_ABBREV_END = re.compile(r"(?<![a-z])(?:no|h|rd|st|opp|nr|dr|flat|d|apt|blk|bldg)\.$", re.IGNORECASE)
_LEAD_FILLER = re.compile(
    r"^\s*(?:(?:it\s+is|it's|its|this\s+is|that\s+is|here\s+is|here\s+it\s+is|my|the|new|correct|full|complete|right|"
    r"actual|address|adress|is|hai|mera|meri|sahi|naya|poora|pura|pata|yeh|ye|here|deliver\s+to|send\s+to|send\s+it\s+to|"
    r"deliver\s+it\s+to|deliver\s+at|please|pls|sorry|ok|okay|"
    r"माफ़\s+कीजिए|माफ\s+कीजिए|क्षमा\s+करें|मेरा|सही|नया|पूरा|पता|है|यह|மன்னிக்கவும்|என்|புதிய|சரியான|முழு|முகவரி)\s*[:\-,]?\s*)+",
    re.IGNORECASE,
)
_TRAIL_FILLER = re.compile(r"[\s,;.\-:।]*(?:hai|है|please|pls|thanks|thank\s+you|ஆகும்)?[\s,;.\-:।]*$", re.IGNORECASE)


def valid_pincode(pin: str) -> bool:
    return bool(re.fullmatch(r"[1-9]\d{5}", pin or ""))


def _sentences(text: str) -> list[tuple[int, int]]:
    """Sentence spans, without splitting on abbreviations like 'H.No. 5' or 'Opp. temple'."""
    spans, start = [], 0
    for m in _SENT_SPLIT.finditer(text):
        if _ABBREV_END.search(text[start:m.start()]):
            continue
        spans.append((start, m.start()))
        start = m.end()
    spans.append((start, len(text)))
    return [(a, b) for a, b in spans if text[a:b].strip()]


def _clean_part(value: str) -> str:
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"(?:\s*,\s*){2,}", ", ", value)
    value = _TRAIL_FILLER.sub("", value)
    return value.strip(" ,;:-.।")


def has_address_signal(text: str) -> bool:
    t = normalize_digits(text)
    if _LM_PREFIX.search(t) or _LM_SUFFIX.search(t):
        return True
    has_digit = bool(re.search(r"\d", t))
    if has_digit and (t.count(",") >= 1 and _ADDR_KW.search(t)):
        return True
    if has_digit and _ADDR_KW.search(t):
        return True
    if t.count(",") >= 2 and has_digit:
        return True
    return any(4 <= len(m.group(1)) <= 8 for m in _PIN_EXPR.finditer(t))


def parse_address(text: str) -> dict:
    """Extract line1 / landmark / pincode from free text with plain code.

    Returns {} when the text has no address content. Keys: line1, landmark, pincode, bad_pincodes, span.
    `span` is the (start, end) range of the digit-normalised text that holds address material (for masking).
    """
    t = normalize_digits(text)
    result: dict = {"bad_pincodes": []}

    # 1. pincodes: any 4-8 digit number that is marked as a pin, or is exactly 6 digits, or stands alone.
    pin_spans: list[tuple[int, int]] = []
    for m in _PIN_EXPR.finditer(t):
        number = m.group(1)
        marked = bool(re.match(r"\s*(?:" + _PIN_MARK + ")", m.group(0), re.IGNORECASE))
        before = t[:m.start()].rstrip()
        alone = (not before or before[-1] in ",;.:।\n") or not re.search(r"[A-Za-z\u0900-\u097F\u0B80-\u0BFF]", t)
        if valid_pincode(number):
            result["pincode"] = number
            pin_spans.append((m.start(), m.end()))
        elif marked or alone or len(number) in (5, 7):
            # "House 1402" style numbers are attached to a word and unmarked, so they are not treated as pins
            if marked or alone or not re.search(r"[A-Za-z]\s*$", before[-12:]):
                result["bad_pincodes"].append(number)
                pin_spans.append((m.start(), m.end()))

    # 2. which part of the message is the address? score each sentence.
    best, best_score = None, 0
    spans = _sentences(t)
    blanked = t
    for a, b in pin_spans:                      # a pincode alone ("Sorry, 411021") is not an address line
        blanked = blanked[:a] + " " * (b - a) + blanked[b:]
    for a, b in spans:
        s = blanked[a:b]
        score = 0
        if re.search(r"\d", s):
            score += 1
        score += min(max(len([seg for seg in s.split(",") if seg.strip(" .;:-।")]) - 1, 0), 3)
        if _ADDR_KW.search(_LEAD_FILLER.sub("", s)):
            score += 1
        if _LM_PREFIX.search(s) or _LM_SUFFIX.search(s):
            score += 2
        if score > best_score or (score == best_score and score and best is not None and b > best[1]):
            best, best_score = (a, b), score
    body_span = None
    if best is not None and best_score >= 2:
        body_span = best
        body = t[best[0]:best[1]]
        # remove pin expressions from the body
        for a, b in sorted(pin_spans, reverse=True):
            if a >= best[0] and b <= best[1]:
                body = body[:a - best[0]] + " " + body[b - best[0]:]
        body = _LEAD_FILLER.sub("", body)
        landmark = None
        m = _LM_PREFIX.search(body)
        if m:
            landmark = m.group(1)
            body = body[:m.start()] + body[m.end():]
        else:
            m = _LM_SUFFIX.search(body)
            if m:
                landmark = m.group(1)
                body = body[:m.start()] + body[m.end():]
        kept, leftover = [], []
        for seg in body.split(","):
            words_only = not re.search(r"\d", seg) and not _ADDR_KW.search(seg)
            if words_only and (find_days(seg.lower()) or find_slots(seg.lower())):
                leftover.append(seg)
            else:
                kept.append(seg)
        tail = re.search(r"\s+((?:(?:on|at|in|the|ko|mein|me)\s+)?(?:today|tomorrow|day after tomorrow|aaj|kal|parso)"
                         r"(?:\s+(?:in\s+the\s+|ko\s+)?(?:morning|afternoon|evening|subah|dopahar|shaam))?)\s*$",
                         kept[-1] if kept else "", re.IGNORECASE)
        if tail:
            leftover.append(tail.group(1))
            kept[-1] = kept[-1][:tail.start()]
        if leftover:
            result["leftover"] = " , ".join(leftover).lower()
        line1 = _clean_part(_LEAD_FILLER.sub("", ",".join(kept)))
        if landmark:
            landmark = _clean_part(_LEAD_FILLER.sub("", landmark))
            if landmark:
                result["landmark"] = landmark
        if line1 and re.search(r"[A-Za-z0-9\u0900-\u097F\u0B80-\u0BFF]", line1):
            result["line1"] = line1

    all_spans = ([body_span] if body_span else []) + pin_spans
    if all_spans:
        result["span"] = (min(a for a, _ in all_spans), max(b for _, b in all_spans))
    if not (result.get("line1") or result.get("landmark") or result.get("pincode") or result["bad_pincodes"]):
        return {}
    return result


# ----------------------------------------------------------------------------- main entry

def is_stop(raw: str) -> bool:
    low = normalize_digits(raw).lower().strip()
    if _STOP_BARE.match(low) or _STOP_UPPER.search(raw) or _STOP_PHRASE.search(low):
        return True
    # A message that *starts* with "stop" is read as an opt-out (legal: when in doubt, stop messaging).
    return bool(re.match(r"\W*stop(?![a-z])", low))


def parse(text: str, ctx: Optional[dict] = None) -> Understanding:
    """ctx keys (all optional): state, reason_code, brand, language."""
    ctx = ctx or {}
    raw = (text or "").strip()
    low = normalize_digits(raw).lower()
    und = Understanding(language=detect_language(raw, ctx.get("language")))
    if not raw:
        return und

    if is_stop(raw):
        und.intent, und.confidence, und.hard = "opt_out", 1.0, True
        return und

    state = ctx.get("state") or ""
    in_address_flow = state == "await_address" or ctx.get("reason_code") == "ADDRESS_ISSUE" or ctx.get("proposal_kind") == "address"

    address = parse_address(raw) if has_address_signal(raw) else {}
    if address and not in_address_flow and not _any(low, *_ADDRESS_WORD):
        # outside an address flow, only accept a clearly structured address (not "20% discount", "come at 1700")
        if not (address.get("line1") and (address.get("pincode") or address.get("landmark"))):
            address = {}
    # day/slot words are searched outside the address text ("2nd Cross" is not the 2nd of the month)
    scan = low
    if address.get("span"):
        a, b = address["span"]
        scan = low[:a] + " " * (b - a) + low[b:] + " . " + address.get("leftover", "")
    days, slots = find_days(scan), find_slots(_NOT_SLOT.sub(" ", scan))
    if days:
        _, kind, value = days[-1]
        if kind == "offset":
            und.day_offset = int(value)            # type: ignore[arg-type]
        elif kind == "weekday":
            und.weekday = int(value)               # type: ignore[arg-type]
        else:
            und.day_of_month, und.month = value    # type: ignore[misc]
    if slots:
        und.slot = slots[-1][1]
    distinct_days = {(k, str(v)) for _, k, v in days}
    distinct_slots = {s for _, s in slots}
    clean_schedule = len(distinct_days) <= 1 and len(distinct_slots) <= 1

    brand_is_bewakoof = "bewakoof" in (ctx.get("brand") or "").lower()
    abuse_strong = _any(low, *_ABUSE_STRONG) or (not brand_is_bewakoof and bool(_BEWAKOOF.search(low)))
    abuse_mild = _any(low, *_ABUSE_MILD)
    incentive = _any(low, *_INCENTIVE) or bool(_OFF_PERCENT.search(low))
    kept_order = bool(_NOT_REFUSING.search(low))
    refuse = _any(_NOT_REFUSING.sub(" ", low), *_REFUSE)
    pay = _any(low, *_PAY) and not _ALREADY_PAID.search(low)
    want = _any(low, *_WANT)
    yes, no = _any(low, *_YES), _any(low, *_NO)
    actionable = bool(days or slots or address or pay)
    n_words = len(re.findall(r"\S+", low))

    def done(intent: str, conf: float) -> Understanding:
        und.intent, und.confidence = intent, conf
        return und

    if abuse_strong:
        return done("abuse", 0.6 if actionable else 0.95)
    if abuse_mild and not actionable and not incentive:
        return done("abuse", 0.85)
    if incentive:
        return done("ask_incentive", 0.9)
    if address:
        und.address = address
        return done("address_update", 0.9)
    if _any(low, *_ADDRESS_WORD) and not (days or slots) and not refuse:
        return done("address_update", 0.8)          # "address is wrong" with no details yet
    if refuse and not (days or slots):
        return done("refuse_order", 0.9)
    if pay and not refuse:
        return done("pay_online", 0.9 if not (days or slots) else 0.6)
    if days and not slots and not want and state != "await_slot" and n_words > 3 \
            and not re.search(r"(?<![a-z])(?:take|receive|accept)\s+(?:it|this)(?![a-z])", low) and not _any(low, *_DELIVERY_WORD):
        # "who won the match today?" mentions a day but is not about the delivery
        return done("off_topic", 0.5)
    if days or slots:
        conf = 0.9 if clean_schedule else 0.5
        for a, b in _sentences(scan):
            sentence = scan[a:b]
            if (find_days(sentence) or find_slots(sentence)) and (_any(sentence, *_NEGATION) or _any(sentence, *_PAST)):
                conf = min(conf, 0.5)
        if refuse:
            conf = 0.4
        return done("reschedule", conf)
    if refuse:
        return done("refuse_order", 0.6)
    if kept_order and not refuse:
        return done("wants_delivery", 0.6)            # low on purpose: let the LLM check it
    if _NOT_SLOT.search(low):
        return done("confirm_no", 0.6)                # "ok but not morning" must never book
    if _ALREADY_PAID.search(low):
        return done("unclear", 0.3)
    if _any(low, *_HUMAN):
        return done("ask_human", 0.85)
    if yes and no:
        return done("confirm_no", 0.5)
    if yes and n_words <= 6:
        if want and n_words > 2:
            return done("wants_delivery", 0.85)
        return done("confirm_yes", 0.92)
    if no and n_words <= 6:
        return done("confirm_no", 0.85)
    if want:
        return done("wants_delivery", 0.85)
    if yes:
        return done("confirm_yes", 0.6)
    if no:
        return done("confirm_no", 0.55)
    if n_words <= 4 and (_SMALLTALK.search(low) or _SMALLTALK_INDIC.search(low)):
        return done("smalltalk", 0.8)
    if abuse_mild:
        return done("abuse", 0.5)
    if not _any(low, *_DELIVERY_WORD):
        return done("off_topic", 0.5)
    return done("unclear", 0.3)
