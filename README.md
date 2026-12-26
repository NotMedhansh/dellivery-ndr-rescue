# Dellivery NDR Rescue

Saves failed cash-on-delivery deliveries: reads NDR events from the Dellivery TMS, talks to the customer on a
WhatsApp-style chat in their language, fixes what can be fixed (new slot, corrected address, switch to prepaid,
or a confirmed return), writes the result back to the TMS without ever double-booking, and gives the ops desk a
console to watch, take over and measure.

India AI Open, Round 2, Forward Deployed Engineer (Build).

- Live link: https://dellivery-ndr-rescue-60dg.onrender.com
- Architecture, data model and trade-offs: [ARCHITECTURE.md](ARCHITECTURE.md)
- Discovery note: [docs/discovery.md](docs/discovery.md)  ·  AI usage and build log: [docs/build_log.md](docs/build_log.md)

## Try it (no setup)

| What | Where | Login |
|---|---|---|
| Ops console | https://dellivery-ndr-rescue-60dg.onrender.com/console | Password: `Password@200` |
| Customer chat | In the console, open a conversation and click "Open customer chat" | None (the link is the key) |
| Test hooks | `POST /api/eval/conversations`, `POST /api/eval/conversations/{id}/messages` | None; send your own `tms_api_key` |
| Health | https://dellivery-ndr-rescue-60dg.onrender.com/healthz | None |

In the console, "+ Test NDR" creates a fresh NDR in the TMS sandbox and opens its chat. All customer data is the
sandbox's synthetic data, and is masked in the console until you click "Show personal data".

## Feature status

| Feature | Status |
|---|---|
| M1 Discovery note | Done: `docs/discovery.md` |
| M2 TMS client: retries, rate limit, pagination, idempotent writes | Done. Verified against the real sandbox |
| M3 Conversation agent, 4 languages, confirm before write, one reminder | Done. Reminder timing verified in tests only |
| M4 Write-back (re-attempt, address, prepaid, RTO, opt-out) and timeline | Done. All five writes verified on the live link |
| M5 Ops console: live list, filters, takeover, manual actions, metrics | Done |
| M6 Safety: PII masking, no promises, STOP | Done |
| Test hooks | Done, paths and bodies exactly as specified |
| G1 Eval harness and INR per rescue | Done: `scripts/run_eval.py` |
| G2 Per-brand config | Done: `config/brands.json` |
| Bonus: pincode serviceability check | Done |
| Bonus: Hindi and Tamil script replies | Done (no native review yet) |
| Bonus: outbound voice | Not built |

## AI usage log

Almost all of the code was written with Claude (Anthropic) across three sessions; I ran the real-TMS probe, the
deployment, the Gemini setup and the live tests, and decided which fixes to accept. At runtime an LLM
(`gemini-3.1-flash-lite`) only classifies a masked customer message into JSON. The full record, including what
broke and one AI change I rejected, is in [docs/build_log.md](docs/build_log.md).

## Architecture

```
TMS sandbox ──(poll /v1/ndr, paginated, low priority)──┐
     ▲   └──(webhook ndr.created, best effort)─────────┤
     │                                                 ▼
     │                                         services.on_ndr  ── dedupe on (awb, ndr_id)
     │                                                 │
     │                                                 ▼
     │      customer chat (/chat/{id})  ◄──►   agent.py  state machine  ◄──►  ops console (/console)
     │      eval hooks (/api/eval/...)  ───►   │   ▲                          takeover, actions, metrics
     │                                         │   │ intent + slots (validated JSON)
     │                                         │   └── nlu.py: rules first, LLM on MASKED text when unsure
     │                                         ▼
     └── tms.py: one rate limiter per key, backoff, Retry-After, outbox + deterministic Idempotency-Key
                                               │
                                           SQLite: shipments, conversations, messages, events (timeline),
                                                   actions (outbox), opt_outs, llm_calls (audit + cost)
```

One Python process (FastAPI + asyncio), SQLite, static HTML/JS for the two screens. No queue, no Redis, no
frontend build. The rate limiter, the per-conversation locks and the background loops live in that one process,
which is why it runs with exactly one worker.

### Who decides what

| Decision | Made by |
|---|---|
| What the customer meant (intent, day words, slot) | `nlu_rules.py` lexicons; the LLM only when the rules are unsure (`NLU_MODE=hybrid`) |
| STOP | Code only (`nlu_rules.is_stop`), in every mode, even after human takeover |
| Pincode, house number, street, landmark | Code only (`nlu_rules.parse_address`). Address text is replaced by `[ADDRESS]` before any LLM call |
| Which calendar date "parso" is, whether it can be booked | `timeutil.py`: IST, today to 3 days ahead, never Sunday, not a slot that has passed |
| Whether to write to the TMS | `agent.py`: only after the customer confirms a read-back |
| What the agent says | `templates.py`: fixed sentences in en / Hinglish / Hindi / Tamil. The LLM never writes customer text |

