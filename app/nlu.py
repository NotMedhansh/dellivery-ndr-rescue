"""Understanding = hard rules + lexicon parser + (optionally) the LLM on masked text.

NLU_MODE
  rules      never call the LLM
  hybrid     call the LLM only when the rule parser is not confident (default: cheaper, works if the LLM is down)
  llm_first  always ask the LLM; rules are the fallback and the guard

Whatever the mode:
  - STOP and address/pincode extraction are decided by code (und.hard / und.address), never by the model.
  - The model only ever sees text that went through pii.mask_for_llm.
"""
from __future__ import annotations

from typing import Optional

from . import llm, nlu_rules, pii
from .config import settings
from .nlu_rules import Understanding

RULE_CONFIDENCE_THRESHOLD = 0.8

STATE_HINTS = {
    "await_intent": "opening question about the failed delivery",
    "await_slot": "which day and time slot the customer wants for re-delivery",
    "await_address": "the customer's full address, landmark and pincode",
    "await_confirm": "a YES/NO confirmation of the summary the agent just sent",
    "done": "nothing; the request was already completed",
}


async def understand(text: str, ctx: dict, conversation_id: Optional[str] = None) -> Understanding:
    rules = nlu_rules.parse(text, ctx)
    if rules.hard or not settings.llm_enabled:
        return rules
    if ctx.get("no_llm"):
        return rules
    if settings.nlu_mode == "hybrid" and rules.confidence >= RULE_CONFIDENCE_THRESHOLD:
        return rules

    spans = [rules.address["span"]] if rules.address.get("span") else []
    if not spans and nlu_rules.has_address_signal(text):
        # looks like address material that the parser could not structure: hide the whole message
        spans = [(0, len(pii.normalize_digits(text)))]
    masked = pii.mask_for_llm(text, spans, ctx.get("known_values") or ())
    result = await llm.classify(masked, {**ctx, "state_hint": STATE_HINTS.get(ctx.get("state") or "")}, conversation_id)
    if result is None:
        return rules

    merged = Understanding(
        intent=result.intent,
        confidence=0.9,
        slot=None if result.slot == "none" else result.slot,
        address=rules.address,                       # code-extracted only
        language=rules.language or result.language,  # script detection wins; model only fills gaps
        source="llm",
    )
    for key, value in result.day_fields().items():
        setattr(merged, key, value)
    # Fill gaps from the rule parser (e.g. the model said reschedule but left the slot out).
    if not merged.has_day and rules.has_day and result.intent in ("reschedule", "wants_delivery", "address_update"):
        merged.day_offset, merged.weekday = rules.day_offset, rules.weekday
        merged.day_of_month, merged.month = rules.day_of_month, rules.month
    if merged.slot is None and rules.slot and result.intent in ("reschedule", "wants_delivery", "address_update"):
        merged.slot = rules.slot
    # The model cannot see address text, so trust code when it found a structured address.
    if rules.intent == "address_update" and rules.address and result.intent in ("unclear", "off_topic", "smalltalk", "confirm_no"):
        merged.intent = "address_update"
    return merged
