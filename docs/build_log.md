# Build log

An honest record of how this was built: what broke, how it was fixed, and where AI was used.
Rule I am holding myself to: nothing is written here as "works" unless it was run, and I say who ran it.

## Where AI was used

- **Almost all of the code was written by AI.** The first complete version was produced on 24 Dec 2026 (IST) in one
  long session with Claude (Anthropic) acting as a senior engineer. I supplied the pilot pack, the problem
  statement, the sandbox docs and a list of engineering rules (shared rate limiter, deterministic idempotency keys,
  LLM only for understanding, masking before the LLM, STOP / abuse / no-promise rules). Claude wrote the code,
  tests and docs and ran them in its own sandbox.
- **Two later Claude sessions** reviewed and fixed that code (sections 2 and 4 below).
- **What I did myself:** created the TMS sandbox key and probed the real TMS, set up the GitHub repo and the
  Render deployment, configured Gemini, ran the smoke scenarios against the live link, found the hand-off problem
  on the live app, decided which fixes to accept, and ran the tests on my machine before each push.
- **One AI change I rejected.** Another assistant edited `app/agent.py` and `tests/test_agent.py` on my machine
  without my approval. I did not push it. It was reviewed, replaced with a narrower fix, and its test was kept
  (section 4).
- **Runtime AI.** In the product, an LLM does one thing: it classifies a masked customer message into JSON. It
  never writes customer text and never decides a date, an address or a write.
- **Where AI is deliberately not used.** STOP detection, pincode and address extraction, date rules, confirmation,
  write-back and reply wording. These are the places where a wrong answer costs a courier trip, a legal complaint
  or a brand invoice.

## 1. Build session, 24 Dec 2026 (Claude)

Claude's sandbox could not reach the real TMS (network allowlist) and had no LLM key. Everything in this section
was verified only against `scripts/mock_tms.py`, whose response shapes are guesses, and the LLM path only with a
fake model.

### What broke, and the fix

| # | What broke | How it was found | Fix |
|---|---|---|---|
| 1 | "Aaj match kaun jeeta?" was read as "deliver today" because it contains a day word. | Replaying the 300 samples through the rule parser. | A day word alone is not a reschedule unless there is a slot, a delivery word, or we had just asked for a day. |
| 2 | "stop bhejna band karo" was not treated as an opt-out, while "stop wasting my time" must not be. | Same replay. | Opt-out = bare STOP, upper-case STOP, a message that starts with "stop", or stop/don't + a messaging word. Abuse containing "stop" mid-sentence stays abuse. |
| 3 | "माफ़ कीजिए, 800012 है" was parsed as address line "माफ़ कीजिए" + pincode, so the agent asked for a landmark again and never wrote the address (3 of 300 samples failed). | Eval harness: Hindi and Tamil pincode corrections failed, English passed. | Pincodes are blanked before scoring which sentence is the address, so a pincode on its own is not an address line. |
| 4 | `extract_list()` returned the order's `items` array instead of the NDR when the TMS answered with a single object. An AWB lookup would have found "no NDR". | A unit test on response-shape tolerance. | A dict with an `awb` is treated as one NDR before looking for list keys. |
| 5 | Log redaction turned AWB `DLV9CBB100000` into `DLV9CBB[PIN]`. | Reading the test log output. | Digits glued to letters are identifiers; only stand-alone 6-digit and 10-digit numbers are scrubbed. |
| 6 | The test suite took 60 seconds and two eval-hook tests failed with 503. | Timing of the first full run. | The real 27/min limiter was active in tests and the 5-second write budget expired while waiting. Tests now use a high limit; the limiter has its own tests with a fake clock. |
| 7 | "next Monday" said on a Monday resolved to today. | A flow test. | Naming today's own weekday means next week. |
| 8 | One STOP silenced every later conversation, in every TMS account, that had the same phone number. The mock gives all sandbox-created NDRs one phone number, so a single STOP test blocked unrelated test chats. | Browser test of the console: the reply box was disabled on a chat that had never said STOP. | The do-not-contact list is scoped to one TMS key (every key holds a copy of the same 2,000 customers). `OPT_OUT_SCOPE=shipment` exists in case the real sandbox also reuses one phone number. |
| 9 | The console side panel showed the word "null". | Screenshot of the console. | Empty children are filtered before rendering. |
| 10 | A manual check used an AWB taken from a TMS response that was actually a random 500, so the eval hook correctly said "no NDR found" and the check looked like a failure. | Running curl by hand against the mock with failures on. | Added `scripts/smoke_test.py`, which retries TMS calls the way the app does and creates a fresh sandbox NDR for each scenario. |

