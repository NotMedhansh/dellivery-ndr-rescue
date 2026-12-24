import asyncio
import os
import random
from datetime import datetime

import pytest

os.environ["DISABLE_BACKGROUND"] = "1"

from app import brands, db, llm, timeutil, tms  # noqa: E402
from app.config import settings  # noqa: E402

MONDAY_10AM = datetime(2026, 12, 21, 10, 0, tzinfo=timeutil.IST)


def run(coro):
    return asyncio.run(coro)


async def _no_sleep(_seconds):
    await asyncio.sleep(0)


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def env():
    """Fresh in-memory DB, frozen clock (a Monday, 10:00 IST), rules-only NLU, instant backoff."""
    db.init(":memory:")
    tms.reset_clients()
    tms.default_transport = None
    tms.default_sleep = _no_sleep
    llm.transport = None
    brands.load(force=True)
    clock = Clock(MONDAY_10AM)
    timeutil.set_now(clock)
    saved = dict(settings.__dict__)
    settings.nlu_mode = "rules"
    settings.llm_api_key = ""
    settings.eval_hooks_enabled = True
    settings.ops_password = ""
    settings.tms_api_key = ""
    settings.auto_start = True
    settings.auto_start_limit = 1000
    settings.reminder_after_min = 30
    settings.handoff_after_min = 60
    settings.enforce_slot_cutoff = True
    settings.opt_out_scope = "phone"
    settings.write_budget_sec = 5
    settings.tms_rate_per_min = 100_000        # the limiter has its own tests; do not slow every other test down
    random.seed(7)
    yield clock
    settings.__dict__.update(saved)
    timeutil.set_now(None)
    tms.default_sleep = asyncio.sleep
