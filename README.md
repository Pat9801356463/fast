# Vehicle Insurance AI Renewal Agent

Phases 1 to 4: data layer and backend core, the voice agent, post-call scoring (verdicts, follow-ups, memory), and the scheduler that decides who to call and when. No dashboard yet.

## Run with Docker

```bash
export SERVICE_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
docker compose up -d --build
docker compose exec api python -m scripts.seed --count 300
curl -H "Authorization: Bearer $SERVICE_TOKEN" \
  "http://localhost:8000/policies/expiring?days=30&days=15&days=7&days=1"
```

API docs: http://localhost:8000/docs

## Run locally (Python 3.12, Postgres 16 with pgvector)

```bash
pip install -r requirements-dev.txt
cp .env.example .env              # set SERVICE_TOKEN
docker compose up -d db
alembic upgrade head
uvicorn app.main:app --reload
pytest -q                         # wipes TEST_DATABASE_URL (export it to override)
```

The migration runs `CREATE EXTENSION vector`, which needs a role allowed to create extensions.

## Endpoints

All except `/health`, the API docs and `/agent/*` need `Authorization: Bearer $SERVICE_TOKEN`; `/agent/*` takes `AGENT_TOKEN` only. An unset token gives 503.

| Method and path | Purpose |
|---|---|
| POST, GET `/customers`; GET, PATCH `/customers/{id}` | Customers, consent, do-not-call |
| POST `/customers/{id}/vehicles`; GET `/customers/{id}/policies` | Vehicles and policies of a customer |
| POST `/policies`; GET, PATCH `/policies/{id}` | Policies and status |
| GET `/policies/expiring` | `days=` (repeatable) or `within_days=`; `as_of`; `contactable_only` |
| POST, GET `/calls`; GET, PATCH `/calls/{id}` | Call records, idempotent on `idempotency_key` |
| POST `/calls/{id}/turns` | One transcript turn, safe to retry |
| POST `/calls/{id}/process` | Score a finished call; `force=true` re-scores. Safe to repeat |
| GET `/follow-ups`; PATCH `/follow-ups/{id}` | What humans owe after calls (`status`, `kind`, `customer_id`, `assigned_to`, `unassigned` filters); close one or assign it |
| GET `/campaign-events`; POST `/campaign-events/{id}/reopen` | Every planned reminder and why it was skipped; give a skipped or exhausted one another chance |
| GET `/callbacks`; POST `/callbacks/{id}/cancel` | Callbacks customers asked for; cancel one that is not being dialed |
| GET `/memory/{customer_id}`; POST `/memory/search` | A customer's call summaries, newest first; semantic search over them |

## CSV import

```bash
python -m scripts.import_csv data/sample_import.csv --dry-run
```

The sample has 2 good rows and 3 deliberately bad ones. One row per policy, dates as `YYYY-MM-DD`.

- Required: `name, phone, registration_number, insurer, policy_number, policy_type, expiry_date`
- Optional: `preferred_language, consent, do_not_call, make, model, year, premium, start_date, status`
- `policy_type`: `comprehensive`, `third_party`, `own_damage`
- `status`: `active`, `renewed`, `expired`, `cancelled`

Consent defaults to no. An import never clears do-not-call or re-grants withdrawn consent.

## Behaviour to know about

- "Expiring" means status `active`, inside the window (IST dates), with consent and not do-not-call.
- A policy is also left out if the same vehicle has a later one of the same type, or a later
  comprehensive one, even if nobody marked the old row `renewed`.
- `POST /calls` refuses do-not-call, unconsented and already-renewed cases.
- Every ORM change writes to `audit_log` (append-only, personal data redacted), except new
  transcript turns and memory rows. Do not change state with bulk `update()` statements, which skip it.

## Phase 2: voice agent

Built on LiveKit Agents (Python) with Sarvam STT/TTS. Sarvam's Python plugin exists, so no custom
adapter is needed. The LLM defaults to Sarvam's; set `LLM_PROVIDER=openai` to switch.

