# Discovery note: Dellivery NDR Rescue pilot

Sources: client brief (Ritu, Head of Last-Mile Ops), kick-off call (Ritu; Karan, TMS; Fatima, NDR desk), TMS sandbox docs, 2,000 NDR events, 300 sample conversations.

## 1. Users

- **Customer** with a failed COD delivery: wants it fixed in two or three messages, in their own language, and to be left alone after STOP.
- **NDR desk** (40 people, Gurugram): wants to see every conversation, step into any of them, and spend time only on cases a bot cannot close.
- **Ops head**: wants one rescued number, the cost per rescue, and no surprises from brands or legal.
- **Courier**: needs the right slot and address on the next run, and never the same shipment twice.
- **Brand**: wants lower RTO and nobody promising its customers money.

## 2. Today's process

A courier marks a failed attempt (about 18% of COD shipments). The desk phones customers from a spreadsheet, reaches about 35%, usually after the shipment is already marked for return, and types the result into the TMS. The rest go back to the seller at INR 150 to 200 each. Pilot-brand RTO is 31%.

It fails because contact is late, voice only, and limited by 40 people.

In the 2,000 events: unreachable 38%, address issue 23%, deliver-later 14%, refused 13%, cash not ready 12%. About 87% therefore have a fix that is one TMS write (slot, address or payment mode). Language preference is missing on 31% of events, so language must be detected from the reply.

## 3. Success metrics

| Metric | Baseline | Target (4 weeks) | Source |
|---|---|---|---|
| RTO rate, pilot brands | 31% | under 24% | TMS shipment status (lagging) |
| Re-attempt success | unknown | over 70% | Delivered / re-attempts we scheduled, from TMS |
| Median time to resolve | unknown | under 2 hours | Console |
| NDR to first message | hours | under 30 minutes | Console |
| Customers who reply | about 35% reached | above that | Console |
| Cost per rescued shipment | none | under INR 10 | Console and eval harness |
| Double bookings | 1 last quarter | 0 | Bookings per shipment in TMS |
| Messages after STOP | none | 0 | Event log |

"Rescued" here means the fix was written to the TMS, not that the parcel was delivered. The first two rows decide the pilot and need delivery outcomes from the TMS.

## 4. Scope

**In scope**
- Intake by polling the paginated NDR feed; the webhook is only a faster path because it drops events.
- A chat agent that opens with the right question for each failure reason and replies in English, Hinglish, Hindi or Tamil.
- Four outcomes, each read back and confirmed before any write: re-attempt slot, corrected address (house number, landmark, pincode checked with the TMS), switch to prepaid, RTO when the customer insists.
- Idempotent write-back, a per-shipment timeline, one reminder, then hand-off to the desk.
- Ops console: live list, filters, conversation view, takeover, manual actions, metrics.
- Safety: STOP, no promises, polite close on abuse, PII masked before the LLM and in logs.
- Per-brand config and an eval harness with cost per rescue.

**Not in scope**
- Real WhatsApp Business API (the channel is a WhatsApp-style web chat).
- Outbound voice for non-responders.
- Collecting payment: the TMS sends the link, we only switch the mode.
- Changing a slot that is already booked: a second booking is the failure Karan described, so it goes to a person.
- Refunds, discounts, complaints: refused, with re-delivery or return offered instead.
- Per-agent logins and roles (one console password in the pilot).

## 5. Decisions that shape the build

1. **The LLM reads; code decides.** The model turns a masked message into validated JSON. Dates, pincodes, confirmation, writes and every customer-facing sentence are plain code and fixed templates.
2. **Addresses never reach the LLM.** Code extracts the address and replaces it with a tag first, which satisfies legal while still capturing the correction.
3. **Deterministic idempotency keys, saved before sending.** The TMS can apply a write and lose the response; the retry must carry the same key.
4. **When unsure, hand to the desk** with the reason attached.

## 6. Risks

| Risk | Mitigation | What remains |
|---|---|---|
| Wrong reschedule | Read-back with weekday and date, explicit YES, date rules in code | Customer confirms without reading; sample weekly |
| Double booking | One key per action, outbox, one booking per conversation | Relies on the TMS honouring the key |
| TMS down or rate limited | Shared limiter, backoff, Retry-After, polling yields to live chats | Long outages break the 30-minute target |
| PII reaching the LLM vendor | One masking function, audit table of every prompt, tests | PII in forms the masker does not know |
| Message after STOP | One send function checks the opt-out list | Customer with a second phone number |
| Promise of money | Templates only; a test fails if one mentions an incentive | Desk agents typing by hand (console warns) |
| Hindi or Tamil wording reads badly | Short fixed templates | Needs native review before real customers |
| Low reply rate to an unknown chat | Brand and item named in the first line | The open question of the pilot |
