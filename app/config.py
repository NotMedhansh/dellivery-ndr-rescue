"""All runtime settings come from environment variables (see .env.example)."""
from __future__ import annotations

import os


def _load_dotenv(path: str = ".env") -> None:
    """Tiny .env loader for local runs (no extra dependency). Real env vars win."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


class Settings:
    def __init__(self) -> None:
        self.reload()

    def reload(self) -> None:
        _load_dotenv()
        env = os.environ.get
        self.tms_base_url = (env("TMS_BASE_URL") or "https://d2fx6o52qv8n2b.cloudfront.net").rstrip("/")
        self.tms_api_key = env("TMS_API_KEY") or ""
        self.tms_rate_per_min = _int("TMS_RATE_PER_MIN", 27)
        self.tms_reserve_interactive = _int("TMS_RESERVE_INTERACTIVE", 12)
        self.tms_timeout_sec = _float("TMS_TIMEOUT_SEC", 10)
        self.write_budget_sec = _float("WRITE_BUDGET_SEC", 25)

        self.db_path = env("DB_PATH") or "data/ndr.db"
        self.ops_password = env("OPS_PASSWORD") or ""
        self.public_base_url = (env("PUBLIC_BASE_URL") or "").rstrip("/")
        self.webhook_secret = env("WEBHOOK_SECRET") or ""
        self.eval_hooks_enabled = _bool("EVAL_HOOKS_ENABLED", False)

        self.poll_enabled = _bool("POLL_ENABLED", True)
        self.poll_interval_sec = _int("POLL_INTERVAL_SEC", 300)
        self.auto_start = _bool("AUTO_START", True)
        self.auto_start_limit = _int("AUTO_START_LIMIT", 40)

        self.reminder_after_min = _float("REMINDER_AFTER_MIN", 30)
        self.handoff_after_min = _float("HANDOFF_AFTER_MIN", 60)
        self.enforce_slot_cutoff = _bool("ENFORCE_SLOT_CUTOFF", True)
        # phone: STOP blocks every shipment of that phone number in the same TMS account (the legal reading).
        # shipment: STOP blocks only that shipment (how the TMS opt-out endpoint itself is scoped).
        self.opt_out_scope = "shipment" if (env("OPT_OUT_SCOPE") or "phone").lower() == "shipment" else "phone"

        self.nlu_mode = (env("NLU_MODE") or "hybrid").lower()
        self.llm_base_url = (env("LLM_BASE_URL") or "").rstrip("/")
        self.llm_api_key = env("LLM_API_KEY") or ""
        self.llm_model = env("LLM_MODEL") or ""
        self.llm_timeout_sec = _float("LLM_TIMEOUT_SEC", 8)
        self.llm_json_mode = _bool("LLM_JSON_MODE", True)
        self.llm_price_in = _float("LLM_PRICE_IN_PER_MTOK_USD", 0.0)
        self.llm_price_out = _float("LLM_PRICE_OUT_PER_MTOK_USD", 0.0)
        self.usd_inr = _float("USD_INR", 90.0)
        self.message_cost_inr = _float("MESSAGE_COST_INR", 0.0)

        self.support_contact = env("SUPPORT_CONTACT") or "Dellivery support desk"
        self.log_level = (env("LOG_LEVEL") or "INFO").upper()
        self.brands_path = env("BRANDS_PATH") or "config/brands.json"

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key and self.llm_base_url and self.llm_model) and self.nlu_mode != "rules"


settings = Settings()