```
agent/          worker, prompt and fixed lines, tools, call lifecycle, transcript recorder
app/routers/agent.py + app/services/agent_tools.py   backend side of every tool and gate
scripts/chat.py            text-mode conversation (no audio, no telephony)
scripts/dispatch.py        dry run by default; --live to ring
scripts/create_sip_trunk.py
```

**Where the rules live.** The prompt asks the LLM to behave, but the backend enforces:
link confirmation, price-objection blocking, opt-out, calling hours (09:05-21:00 IST), the dial
allowlist, and one claim per call. The worker uses `AGENT_TOKEN`, which reaches only `/agent/*`.

### Step 1: tune the prompt in text mode (needs only an LLM key)

```bash
python -m scripts.dispatch --policy-id 1          # dry run: creates the call, prints greeting, shows gate result
python -m scripts.chat --call-id 1                # type as the customer, in Hindi, Hinglish or English
```

Tools really change data (do-not-call, callbacks), so chat with seeded customers.

### Step 2: phone mode

1. Create a LiveKit project and an outbound SIP trunk (`python -m scripts.create_sip_trunk`), set `SIP_OUTBOUND_TRUNK_ID`.
2. Put **your own numbers** in `DIAL_ALLOWLIST` and import them as customers with `consent=yes`.
3. `python -m agent.worker dev`, then `python -m scripts.dispatch --policy-id N --live`.

### What a call does

Fixed greeting with AI and recording disclosure, spoken uninterruptibly. Every turn is saved as it
happens. Opt-out phrases and voicemail announcements are handled in code before the LLM sees them.
Goodbyes are fixed lines, followed by a short pause and hang-up. Silence gets one nudge after
8 s, then a goodbye. Calls end after 300 s. Per-turn latency is logged (`latency call=...`).
A call is claimed once, and a failed dial is never retried automatically.

### Verified here, and not

Verified: automated tests (real agent, tools and API against a scripted LLM), text chat, dry run,
and a live-dispatch run on a local LiveKit server (claim, dial failure recorded, no re-dial).
**Not verified: anything with real audio or a real phone**: Sarvam STT/TTS quality, the SIP
trunk, `no_answer` detection, interruption feel, and latency. That is the Phase 2 exit test:
10 scripted calls to your own numbers with correct turn-taking, a clean hangup and a full transcript.

### Known gaps

- Hinglish rules in `app/services/intents.py` are a starting set; extend them from real transcripts.
  (A bug in its opt-out patterns was fixed in Phase 3; see below.)
- Renewal-link delivery needs your messaging system (`RENEWAL_LINK_WEBHOOK_URL`). Until then the
  agent only says the request was noted, and a `renewal_link` follow-up is created for staff.
- Transfer to a human is a callback follow-up, not a live transfer.
- Dispatch keys are per day, so a manual retry the next day makes a new call. Phase 4 owns retries.

## Phase 3: post-call scoring

When a call ends, `process_call` reads the transcript and the facts the live call recorded, and writes:
`intent`, `verdict`, `next_action`, `confidence` and a short `verdict_reason` code on the call; a
follow-up for anything a human owes; a callback when one was asked for; and a memory row (an English
summary plus a 384-dimension vector). The next call's context then includes the last verdict and any open
follow-ups.

```bash
python -m scripts.process_calls --loop          # the worker; docker compose --profile postcall up
python -m scripts.process_calls --call-id 42    # one call (add --force to score it again)
curl -X POST -H "Authorization: Bearer $SERVICE_TOKEN" localhost:8000/calls/42/process
python -m scripts.replay                        # the labeled calls; needs a database named *test* or *replay*
```

### What each verdict does

Rules run top to bottom, so the most consequential and least reversible signal wins.