### What was run in that session (mock only)

- `pytest`: 121 tests passed.
- `python -m scripts.run_eval --mode rules`: 300 of 300 sample conversations reached the gold outcome with the LLM
  off. The rules were tuned on these samples, so this is a regression check, not a forecast for hidden tests.
- Local server + mock TMS (30 requests/min, random 500s): the poller imported 120 NDRs over 3 pages, the eval
  hooks answered while it ran, eight smoke scenarios produced the expected TMS state, and the console and chat
  pages were driven in headless Chrome.

## 2. Review pass, 24-25 Dec 2026 (second Claude session)

Found by trying messages outside the 300 samples. Fixed in `app/nlu_rules.py`, with tests added (127 passing):

- "no no dont return it" and "I never said cancel" were read as a refusal, confidently enough to skip the LLM.
- "ok but not morning" was taken as choosing morning.
- "I already paid online" offered a switch to prepaid.
- "my brother ordered it, I will take it tomorrow" was treated as off-topic.

## 3. My own entries

| Date (IST) | What I did | What broke / what I learned | Where AI helped, and what I checked myself |
|---|---|---|---|
| 25 Dec | Created my TMS sandbox key, ran `scripts/probe_tms.py` against the real sandbox, created the public GitHub repo and pushed the first commit (`dd54b14`). | The first version reached GitHub as one large commit, because it was built in one AI session. The history is honest about that; this log is where the detail is. | Claude wrote the probe script. I ran it and kept the key in `.env`, which is not committed. |
| 25-26 Dec | Deployed on Render from the Dockerfile and blueprint. Configured Gemini: `LLM_BASE_URL` set to Google's OpenAI-compatible endpoint, `LLM_MODEL=gemini-3.1-flash-lite`, `NLU_MODE=hybrid`, both price fields `0` (free tier). | The Render log showed `llm=True` and `nlu_mode=hybrid`. Because the price fields are 0, the console shows INR 0 per rescue. That is my free-tier cost, not what a paid rollout would cost. | The LLM client was written by Claude and had only ever run against a fake model. This was its first run against a real one. |
| 26 Dec | End-to-end check on the live link with a fresh sandbox NDR. I sent "My availability changes a lot. What can we do about getting this parcel to me?", then "Monday evening", then "YES". | The LLM audit showed `gemini-3.1-flash-lite` returning valid JSON. It classified the first message as `unclear`, so the agent asked again for a day and time instead of guessing. After "YES" the console showed `reattempt -> succeeded (attempts 1, http 200)`, so the real TMS accepted the write-back. Lesson: a vague message costs one extra turn, which I prefer to a guessed booking. | I ran this by hand and read the LLM audit and the TMS write status in the console myself. |
| 26 Dec | Ran the smoke scenarios against the live link: re-attempt, address correction, prepaid switch, discount refusal, abuse closure, off-topic steering, STOP opt-out, RTO. | All passed except RTO. For a Wakefit `CUSTOMER_REFUSED` NDR, "I didn't order this. Cancel it." was handed to ops because the brand config disallowed RTO. A later "yes" then restarted the agent, which asked for a re-attempt day and time. Nothing was written in my run, but the agent was one step from booking a delivery for someone who asked to cancel. | Found by me on the live app. I first decided to postpone the fix, then changed my mind after the review in section 4 showed the same path does write a re-attempt when replayed. |
| 26 Dec | Found that another assistant had edited `app/agent.py` and `tests/test_agent.py` on my machine without my approval. I did not push it and asked for a review of the diff first. | It silenced the agent after every hand-off, including the "no reply" one, so a customer who answers late would never be picked up. Lesson: read the diff before accepting a fix, even one that makes the failing test pass. | Claude compared my local folder with GitHub and explained the diff. I chose the narrower fix. |
| 26 Dec | Accepted the fixes in section 4, ran `pytest` on my machine, committed and pushed (`e92a5f3`, 18:23), and Render redeployed. | 132 tests pass on the pushed code. | Claude wrote the fix and tests. I ran the tests and pushed. |
| 26 Dec, 18:34 | Reran `python -m scripts.smoke_test` against the live link after the redeploy. Each of the 8 scenarios creates a fresh NDR in the real TMS sandbox, talks through the eval hooks, then reads the shipment back from the TMS. | All 8 gave the expected TMS state. Re-attempt: `REATTEMPT_SCHEDULED`, next attempt 2026-12-28 evening. Address: `ADDRESS_UPDATED` with pincode 411021, after the agent rejected the 5-digit 41102. Prepaid: `PREPAID_PENDING` and `PAYMENT_LINK_SENT`. RTO: `RTO_CONFIRMED`. Discount, abuse and off-topic: no TMS event after the failed delivery. STOP: `CUSTOMER_OPTED_OUT`, and the next message got no reply. Hook responses took 0.3 to 2.5 seconds. Three things I learned: (1) "kal" fell on Sunday 27 Dec, and the agent refused it and offered Monday 28 Dec, so the Sunday rule works against the real TMS. (2) Every sandbox-created NDR came back as brand Wakefit, so the brand restriction removed in section 4 would have blocked every RTO test on a fresh sandbox NDR. (3) The address update kept city Mumbai with a Pune pincode, because the agent keeps the shipment's existing city. The TMS accepted it, but a real rollout should take the city from the pincode. | Claude wrote the smoke script. I ran it and read each "TMS now says" line myself. Replies came back in Hindi script, Hinglish, Tamil script and English depending on what the customer wrote. |

