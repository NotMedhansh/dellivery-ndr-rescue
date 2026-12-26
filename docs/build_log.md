# Build log

An honest record of how this was built: what broke, how it was fixed, and where AI was used.
Rule I am holding myself to: nothing is written here as "works" unless it was run.

## Where AI was used

- **Build session, 24 Dec 2026 (IST).** The first complete version of this repository was produced in one long
  session with Claude (Anthropic) acting as a senior engineer. I supplied the pilot pack, the problem statement,
  the sandbox docs and a list of engineering rules (shared rate limiter, deterministic idempotency keys, LLM only
  for understanding, masking before the LLM, STOP/abuse/no-promise rules). Claude wrote the code, tests and docs
  and ran them in its own sandbox.
- **What Claude could not do.** Its sandbox could not reach the real TMS (network allowlist) and had no LLM key.
  So everything below was verified only against `scripts/mock_tms.py`, whose response shapes are guesses, and
  the LLM path was verified only with a fake model. Real-TMS and real-LLM results are in "My own entries".
- **Runtime AI.** In the product, an LLM is used for one thing: classifying a masked customer message into
  JSON. It never writes customer text and never decides a date, an address or a write.
- **Where AI is deliberately not used.** STOP detection, pincode and address extraction, date rules,
  confirmation, write-back, reply wording. Reason: these are the places where a wrong answer costs a courier
  trip, a legal complaint or a brand invoice.

## What broke during the build session, and the fix

| # | What broke | How it was found | Fix |
|---|---|---|---|
| 1 | "Aaj match kaun jeeta?" was read as "deliver today" because it contains a day word. | Replaying the 300 samples through the rule parser. | A day word alone is not a reschedule unless there is a slot, a delivery word, or we had just asked for a day. |
| 2 | "stop bhejna band karo" was not treated as an opt-out, while "stop wasting my time" must not be. | Same replay. | Opt-out = bare STOP, upper-case STOP, a message that starts with "stop", or stop/don't + a messaging word. Abuse containing "stop" mid-sentence stays abuse. |
| 3 | "माफ़ कीजिए, 800012 है" was parsed as address line "माफ़ कीजिए" + pincode, so the agent asked for a landmark again and never wrote the address (3 of 300 samples failed). | Eval harness: Hindi and Tamil pincode corrections failed, English passed. | Pincodes are blanked before scoring which sentence is the address, so a pincode on its own is not an address line. |
| 4 | `extract_list()` returned the order's `items` array instead of the NDR when the TMS answered with a single object. An AWB lookup would have found "no NDR". | A unit test on response-shape tolerance. | A dict with an `awb` is treated as one NDR before looking for list keys. |
| 5 | Log redaction turned AWB `DLV9CBB100000` into `DLV9CBB[PIN]`. | Reading the test log output. | Digits glued to letters are identifiers; only stand-alone 6-digit and 10-digit numbers are scrubbed. |
| 6 | The test suite took 60 seconds and two eval-hook tests failed with 503. | Timing of the first full run. | The real 27/min limiter was active in tests and the 5-second write budget expired while waiting. Tests now use a high limit; the limiter has its own tests with a fake clock. |
| 7 | "next Monday" said on a Monday resolved to today. | A flow test. | Naming today's own weekday means next week. |
| 8 | One STOP silenced every later conversation, in every TMS account, that had the same phone number. The mock gives all sandbox-created NDRs one phone number, so a single STOP test blocked unrelated test chats. | Browser test of the console: the reply box was disabled on a chat that had never said STOP. | The do-not-contact list is now scoped to one TMS key (every key holds a copy of the same 2,000 customers). `OPT_OUT_SCOPE=shipment` exists for the case where the real sandbox also reuses one phone number. |
| 9 | The console side panel showed the word "null". | Screenshot of the console. | Empty children are filtered before rendering. |
| 10 | A manual check of the running server used an AWB taken from a TMS response that was actually a random 500, so the eval hook correctly said "no NDR found" and the check looked like a failure. | Running curl by hand against the mock with failures on. | Added `scripts/smoke_test.py`, which retries TMS calls the way the app does and creates fresh sandbox NDRs for each scenario. |

## Results that were actually run in the build session

- `pytest`: 121 tests passed (date rules, PII masking, rule parser on unseen phrasings, TMS client under 500/429/lost
  responses, conversation flows, eval hooks end to end against the mock TMS with 25% failures and 25% lost write
  responses, ops API, LLM path with a fake model).
- `python -m scripts.run_eval --mode rules`: 300 of 300 sample conversations reached the gold outcome with the LLM
  switched off. This measures the samples, which the rules were tuned against. It says little about hidden tests.
- Local server + mock TMS (30 requests/min, random 500s): the poller imported 120 NDRs over 3 pages, the eval hooks
  answered while it ran, eight smoke scenarios produced the expected TMS state, and the console and chat pages were
  driven in headless Chrome.

## Not verified in the build session

See "What is not verified" in the README. The short list: the real TMS response formats, the real LLM, the
deployment, and the Hindi and Tamil wording.

## My own entries

Add one dated entry per working session from here on (what I ran, what broke, what I changed, what AI suggested and
whether I accepted it). Start with the real TMS probe and the first eval run with a real LLM.

| Date (IST) | What I did | What broke / what I learned | Where AI helped, and what I checked myself |
|---|---|---|---|

## Review pass (second Claude session)
Found by trying messages outside the 300 samples, fixed in app/nlu_rules.py, with tests added:
- "no no dont return it" / "I never said cancel" were read as a refusal, confidently enough to skip the LLM.
- "ok but not morning" was taken as choosing morning.
- "I already paid online" offered a switch to prepaid.
- "my brother ordered it, I will take it tomorrow" was treated as off-topic.

## Live review and fixes, 26 Dec 2026 (third Claude session)
Found on the deployed app and by reading the pushed code; fixed by Claude with my approval, tests added (132 pass):
- **Agent woke up after a hand-off.** A Wakefit customer said "I didn't order this. Cancel it.", was handed to ops
  (brand config disallowed RTO), then said "yes". The agent treated that as "yes, deliver it" and, replayed locally,
  went on to book a re-attempt for someone who had asked to cancel. Cause: any customer message after any hand-off
  re-activated the agent. Fix: after a hand-off the agent is silent until ops return the chat; STOP is still
  honoured. The one exception is a "no reply" hand-off, where the customer was never promised a person.
  An earlier attempt at this fix (another assistant, not approved by me, never pushed) silenced the no-reply case
  too, which would have dropped late repliers; its regression test was kept and extended.
- **Brand rules nobody asked for.** `config/brands.json` blocked RTO for Wakefit and prepaid for Sugar Cosmetics.
  Those were illustrative values written by the AI in the first session, not from the brief. 54 of the 2,000 seeded
  NDRs would have been handed to ops for no reason. The restrictions are removed; the mechanism and its test stay.
- Not re-verified after this change at the time of writing: the live deployment. Rerun `scripts/smoke_test.py`.