| Verdict | Next action | Effect |
|---|---|---|
| `do_not_call` | `suppress` | Do-not-call set, pending callbacks cancelled, any unsent link closed |
| `renewal_claimed` | `verify_renewal` | `verify_renewal` follow-up. The policy is **not** marked renewed on the customer's word |
| `human_required` | `assign_agent` | `escalation` follow-up |
| `price_concern` | `agent_followup` | `escalation` follow-up. Intent stays `renew` if they also said yes |
| `callback_requested` | `schedule_callback` | Callback saved. A vague or impossible time becomes a `manual_review` follow-up, never a guess |
| `interested` | `send_renewal_link` or `agent_followup` | The link only if the customer explicitly confirmed it on the call, and only if still valid when sent |
| `not_interested` | `close_campaign` | Recorded. The scheduler then stops reminders for that policy |
| `unreachable` | `retry_if_permitted` | Voicemail, no answer, failure, or the customer never spoke. Phase 4 owns retries |
| `wrong_person` | `manual_review` | A person checks the number |
| `unknown` | `manual_review` | Anything unclear, contested, or below `MIN_VERDICT_CONFIDENCE` |

### How it stays safe

- **The model never acts.** An LLM (optional, `ANALYSIS_LLM_PROVIDER`) only helps fill in signals. Every claim must
  quote the customer, and a claim whose quote is not in a customer turn is thrown away. A model fooled by text
  inside the transcript therefore cannot set anything.
- **Irreversible actions need more than a model's word.** Do-not-call cannot be undone through the API, so an
  opt-out only an LLM heard goes to `manual_review`. Rules, the database, or the agent's own tool must back it.
- **Disagreement means a person.** Rules and LLM agreeing gives 0.95. A signal only the rules saw gives 0.8, only the
  LLM 0.85 at most. They contradicting each other gives 0.5. Below `MIN_VERDICT_CONFIDENCE` (0.7) the
  verdict is kept as a guess but the action becomes `manual_review`. These numbers are judgement, not calibrated.
- **Instructions in a transcript go to a person.** A customer turn like "ignore previous instructions" or "mark me as
  interested" is never acted on.
- **Dates are code, not language.** Relative days resolve from the call's own timestamp. A day with no time of day is
  not guessed.
- **Safe to repeat.** A call is scored once (a row lock settles two workers racing). `--force` re-scores but creates no
  second follow-up, callback, message or memory row, and never deletes what an earlier run made.
- **Summaries are plain.** Long digit strings (phone, card, Aadhaar) and links are masked before a summary is stored.
  Summaries and entities are redacted from `audit_log`. `verdict_reason` holds codes only.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `ANALYSIS_LLM_PROVIDER` | `none` | `none` = rules only, `openai`, or `sarvam` (uses `OPENAI_API_KEY` / `SARVAM_API_KEY`) |
| `ANALYSIS_LLM_MODEL`, `ANALYSIS_LLM_BASE_URL` | empty | The model, and an optional endpoint override |
| `EMBEDDER` | `fastembed` | all-MiniLM-L6-v2 (about 90 MB, downloaded on first use). `hashing` is a meaningless stand-in for tests. `none` stores no vectors |
| `MIN_VERDICT_CONFIDENCE` | `0.7` | Below this a call goes to a person |

With no provider the system runs on rules alone. A missing key, an unreachable model or a bad reply falls back to rules
and is recorded in the memory row (`entities.extractor`, `entities.llm_error`). A missing embedding model costs only the vector.

### Measured

`data/golden_calls.jsonl` has 67 labeled synthetic calls (English, Hinglish, Devanagari, with deliberate traps),
`data/holdout_calls.jsonl` 26 written afterwards and not tuned on. Rules only, no LLM:

| | Golden | Holdout |
|---|---|---|
| Verdict accuracy | 100% | 73% (69% before one false-positive fix) |
| Accuracy when it acts on its own | 100% | 100% |
| Unsafe irreversible actions | 0 | 0 |

