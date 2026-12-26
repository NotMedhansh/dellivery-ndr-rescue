# Architecture

Dellivery NDR Rescue is one Python process (FastAPI + asyncio) with a SQLite file and two static HTML pages.
This document covers the diagram, the data model, how a conversation and a write-back work, and the trade-offs.

## 1. Diagram

```mermaid
flowchart LR
    TMS[(Dellivery TMS sandbox)]
    subgraph APP[One FastAPI process, one worker]
        POLL[Poller<br/>GET /v1/ndr, paginated, low priority]
        HOOK[Webhook receiver<br/>ndr.created, best effort]
        INGEST[on_ndr<br/>dedupe on awb + ndr_id]
        AGENT[agent.py<br/>conversation state machine]
        NLU[nlu.py<br/>rules first, LLM when unsure]
        CLIENT[tms.py<br/>rate limiter, retries, outbox]
        TIMERS[Timer loop<br/>reminder, hand-off, outbox retry]
        DB[(SQLite)]
    end
    LLM[LLM API<br/>masked text in, JSON out]
    CHAT[Customer chat<br/>/chat/id]
    EVAL[Eval hooks<br/>/api/eval/conversations]
    OPS[Ops console<br/>/console]

    TMS --> POLL --> INGEST
    TMS -.-> HOOK --> INGEST
    INGEST --> AGENT
    CHAT <--> AGENT
    EVAL --> AGENT
    OPS <--> AGENT
    AGENT <--> NLU
    NLU <--> LLM
    AGENT --> CLIENT --> TMS
    TIMERS --> AGENT
    AGENT <--> DB
    CLIENT <--> DB
```

Request path for one customer message:

1. The message arrives from the chat page or the eval hook and takes the per-conversation lock.
2. `nlu.py` turns it into an intent plus slot hints. STOP, pincodes and addresses are found by code. If the rule
   parser is unsure, the text is masked and sent to the LLM, whose JSON is validated before use.
3. `agent.py` moves the state machine: ask for what is missing, read the outcome back, or, after a YES, write.
4. `tms.py` performs the write through the outbox with a deterministic `Idempotency-Key`.
5. The reply is a fixed template in the customer's language. The HTTP response returns only after the write ends.

## 2. Modules

| Module | Responsibility |
|---|---|
| `app/main.py` | HTTP routes: eval hooks, customer chat, ops API, TMS webhook, pages |
| `app/agent.py` | State machine, confirmation, safety exits (STOP, abuse, hand-off), timers, ops actions |
| `app/nlu.py`, `app/nlu_rules.py` | Understanding: lexicon parser in 4 languages, STOP, address and pincode extraction, LLM merge |
| `app/llm.py` | OpenAI-compatible client, pydantic validation of the model's JSON, token cost |
| `app/tms.py` | Per-key sliding-window rate limiter with two priorities, backoff, Retry-After, pagination, idempotent outbox, response parsing |
| `app/timeutil.py` | IST date rules: today to 3 days ahead, never Sunday, no slot that has already passed |
| `app/pii.py` | Masking before the LLM, log redaction, masked display in the console |
| `app/templates.py` | Every sentence the agent can say, in English, Hinglish, Hindi and Tamil |
| `app/brands.py` | Per-brand tone, allowed actions and languages from `config/brands.json` |
| `app/services.py` | Poller, webhook parsing, timer loop, metrics |
| `app/db.py` | SQLite schema and helpers |

## 3. Data model

SQLite, one file. `tenant_id` is a short hash of a TMS API key, so data from the organisers' test keys and from
my own key never mix.

```mermaid
erDiagram
    tenants ||--o{ shipments : owns
    shipments ||--o{ conversations : has
    conversations ||--o{ messages : contains
    conversations ||--o{ actions : writes
    conversations ||--o{ llm_calls : audits
    shipments ||--o{ events : timeline
```

| Table | Key columns | Purpose |
|---|---|---|
| `tenants` | `id`, `api_key` | One row per TMS key. One rate limiter per row. |
| `shipments` | `tenant_id`, `awb`, `ndr_id` (unique together), reason, brand, customer, address, payment | The NDR as read from the TMS. The unique key is what dedupes poll and webhook. |
| `conversations` | `id` (random, also the chat link), `state`, `status`, `outcome`, `mode`, `draft_json`, `proposal_json`, `next_timer_at`, `opted_out` | One chat. `state`: await_intent, await_slot, await_address, await_confirm, done. `status`: active, resolved, closed, handoff. `mode`: agent or human. |
| `messages` | `conversation_id`, `sender` (agent, customer, ops), `text` | The transcript. |
| `events` | `tenant_id`, `awb`, `type`, `detail_json` | The per-shipment timeline: NDR received, messages, what was understood, proposals, confirmations, every write attempt and result, reminders, hand-offs, takeovers. No message text or phone numbers. |
| `actions` | `idem_key` (unique), `kind`, `payload_json`, `status`, `attempts` | The write-back outbox. The row is saved before the request is sent. |
| `opt_outs` | `phone_hash` | Do-not-contact list, stored as a hash scoped to the tenant. |
| `llm_calls` | masked prompt, response, tokens, cost | Audit of exactly what left for the LLM, and the cost per rescue. |