## How each requirement is met

| Req | Where | Notes |
|---|---|---|
| M1 Discovery note | `docs/discovery.md` | Users, today's process, metrics, scope, risks |
| M2 TMS integration | `app/tms.py` | Sliding-window limiter shared per key (27/min, 12 reserved for live chats), backoff with jitter on 5xx/timeouts, Retry-After on 429, pagination, outbox with a deterministic `Idempotency-Key` saved before sending |
| M3 Conversation agent | `app/agent.py`, `app/nlu*.py`, `app/templates.py` | Opening question per reason code, reply in the customer's language, slot / address (pincode checked) / prepaid / RTO, read-back and YES before writing, one reminder, polite close on abuse. Once a chat is handed to ops the agent stays silent (only STOP is still acted on); a customer who replies after a no-reply hand-off is picked up again |
| M4 Write-back and timeline | `app/tms.py`, `events` table | Re-attempt, address, payment-mode, RTO, opt-out. Every step (NDR received, messages, understanding, proposal, confirmation, each write attempt and result, hand-offs) is an event on the shipment |
| M5 Ops console | `app/static/console.html`, `/api/ops/*` | Live list (needs-ops first), filters, conversation view, take over / return, reply, manual actions through the same idempotent path, metrics, TMS view |
| M6 Safety | `app/pii.py`, `app/agent.py` | Masking before the LLM and in logs, masked PII in the console by default, templates cannot promise money, STOP calls opt-out, confirms once and blocks all later sends |
| Test hooks | `app/main.py` | `POST /api/eval/conversations`, `POST /api/eval/conversations/{id}/messages`, behind `EVAL_HOOKS_ENABLED=true`, using the `tms_api_key` from the request; the reply returns after write-backs finish |
| G1 Eval harness | `scripts/run_eval.py` | Replays the 300 samples through the real agent, scores outcomes, reports INR per rescued shipment |
| G2 Per-brand config | `config/brands.json`, `app/brands.py` | Tone, allowed actions, languages; a disallowed action goes to ops. The shipped config restricts no action, because the brief names no brand-specific restriction |
| Bonus: pincode check | `tms.check_pincode` | `GET /v1/pincodes/{pincode}` before proposing an address |
| Bonus: Hindi / Tamil script | `app/templates.py` | Devanagari and Tamil-script replies |
| Bonus: voice | not built | Out of scope; see the discovery note |

## Run it locally

Needs Python 3.11 or newer.

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                   # Windows: copy .env.example .env
pytest                                                 # 132 tests, about 2 seconds, no network
python -m scripts.run_eval --mode rules                # G1 harness without any LLM
```

### Option A: everything offline, against the mock TMS

```bash
# terminal 1: mock TMS with random 500s, lost responses and a 30/min limit
uvicorn scripts.mock_tms:app --port 9000
# terminal 2: create a mock key (printed by the mock, it is not a real secret) and put it in .env
curl -s -X POST localhost:9000/v1/sandbox/tenants -H "content-type: application/json" -d '{"name":"me"}'
#   in .env: TMS_BASE_URL=http://127.0.0.1:9000  TMS_API_KEY=<that mock key>  OPS_PASSWORD=demo
uvicorn app.main:app --port 8000
# terminal 3
python -m scripts.smoke_test --base-url http://127.0.0.1:8000
```

Open http://127.0.0.1:8000/console (password from `OPS_PASSWORD`). "Open customer chat" on any conversation
gives you the customer's side.

### Option B: against the real TMS sandbox

```bash
python -m scripts.probe_tms --create-tenant   # creates your key and appends it to .env. It is never printed.
python -m scripts.probe_tms                   # read-only: about 7 requests, writes probe_output.json (masked)
python -m scripts.probe_tms --writes          # also tries every write on a FRESH sandbox NDR
uvicorn app.main:app --port 8000
python -m scripts.smoke_test --base-url http://127.0.0.1:8000
```

**Do this before deploying.** The TMS docs do not show response bodies. `probe_tms.py` prints how the client
parsed each answer (`parsed N NDRs`, `next_page`, `parse_serviceable`). If any of those look wrong, the only
code to change is the section marked `RESPONSE PARSING` in `app/tms.py`. `probe_output.json` has keys, phones,
names and address lines masked, so it is safe to share when asking for help.

### LLM key (optional but recommended)

Without `LLM_API_KEY` the agent runs on rules only. For messages the rules are unsure about, set any
OpenAI-compatible endpoint in `.env`:

```
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_API_KEY=<your key>
LLM_MODEL=llama-3.3-70b-versatile
```

Then measure before you trust it:

```bash
python -m scripts.run_eval --mode hybrid --show-failures      # LLM only when rules are unsure
python -m scripts.run_eval --mode llm_first --show-failures   # LLM on every message
```

Pick the mode with the better outcome accuracy and note the INR per rescue it reports. Set the two
`LLM_PRICE_*` values and `USD_INR` to your provider's current numbers first, or the cost is wrong.

## Deploy

The repo has a `Dockerfile` and a Render blueprint (`render.yaml`). Any host that runs one Docker container
works.

**Render, free plan**
1. Push this repo to GitHub (public). In Render: New > Blueprint > select the repo.
2. Fill the values it asks for: `TMS_API_KEY`, `OPS_PASSWORD`, `PUBLIC_BASE_URL` (the `https://...onrender.com`
   URL Render shows; set it after the first deploy and redeploy), and the `LLM_*` values if you use an LLM.