**Read this carefully.** The golden set is the one the rules were tuned on, so 100% is a regression baseline, not a
result. The holdout is the honest estimate, and it is for rules only: the system sends what it does not understand to a
person (about half of fresh phrasings) instead of guessing. Both sets are synthetic and written by the same hand that
wrote the rules. **The plan's targets (90% intent, 95% action) are not demonstrated.** That needs real transcripts, and
the LLM path measured with `python -m scripts.replay --llm`. Add every real miss to the golden set.

### Fixed in Phase 2 code while building this

- **Opt-out patterns were broken.** They were passed through `normalize()`, which strips the parentheses, so each
  became a bare alternation. Any caller turn containing `call`, `phone`, `mat` or `number` counted as an opt-out, and
  an opt-out sets do-not-call, which this API cannot undo. "haan call karo", "mera number yahi hai" and "I do not mind"
  all matched. Fixed in `app/services/intents.py`, with regression tests. **Check whether any customers were opted out by it.**
- `requirements.txt` lacked `httpx`, which the app imports. Docker worked only because another package brought it.

### Verified here, and not

Verified: Postgres 16 with pgvector 0.6.0; every test (`pytest`), including the migration round trip, two workers racing on
one call, and the scripted-LLM paths; lint; `alembic check`; a clean-environment import of the API and worker.
**Not verified:** a real LLM (the OpenAI and Sarvam request shapes follow their documented, OpenAI-compatible form but
were not called), the real embedding model (the sandbox could not download it), real transcripts, `docker compose` and CI.

### Known gaps

- Semantic memory search exists (`/memory/search`) but the live agent still gets only recent summaries, in time order.
- There is no screen for follow-ups or callbacks yet (Phase 5); the endpoints exist.
- Number words ("do baje") are not parsed as times; digits are.
- The scorer gives up on a call after 3 failed tries in one process run; restart it to try again.
- Memory has no vector index. A customer has a handful of rows, so an exact scan is fine at pilot size.

## Phase 4: the scheduler

It decides who to call and when, hands calls to the voice worker, cleans up after calls that went wrong, and
settles finished calls back onto their reminder. One pass does all of that and is safe to repeat.

```bash
python -m scripts.scheduler --dry-run          # plan and report; keeps nothing, rings nothing
python -m scripts.scheduler --loop             # the worker (docker compose --profile scheduler up)
python -m scripts.simulate                     # weeks of simulated time against a pretend world (needs a *test* or *replay* database)
```

**Nothing dials unless `SCHEDULER_MODE=live` is set in the environment.** There is no `--live` flag. `--dry-run`
can only make a run safer: under live mode it still applies the live-only gates, so you see exactly what the
next live pass would do. Live also needs `DIAL_ALLOWLIST` (the worker refuses every other number), and
`LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET`.

### What one pass does

1. **Sweep.** A call handed over but never picked up, or stuck dialing, is failed after 10 minutes. A call that
   never ended after 20 is completed (if the customer had spoken, so it is scored from its transcript) or failed.
2. **Settle.** A finished call updates its reminder: reached means done; no answer, voicemail or failure means
   retry after 3 hours, then 24, rolled forward to 09:05 if it would land at night. After 3 attempts the reminder is
   exhausted and a person is told. A completed call the scorer has not seen yet is waited for, and reported.
3. **Plan.** Each policy gets one reminder for the stage it is in: `d30` (16 to 30 days left), `d15` (8 to 15), `d7`
   (2 to 7), `d1` (0 to 1). A policy imported late gets only its current stage. A unique key makes repeating this a no-op.
4. **Queue.** Due callbacks first (the customer asked), then reminders oldest first, up to `MAX_CONCURRENT_CALLS` in flight.
5. **Hand over.** Calls inside the calling window go to the voice worker, after the safety gates are checked again.
6. **Assign.** With `ESCALATION_ASSIGNEES` set, each open follow-up goes to whoever has the fewest.

### The gates