## 4. Conversation state machine

```mermaid
stateDiagram-v2
    [*] --> await_intent: opening question for the failure reason
    await_intent --> await_slot: wants delivery
    await_intent --> await_address: address problem
    await_slot --> await_confirm: valid day and slot
    await_address --> await_confirm: house number, landmark, serviceable pincode
    await_intent --> await_confirm: pay online or refuse order
    await_confirm --> done: YES, then TMS write succeeds
    await_confirm --> await_slot: NO or a change
    await_confirm --> await_address: NO or a change
    done --> [*]
```

Exits that can happen from any state:

- **STOP:** confirm once, call the TMS opt-out, block every later message. Decided by code, even after takeover.
- **Abuse:** close politely, no write-back.
- **Discount or refund request:** refuse with a fixed sentence, stay in the same state.
- **Off-topic or not understood:** steer back to the pending question; three in a row goes to ops.
- **No reply:** one reminder, then hand-off to ops. If the customer writes later, the agent picks up again.
- **Hand-off or human takeover:** the agent stays silent until ops return the chat.

## 5. Write-back and idempotency

```mermaid
sequenceDiagram
    participant A as agent.py
    participant O as actions (outbox)
    participant T as TMS
    A->>O: insert row, key = hash(tenant, awb, ndr, action, payload)
    A->>T: POST with Idempotency-Key
    T--xA: write applied, response lost (500 or timeout)
    A->>T: retry, same key
    T-->>A: 200 (TMS dedupes)
    A->>O: status = succeeded
```

- The key is derived, not random. A retry after a lost response, a crash or even a wiped database sends the same
  key, so the TMS cannot book twice.
- If the outbox already shows the action as succeeded, the TMS is not called again.
- 4xx is not retried: the customer is asked for a different date or pincode. 5xx, timeouts and 429 are retried
  with backoff and `Retry-After`.
- If the time budget runs out, the customer is told the team will confirm, never that it is booked. The timer
  loop keeps retrying the same row.
- A slot that is already booked is not changed by the agent. That request goes to ops, because a second booking
  is the failure the TMS owner described.

## 6. Rate limiting and polling

- One sliding-window limiter per TMS key: 27 requests in any 60 seconds (the limit is 30).
- Two priorities. The poller is low priority, may use only 15 of the 27, and yields whenever a live conversation
  is waiting. So polling 2,000 NDRs (40 pages) cannot starve a customer reply.
- The webhook is treated as a hint only, because it drops events. The poller is the source of truth.

## 7. Safety and PII

- The LLM sees only masked text: phones, pincodes, long numbers, emails, the customer's name and any address span
  are replaced by tags. Addresses are extracted by code first, so they are captured without being sent out.
- Logs pass through a redaction filter. The console masks name, phone and address until a logged "reveal".
- The agent speaks only through templates, and a test fails if any template mentions a refund or discount.
- A single `send()` function is the only way a message leaves, and it checks the opt-out flag.

## 8. Trade-offs

| Choice | Why | What it costs |
|---|---|---|
| Templates, not LLM-written replies | Cannot promise money, cannot invent a date, same wording every time | Replies are stiff; a new situation needs a new template in 4 languages |
| Rules first, LLM only when unsure | Cheap, fast, still works when the LLM is down | Rules can be confidently wrong on a phrasing nobody tested |
| Address extraction by code | Legal: no addresses to a third-party model | Unusual address formats parse badly; the read-back and YES catch it |
| Confirm before every write | A wrong reschedule costs a courier trip | One extra message per conversation |
| Hand off instead of changing a booked slot | Zero double bookings | Some customers wait for a person for a simple change |
| One process, SQLite | Nothing to operate; the limiter and locks are simple in-memory objects | No horizontal scaling; exactly one worker |
| Render free plan | Free until 31 Jan | Disk is wiped on restart, so console history and old chat links are lost. Derived keys mean a wipe cannot cause a double booking |
| Web chat, not WhatsApp | No Business API approval needed for the pilot | Reply rates on real WhatsApp are unknown |
| Shared console password | Enough for a pilot desk | No per-agent audit |

## 9. What I would do next

1. Postgres and a second worker, with the rate limiter moved to the database or Redis.
2. Real WhatsApp Business API with approved templates, then measure reply rate.
3. Take the city from the pincode on an address update (today the old city is kept).
4. Feed delivery outcomes back from the TMS so "rescued" means delivered, not just scheduled.
5. Native review of the Hindi and Tamil templates.
6. Outbound voice for customers who never reply.
