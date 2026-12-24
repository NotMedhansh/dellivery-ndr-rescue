"""PII handling.

Rule from Dellivery legal: no customer phone numbers or addresses in third-party AI logs.
- mask_for_llm(): everything sent to the LLM goes through this first.
- RedactFilter: attached to the root logger, so a phone/pincode/email cannot reach our logs even by accident.
- Addresses are extracted by plain code (app/nlu_rules.parse_address), never by the LLM.
"""
from __future__ import annotations

import hashlib
import logging
import re
from typing import Iterable, Optional

_DEVANAGARI_DIGITS = "०१२३४५६७८९"
_TAMIL_DIGITS = "௦௧௨௩௪௫௬௭௮௯"
_DIGIT_MAP = {ord(c): str(i) for i, c in enumerate(_DEVANAGARI_DIGITS)}
_DIGIT_MAP.update({ord(c): str(i) for i, c in enumerate(_TAMIL_DIGITS)})

PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
LONG_NUM_RE = re.compile(r"(?<!\d)\d{4,}(?!\d)")
PIN6_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")


def normalize_digits(text: str) -> str:
    """Hindi/Tamil numerals -> ASCII so one set of regexes works for every script."""
    return text.translate(_DIGIT_MAP)


def phone_hash(phone: Optional[str], scope: str = "") -> str:
    """One-way key for the do-not-contact list, so the list itself holds no phone numbers.
    `scope` is the tenant id: an opt-out in one TMS account never leaks into another."""
    digits = re.sub(r"\D", "", phone or "")[-10:]
    return hashlib.sha256(f"dnc|{scope}|{digits}".encode()).hexdigest()[:32] if digits else ""


def mask_phone(phone: Optional[str]) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return ("XXXXXX" + digits[-4:]) if len(digits) >= 4 else "XXXX"


def mask_name(name: Optional[str]) -> str:
    parts = (name or "").split()
    return " ".join(p[0] + "***" for p in parts) if parts else ""


def mask_address(line: Optional[str]) -> str:
    return "[hidden]" if line else ""


def mask_for_llm(
    text: str,
    address_spans: Iterable[tuple[int, int]] = (),
    known_values: Iterable[str] = (),
) -> str:
    """Return a copy of `text` that is safe to send to a third-party model.

    address_spans: character ranges (in the digit-normalised text) that plain code identified as address text.
    known_values: values from the shipment record (name, phone, address line) to blank if the customer repeats them.
    """
    out = normalize_digits(text)
    for start, end in sorted(address_spans, reverse=True):
        if 0 <= start < end <= len(out):
            out = out[:start] + "[ADDRESS]" + out[end:]
    for value in known_values:
        value = (value or "").strip()
        if len(value) >= 3:
            out = re.sub(re.escape(value), "[REDACTED]", out, flags=re.IGNORECASE)
    out = EMAIL_RE.sub("[EMAIL]", out)
    out = PHONE_RE.sub("[PHONE]", out)
    out = PIN6_RE.sub("[PINCODE]", out)
    out = LONG_NUM_RE.sub("[NUMBER]", out)
    return out


_LOG_PHONE_RE = re.compile(r"(?<![A-Za-z\d])(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?![A-Za-z\d])")
_LOG_PIN_RE = re.compile(r"(?<![A-Za-z\d])\d{6}(?![A-Za-z\d])")


def redact_log(text: str) -> str:
    """Scrub logs. Digits glued to letters (AWB / NDR ids like DLV9CBB100000) are identifiers, not PII, and are kept."""
    out = normalize_digits(str(text))
    out = EMAIL_RE.sub("[EMAIL]", out)
    out = _LOG_PHONE_RE.sub("[PHONE]", out)
    out = _LOG_PIN_RE.sub("[PIN]", out)
    return out


class RedactFilter(logging.Filter):
    """Last line of defence: scrub phone numbers, pincodes and emails from every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - never break logging
            return True
        record.msg = redact_log(message)
        record.args = ()
        return True


def install_log_redaction() -> None:
    root = logging.getLogger()
    flt = RedactFilter()
    for handler in root.handlers:
        handler.addFilter(flt)
    root.addFilter(flt)