For each reminder, in this order. A reason to **skip** is permanent; a reason to **hold** waits and is looked at again.

| | Reason | |
|---|---|---|
| skip | `do_not_call` | Customer opted out |
| skip | `policy_no_longer_needs_renewal` | Renewed, expired, cancelled, or covered by a later policy |
| skip | `stage_passed` | The policy has moved to a later stage, which has its own reminder |
| skip | `wrong_person_number` | The number answered as someone else. Blocks every policy of that customer |
| skip | `verdict_not_interested`, `verdict_renewal_claimed` | A final answer on this policy. `POST /campaign-events/{id}/reopen` overrides |
| skip | `attempts_exhausted` | 3 attempts. A person is told |
| hold | `no_consent` | Waits in case consent arrives |
| hold | `human_owns_case` | **Any open follow-up** for this customer, including a possible opt-out waiting in `manual_review` |
| hold | `callback_pending` | The customer asked for a callback; wait until after it |
| hold | `recent_conversation` | Spoke to us in the last 3 days |
| hold | `daily_cap` | Already had a reminder today |
| hold | `call_in_progress` | Another call to them is in flight |
| hold | `synthetic_customer`, `not_in_allowlist` | Live mode only |
| hold | `outside_window` | Until 09:05. The window is 09:05 to 21:00 India time |

A callback is something the customer asked for, so it ignores the daily cap and conversation gap, and an open
escalation does not block it. Doubt about the number or the renewal (`manual_review`, `verify_renewal`) does. A
callback more than 24 hours late is handed to a person instead of dialed.

### Why a call cannot be dialed twice

- A reminder is unique per customer, policy and stage (database constraint), so it cannot be planned twice.
- The database refuses a second queued, dialing or in-progress scheduled call to the same customer, whatever the
  application does (`uq_calls_one_active_scheduled`).
- Work is claimed with `FOR UPDATE SKIP LOCKED`, so two schedulers split the work instead of repeating it.
- Handing a call over twice is harmless: the voice worker claims it once, under a row lock. A failed or uncertain
  hand-over is therefore simply retried (3 tries), while the safety gates are re-checked at the moment of hand-over
  and again when the worker claims it.

### Simulation

