"""LLM client: one job only - classify a MASKED customer message into validated JSON.

- Works with any OpenAI-compatible /chat/completions endpoint (Groq, OpenAI, Gemini's compat endpoint, OpenRouter...).
- The model never writes customer-facing text and never decides dates, addresses or writes.
- Output is validated with pydantic; anything invalid is discarded and the rule parser's answer is used.
- Every call is stored (masked prompt, tokens, cost) in llm_calls for audit and for the Rs/rescue metric.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Literal, Optional

import httpx
from pydantic import BaseModel, ValidationError, field_validator

from . import db
from .config import settings

log = logging.getLogger("llm")

SYSTEM_PROMPT = """You classify ONE customer chat message for a courier company in India (Dellivery).
The customer is replying about a parcel whose delivery attempt failed. Messages may be in English, Hindi
(Devanagari), Hinglish (Hindi in Roman letters) or Tamil. Personal data has been replaced by tags like
[ADDRESS], [PINCODE], [PHONE], [NUMBER]; treat a tag as if the real value were there.

Return ONLY a JSON object with these keys:
- "intent": one of
  "reschedule"      customer gives or asks for a delivery day and/or time
  "wants_delivery"  customer wants the parcel but gives no day or time
  "address_update"  customer gives, corrects or wants to change the address/landmark/pincode
  "pay_online"      customer wants to pay online / UPI / prepaid / asks for a payment link
  "refuse_order"    customer does not want the parcel, says they never ordered, asks to cancel or return
  "confirm_yes"     customer agrees / confirms what the agent just asked
  "confirm_no"      customer disagrees / says the agent's summary is wrong
  "opt_out"         customer asks to stop receiving messages
  "abuse"           insults, threats or abusive language with no usable request
  "ask_incentive"   customer asks for a discount, refund, cashback, free delivery or any compensation
  "ask_human"       customer asks for a person or a phone call
  "off_topic"       not about this delivery at all
  "smalltalk"       greeting or thanks only
  "unclear"         about the delivery but you cannot tell what they want
- "day": one of "none","today","tomorrow","day_after_tomorrow","in_n_days","weekday","date"
  (the day the customer WANTS delivery; ignore days mentioned only as past events or rejected days)
- "n_days": integer, only when day is "in_n_days", else null
- "weekday": one of "mon","tue","wed","thu","fri","sat","sun", only when day is "weekday", else null
- "day_of_month": integer 1-31, only when day is "date", else null
- "month": integer 1-12 if the customer named a month, else null
- "slot": one of "none","morning","afternoon","evening" (map clock times: before 12 morning, 12-16 afternoon, later evening)
- "language": one of "en","hi","hinglish","ta"

Do not compute calendar dates. Do not add other keys. Do not explain."""

_WEEKDAY_INDEX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


class LLMResult(BaseModel):
    intent: Literal[
        "reschedule", "wants_delivery", "address_update", "pay_online", "refuse_order", "confirm_yes",
        "confirm_no", "opt_out", "abuse", "ask_incentive", "ask_human", "off_topic", "smalltalk", "unclear",
    ]
    day: Literal["none", "today", "tomorrow", "day_after_tomorrow", "in_n_days", "weekday", "date"] = "none"
    n_days: Optional[int] = None
    weekday: Optional[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = None
    day_of_month: Optional[int] = None
    month: Optional[int] = None
    slot: Literal["none", "morning", "afternoon", "evening"] = "none"
    language: Optional[Literal["en", "hi", "hinglish", "ta"]] = None

    @field_validator("day", "slot", mode="before")
    @classmethod
    def _none_to_str(cls, value):
        return "none" if value is None else value

    def day_fields(self) -> dict:
        """Translate the model's symbolic day into the fields app/timeutil.resolve_day understands."""
        if self.day == "today":
            return {"day_offset": 0}
        if self.day == "tomorrow":
            return {"day_offset": 1}
        if self.day == "day_after_tomorrow":
            return {"day_offset": 2}
        if self.day == "in_n_days" and self.n_days is not None and 0 <= self.n_days <= 30:
            return {"day_offset": self.n_days}
        if self.day == "weekday" and self.weekday:
            return {"weekday": _WEEKDAY_INDEX[self.weekday]}
        if self.day == "date" and self.day_of_month and 1 <= self.day_of_month <= 31:
            month = self.month if self.month and 1 <= self.month <= 12 else None
            return {"day_of_month": self.day_of_month, "month": month}
        return {}


def parse_llm_json(content: str) -> Optional[LLMResult]:
    """Validate the model's reply. Returns None for anything that is not exactly what we asked for."""
    if not content:
        return None
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[4:] if text.lower().startswith("json") else text
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return LLMResult.model_validate(json.loads(text[start:end + 1]))
    except (ValueError, ValidationError):
        return None


def cost_inr(prompt_tokens: int, completion_tokens: int) -> float:
    usd = (prompt_tokens * settings.llm_price_in + completion_tokens * settings.llm_price_out) / 1_000_000
    return round(usd * settings.usd_inr, 6)


# Tests replace this to avoid real network calls.
transport: Optional[httpx.AsyncBaseTransport] = None


async def classify(masked_text: str, ctx: dict, conversation_id: Optional[str] = None) -> Optional[LLMResult]:
    """Ask the model. `masked_text` MUST already have gone through pii.mask_for_llm."""
    if not settings.llm_enabled:
        return None
    user = (
        f"Delivery failure reason: {ctx.get('reason_code') or 'UNKNOWN'}\n"
        f"What the agent last asked: {ctx.get('state_hint') or 'opening question about the failed delivery'}\n"
        f"Customer message: {masked_text}"
    )
    body: dict = {
        "model": settings.llm_model,
        "temperature": 0,
        "max_tokens": 200,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}],
    }
    if settings.llm_json_mode:
        body["response_format"] = {"type": "json_object"}
    started = time.monotonic()
    content, usage, ok, error = "", {}, False, ""
    try:
        async with httpx.AsyncClient(timeout=settings.llm_timeout_sec, transport=transport) as client:
            resp = await client.post(
                settings.llm_base_url + "/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=body,
            )
        if resp.status_code == 200:
            data = resp.json()
            content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
            usage = data.get("usage") or {}
        else:
            error = f"http_{resp.status_code}"
    except (httpx.HTTPError, ValueError) as exc:
        error = type(exc).__name__
    result = parse_llm_json(content) if content else None
    ok = result is not None
    if not ok and not error:
        error = "invalid_json"
    p_tok, c_tok = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
    db.execute(
        "INSERT INTO llm_calls(conversation_id, model, prompt_masked, response, prompt_tokens, completion_tokens,"
        " cost_inr, latency_ms, ok, error, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (conversation_id, settings.llm_model, user, content[:1000], p_tok, c_tok, cost_inr(p_tok, c_tok),
         int((time.monotonic() - started) * 1000), int(ok), error, db.now()),
    )
    if not ok:
        log.warning("llm classify failed (%s); falling back to rules", error)
    return result