## 4. Live review and fixes, 26 Dec 2026 (third Claude session)

Found on the deployed app and by reading the pushed code. Fixed by Claude with my approval, tests added (132 pass).

- **Agent woke up after a hand-off.** Any customer message after any hand-off re-activated the agent. Replayed
  locally, the Wakefit case above went on to book a re-attempt for a customer who had asked to cancel. The same
  happened after "I want a human". Fix: after a hand-off the agent is silent until ops return the chat, and STOP is
  still honoured. The one exception is a "no reply" hand-off, where the customer was never promised a person, so
  the agent picks them up when they finally write.
- **Brand rules nobody asked for.** `config/brands.json` blocked RTO for Wakefit and prepaid for Sugar Cosmetics.
  Those were illustrative values written by the AI in the first session, not from the brief. 54 of the 2,000 seeded
  NDRs (27 + 27) would have been handed to ops for no reason. The restrictions are removed. The per-brand
  mechanism stays and is tested with a test-only config.
- **Tests added:** silence after a brand hand-off and after "I want a human", STOP still working there, ops
  returning a chat to the agent, pick-up after a no-reply hand-off, and the shipped config restricting no action.

## 5. Still not verified

- **Hidden-test accuracy.** 300/300 on the samples says little about unseen conversations.
- **Gemini failures on the live app.** Malformed output and outages are tested only with a fake model. The code
  falls back to the rule parser in both cases.
- **Hindi and Tamil wording.** No native review, Tamil especially.
- **Real cost per rescue.** Shown as INR 0 because of the free tier.
- **City on an address update.** The agent sends the shipment's old city with the new pincode (seen in the smoke
  test). Not fixed.
- **Reminder and no-reply hand-off on the live app.** Covered by tests with a fake clock; I did not wait for the
  real timers.
- **Load.** One process and SQLite; nothing was load tested.
- **Render free plan.** The disk is wiped on restart, so console history and old conversation ids are lost.
  Idempotency keys are derived, not stored, so a wipe cannot cause a double booking.