3. Add a free uptime pinger (for example UptimeRobot or cron-job.org) on `https://<app>/healthz` every 10 minutes.

Know what the free plan does: the service sleeps after 15 minutes without traffic and takes about a minute to
wake, which is why step 3 matters for automated tests; and its disk is wiped on every restart, redeploy or
sleep, so the SQLite file (`/tmp/ndr.db`) and with it the console history start empty again. The TMS remains
the source of truth and idempotency keys are derived, not stored, so a wipe cannot cause a double booking, but
conversation ids from before the wipe stop working.

**If you can spend a few dollars** use a paid instance with a persistent disk and set `DB_PATH` to a path on
that disk. That removes both problems and is what I would do for anything beyond a demo.

After deploying:

```bash
curl https://<app>/healthz                                   # eval_hooks must be true
python -m scripts.smoke_test --base-url https://<app>        # uses TMS_API_KEY from your local .env
```

## Environment variables

All are documented in [.env.example](.env.example). The ones that matter most:

| Variable | Meaning |
|---|---|
| `EVAL_HOOKS_ENABLED` | `true` exposes the two `/api/eval/...` hooks (off by default) |
| `TMS_API_KEY` | Your own sandbox key, used by the poller and the console. The eval hooks use the key in each request |
| `OPS_PASSWORD` | Console password. The console shows masked personal data by default |
| `NLU_MODE` | `hybrid` (default), `llm_first`, or `rules` |
| `REMINDER_AFTER_MIN`, `HANDOFF_AFTER_MIN` | Silence before the single reminder, then before hand-off to ops |
| `AUTO_START_LIMIT` | How many polled NDRs get a conversation automatically (the rest wait in "Not contacted yet") |
| `OPT_OUT_SCOPE` | `phone` (default) or `shipment`; see the note in `.env.example` |

## What is verified, and what is not

Verified on the live link against the real TMS sandbox (26 Dec, `scripts/smoke_test.py`, 8 scenarios): re-attempt
(including a Sunday request moved to Monday), address update after a rejected pincode, prepaid switch, RTO, discount
refusal, abuse close, off-topic steering and STOP. Each expected TMS state was read back from the TMS.

Not verified:

1. **Hidden-test accuracy.** 300/300 on the samples in rules-only mode is a regression check on data the rules
   were tuned on, not an estimate for unseen conversations.
2. **LLM failures on the live app.** Malformed output and outages are tested only with a fake model; the code falls
   back to the rule parser.
3. **Reminder and no-reply hand-off in real time.** Tested with a fake clock.
4. **City on an address update.** The agent keeps the shipment's existing city with the new pincode.
5. **Webhook delivery.** Polling does not depend on it.
6. **Hindi and Tamil wording.** No native review.
7. **Cost per rescue.** Shows INR 0 because the LLM is on a free tier.
8. **Load.** One process and SQLite; nothing was load tested.

## Repository layout

```
app/
  main.py        HTTP routes: eval hooks, chat, ops API, webhook
  agent.py       conversation state machine, timers, ops actions
  nlu.py         rules + LLM orchestration      nlu_rules.py  lexicon parser, STOP, address/pincode extraction
  llm.py         OpenAI-compatible client, JSON validation, cost
  tms.py         rate limiter, retries, idempotent outbox, response parsing
  timeutil.py    IST date rules                 pii.py        masking and log redaction
  templates.py   every sentence the agent can say, 4 languages
  brands.py      per-brand config               services.py   poller, webhook parsing, timers, metrics
  db.py          SQLite schema                  static/       console.html, chat.html
config/brands.json
scripts/         probe_tms.py, smoke_test.py, run_eval.py, mock_tms.py
tests/           132 tests
docs/            discovery.md, build_log.md
ARCHITECTURE.md  diagram, data model, trade-offs
data/pack/       the pilot pack (samples used by the eval harness, events used by the mock)
```
