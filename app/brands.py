"""Per-brand configuration (G2): tone, allowed actions, languages. Edit config/brands.json, no code change."""
from __future__ import annotations

import json
import logging
import os
from typing import Optional

from .config import settings

log = logging.getLogger("brands")

_FALLBACK = {
    "tone": "friendly",
    "languages": ["en", "hinglish", "hi", "ta"],
    "allowed_actions": ["reattempt", "address", "prepaid", "rto"],
    "agent_name": "Dellivery delivery assistant",
}
_cache: Optional[dict] = None


def load(force: bool = False) -> dict:
    global _cache
    if _cache is None or force:
        data = {"default": dict(_FALLBACK), "brands": {}}
        path = settings.brands_path
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    raw = json.load(fh)
                data["default"].update(raw.get("default") or {})
                data["brands"] = raw.get("brands") or {}
            except (OSError, ValueError) as exc:
                log.error("could not read %s (%s); using built-in defaults", path, type(exc).__name__)
        _cache = data
    return _cache


def for_brand(brand: Optional[str]) -> dict:
    data = load()
    cfg = dict(data["default"])
    for name, override in data["brands"].items():
        if name.lower() == (brand or "").lower():
            cfg.update(override)
    if cfg.get("tone") not in ("friendly", "formal"):
        cfg["tone"] = "friendly"
    cfg["languages"] = [l for l in cfg.get("languages", []) if l in ("en", "hinglish", "hi", "ta")] or ["en"]
    return cfg


def pick_language(brand: Optional[str], wanted: Optional[str]) -> str:
    allowed = for_brand(brand)["languages"]
    return wanted if wanted in allowed else allowed[0]


def action_allowed(brand: Optional[str], kind: str) -> bool:
    return kind in for_brand(brand)["allowed_actions"]