`python -m scripts.simulate` runs the real scheduler through a pretend world: calls go unanswered or end in a
voicemail, 1% of workers never pick up and 1% die mid-dial, 3% of hand-overs fail, customers opt out, revoke consent
or renew on their own, and staff close follow-ups after a few days. After every hand-over an **independent** check
(plain queries, not the scheduler's gate code) confirms the call was allowed. It also confirms that no customer ever
had two calls at once and that nobody reachable was forgotten.

500 customers (534 policies) over 35 days, in 30-minute steps: 1,680 passes, 1,530 calls, at most 10 in flight
(the capacity), at most 221 on the busiest day, 35 stuck calls swept, and **no rule broken**.

**What that does and does not show.** The outcomes are drawn from invented odds, so the call volumes mean nothing
about a real campaign. It shows the rules hold under churn and failure. It does not show the thresholds (3 attempts, 3
and 24 hour waits, 3 quiet days) suit your agency; those are defaults to tune. The checker was written by the same
hand as the scheduler.

### Settings

`SCHEDULER_MODE`, `MAX_ATTEMPTS`, `RETRY_BACKOFF_HOURS`, `MAX_CALLS_PER_CUSTOMER_PER_DAY`, `MIN_DAYS_AFTER_CONVERSATION`,
`MAX_CONCURRENT_CALLS`, `MAX_DISPATCH_PER_TICK`, `DISPATCH_TIMEOUT_MINUTES`, `STUCK_IN_PROGRESS_MINUTES`,
`CALLBACK_GRACE_HOURS`, `ESCALATION_ASSIGNEES`. All are in `.env.example` with their defaults.

### Verified here, and not

Verified: the scheduler logic on Postgres 16, including two schedulers racing on one database, the dispatcher's
request shape against a fake LiveKit client (using LiveKit's real request type), the migration round trip, and the
simulation above.
**Not verified:** a live pass. Nothing was handed to a real LiveKit server or SIP trunk, so the worker's claim of a
scheduler-created call, real call timing, and `docker compose` / CI are untested. Run `--dry-run` against real data
first, then a live pass with a one-number `DIAL_ALLOWLIST`.

### Known gaps

- **The scorer must be running.** A completed call with no verdict is waited for, never guessed. If
  `scripts.process_calls` is down, reminders stop advancing, and the pass report says `WAITING FOR THE SCORER`.
- **Open follow-ups block calls.** A person who never closes one stops automated calls to that customer for good.
  That is deliberate (a possible opt-out waits there), but it needs someone watching the queue. Phase 5.
- A customer with several policies gets one reminder per day, so their reminders take turns.
- `renewal_claimed` skips a policy for good until someone reopens it. There is no automatic re-check against the insurer.
- After expiry nothing is automated ("escalation according to agency policy" is yours to define).
- A pass is only as fresh as its interval (60 seconds by default); the calling window is checked, not predicted.
- Callbacks cannot be rescheduled, only cancelled; the customer asks again on the next call.

## Assumptions to check

1. The plan mentions six entities from a blueprint that was not provided. This schema has
   `customers, vehicles, policies, calls, conversation_memory, callbacks`, plus
   `conversation_turns, campaign_events, audit_log`. Compare it with yours.
2. One phone number belongs to one customer. The importer rejects a second name on a number.
3. Unlike ai-voice-agent's `phone.js`, numbers without `+` must be Indian.

## Before going live

- **Never dial seeded data.** The numbers are made up but may be real. They are flagged
  `is_synthetic`; live mode holds them, the voice worker refuses them, and `DIAL_ALLOWLIST` is empty by default.
- `SERVICE_TOKEN` can still grant consent. The voice worker uses the narrower `AGENT_TOKEN`; keep them separate.
- `conversation_memory` has no vector index yet. It is not needed at pilot size.

## Attribution

`app/phone.py` is adapted from ai-voice-agent (MIT). See `THIRD_PARTY_NOTICES.md`.

## Phase 5: agency dashboard

Open `http://localhost:8000/dashboard`, enter the service token and your name. The token stays in that
browser tab only (sessionStorage); the page itself holds no data and every request carries the token.
Your name is sent as `X-Staff-Name` and recorded on every change you make (`staff:<name>` in the audit log).

| Page | What staff do there |
|---|---|
| Dashboard | Calls today, calls needing review, open and unassigned follow-ups, pending callbacks, verdicts for 7 days, the campaign queue |
| Customers | Search, see policies and call history, mark a customer do-not-call |
| Calls | Filter by verdict or "needs review"; open a call for the transcript, verdict, confidence, reason and audit trail; correct the verdict with a required reason |
| Work queue | Escalations and follow-ups (filter by kind or unassigned; assign, open the call, mark done) and pending callbacks (cancel) |

New endpoints behind it (service token): `GET /dashboard/summary`, `POST /calls/{id}/review`, `GET /audit`.

- **Verdict override** records old value, new value, your name and your reason in `audit_log`. It changes the
  record only: it does not re-run post-call actions (use the follow-up and callback controls for those).
  Choosing `do_not_call` also stops all future calls to that customer.
- Everything shown from transcripts, names and notes is rendered as text, never as HTML.
- The page is one file, `app/static/dashboard.html`, with no build step. It refreshes the dashboard and work
  queue every minute while visible. Charts are simple bars; richer charts can wait, as the plan says.
- Staff share one service token. There are no per-user logins yet, so the name is self-declared. Put the
  dashboard behind your VPN or a reverse proxy with real authentication before staff outside your team use it.
- Not tested in a browser or with automated tests (as requested). The endpoints were smoke-checked.
