# CLAUDE.md — Recura

> The open-source decision and compliance layer for failed payments, abandoned checkouts, failed mandates and overdue invoices. It never sends a message and never moves money.
> This file is the single source of truth. Read it fully before writing code. If a decision here conflicts with your instinct, follow this file or raise the conflict explicitly.

---

## 0. Mission

Recura is open-source software (Apache-2.0) that payment teams run on their own failures.
It explains a failure, advises the next step and when to take it, checks each retry and
customer contact a sender submits against a contract that no model can change (its
regulatory rules dated and cited), and measures what recovery added against a randomised
control group. It never sends a message and never moves money: the sender acts, and
Recura decides whether it may and keeps the record.

**The differentiator is not the idea — it is the evidence.** Most recovery tools report
what they touched. Recura reports what it recovered against a randomised control group,
names the rule behind every policy block and the arithmetic behind every skip, and says
where it breaks.

### Where it sits (added 2026-12-01)

Gateways are shipping their own recovery agents (Cashfree Relay, reported live from
31 August 2026; Razorpay Agent Studio, in early access), with review-first approval for
those agents. One more agent adds little: on the synthetic benchmark the ablation (§8)
measures the language model's lift at 0.03pp, which `RESULTS.md` treats as noise. What no
single sender can be is a neutral check across every sender, per customer, with an
independent holdout. That is the role, and staying out of execution keeps it neutral.

### The benchmarks that matter

> Anyone clones this repo and reproduces the headline number in under 10 minutes, with no API key.

> Once the package ships (`docs/ROADMAP.md`): anyone installs it and gets a first verdict on
> a failure in under 2 minutes on Linux, macOS or Windows, timed in CI.

If a change does not serve these, or the next item in `docs/ROADMAP.md`, deprioritise it.

---

## 1. What Recura is

**Recura treats revenue recovery as a sequential decision problem under budget constraints, not a workflow.**

A workflow executes steps. Recura chooses actions. For every rupee at risk, at every point in time, it answers five questions and then loops:

1. **Triage** — is this recoverable at all?
2. **Diagnose** — what actually went wrong (per Razorpay's `source`/`step`/`reason` taxonomy)?
3. **Decide** — which action maximises expected value, net of cost?
4. **Govern** — am I permitted to do it?
5. **Learn** — did it work, and what does that change?

A recovery episode is typically 1–5 decisions across several days, with re-observation between each.

### Governing principle

> **The LLM proposes, the math decides, the policy gate vetoes.**

- LLM: root-cause synthesis across heterogeneous signals; drafting customer-facing copy.
- Math: expected-value arithmetic, propensity estimates, scheduling.
- Policy gate: deterministic, outside the model's context, non-negotiable.

The LLM never sees `policy.yaml` and cannot modify it. No prompt injection can unlock a money action.

Nor may a model supply the facts a verdict rests on. On `POST /policy/check` today, every
`CustomerState` field except contact history comes from the caller alone: consent, opt-out,
attempt counts, the pre-debit notice time, the paid / disputed / late-authorised /
broken-promise flags, and the merchant's daily action, spend and escalation counters.
Until a field has a record, nothing built for a model (an MCP tool, a plugin skill, a CLI
command an agent is told to run) accepts it, and a rule that needs it answers "cannot
check", never "allowed".

---

## 2. Hard constraints

| Constraint | Value |
|---|---|
| Language | Python 3.11+ |
| Agent framework | **None.** Hand-rolled loop. This is a deliberate, defensible choice. |
| LLM | **Provider-agnostic** (`decide/providers.py`): Anthropic, Gemini (free tier), or none. Pinned model per provider. **`temperature` CORRECTED 2026-08-26** — removed on current Claude models (400 if sent); Gemini still supports it. Determinism comes from content-addressed fixture caching. Bring your own key to regenerate fixtures; **no key needed to reproduce results.** |
| Real money | Never. The only gateway calls are `make tier1`'s test-mode (`rzp_test_`) requests (auth, downtimes, optionally one test order); a live key is refused at construction. |
| Real messages | Never sent, by design and for good (decided 2026-12-01). Recura decides, checks and records; the sender acts. Simulated and logged in the benchmark. |
| Real PII | Never in the repo, fixtures or benchmark: synthetic customers only. A deployment (shadow mode, the contract check) processes its operator's own data locally, and nothing leaves it. |
| Offensive capability | None. Defense/recovery only. |
| Wall-clock in logic | Forbidden. Injected clock only. |
| Timezone | Asia/Kolkata for all policy windows |
| Currency | Integer paise internally. Rupees only at display. |

---

## 3. Architecture

```
                 payment.failed   checkout dropped   mandate failed   invoice overdue
                        │                │                 │                │
                        └────────────────┴────────┬────────┴────────────────┘
                                                  ▼
                                      ingest/  → RiskEvent (normalised)
                                                  │
                                    ┌─────────────┴─────────────┐
                                    ▼                           ▼
                          TREATMENT ARM (80%)            HOLDOUT ARM (20%)
                                    │                     no action, observed
                                    ▼                           │
                        taxonomy/  → FailureClass                │
                                    ▼                           │
                        decide/    → Decision (typed)            │
                                    ▼                           │
                        policy/    → PolicyVerdict               │
                                    ▼                           │
                        act/       → ActionResult                │
                                    │                           │
                                    └─────────────┬─────────────┘
                                                  ▼
                                    ledger/  append-only, every decision + reason
                                                  ▼
                                    eval/    incremental recovery = T − C
```

### Module responsibilities

| Module | Owns | Must not |
|---|---|---|
| `ingest/` | Webhook receipt, signature verification, normalisation to `RiskEvent` | Make decisions |
| `taxonomy/` | Map Razorpay error object → `FailureClass` | Choose actions |
| `decide/` | Root cause, candidate actions, EV computation, `Decision` | Execute anything |
| `policy/` | Evaluate `policy.yaml`, return pass/block + reason | Contain business logic beyond the YAML |
| `act/` | Simulate a permitted `Decision` for the benchmark (`SimulatedProvider`), render registered templates, and record the `ActionResult` | Decide, bypass policy, send a message, or move money |
| `ledger/` | Append-only record of everything | Be mutable. Ever. |
| `eval/` | Cohort generation, batch runs, metrics, ablations | Be touched after freeze (see §9) |

---

## 4. Domain model

All models are Pydantic. Define in `src/models.py`.

```python
class FailureClass(StrEnum):
    TRANSIENT_INFRA    # bank/gateway/network downtime → retry soon
    FUNDS              # insufficient balance → retry aligned to replenishment
    AUTH_ABANDON       # OTP timeout, 3DS drop, window closed → re-engage fast
    INSTRUMENT_INVALID # expired card, revoked mandate → method switch required
    RISK_DECLINE       # issuer risk decline → do NOT retry, inform/escalate
    LIMIT_EXCEEDED     # per-txn or daily limit → retry next cycle or lower amount
    UNKNOWN            # conservative handling

class ActionType(StrEnum):
    NO_ACTION
    RETRY_NOW
    RETRY_SCHEDULED    # carries scheduled_at
    SWITCH_METHOD      # carries suggested_rail
    NUDGE              # carries channel, template_id, language, scheduled_at
    ESCALATE_HUMAN     # carries escalation_reason

class RiskEvent:
    event_id: str
    merchant_id: str
    customer_id: str
    source_type: Literal["payment","checkout","mandate","invoice"]
    amount_paise: int
    currency: str
    observed_at: datetime
    razorpay_error: ErrorObject | None   # code, description, source, step, reason, metadata
    method: str | None                   # card, upi, netbanking, wallet, emandate
    bank: str | None
    attempt_number: int
    customer_history: CustomerHistory    # observable only — see §9
    merchant_context: MerchantContext

class Decision:
    event_id: str
    failure_class: FailureClass
    root_cause: str                      # LLM-authored, <=200 chars
    action: ActionType
    params: dict
    expected_value_paise: int
    p_recover: float
    confidence: float
    rationale: str                       # why THIS over the runners-up
    considered: list[CandidateEV]        # every option with its EV — always logged
    decided_at: datetime

class PolicyVerdict:
    allowed: bool
    rules_evaluated: list[str]
    rules_blocked: list[BlockedRule]     # rule_id + human-readable reason
    modified_params: dict | None         # e.g. quiet hours shifted scheduled_at

class LedgerEntry:
    entry_id, event_id, arm ("treatment"|"holdout"), sequence_number,
    observed_state, decision, policy_verdict, action_result,
    cost_paise, recovered_paise, clock_time, wall_time
```

**Added 2026-08-26 — `Recoverability` (triage dimension, orthogonal to `FailureClass`):**
`CUSTOMER_RECOVERABLE` / `MERCHANT_CONFIG` / `TERMINAL`. Razorpay's published reason list mixes
genuine customer-side failures with merchant integration bugs (`invalid_order_id`,
`live_mode_not_enabled`); 31 of 115 reasons are the latter. Nudging a customer because the
merchant sent a malformed request would be indefensible, so triage (§1 step 1) is modelled
separately from diagnosis. `order_already_paid` is the sole `TERMINAL` reason — it is how late
authorisation surfaces on a retry.

`considered` is not optional. Logging the runner-up EVs is how anyone can verify the decision was reasoned rather than hardcoded.

---

## 5. The decision model

The intellectual spine of the project. In `decide/ev.py`:

```
EV(action) = p_recover(action, context) × amount_paise × margin
           − direct_cost(action)
           − attention_cost(customer, action)

chosen = argmax EV over candidates
if max(EV) < 0 → NO_ACTION
```

**`NO_ACTION` is a derived decision, not a special case.** When asked why Recura skipped a transaction, the answer is arithmetic in the ledger, not "there's a rule."

### Propensity estimation

`p_recover` comes from a Beta posterior per `(failure_class × action_type)` cell, updated from observed outcomes, sampled via **Thompson sampling** to balance exploration and exploitation. Context adjusts the sampled value through a small set of documented multipliers (attempt number, hour-of-day match to customer's historical success window, active downtime signal, recent contact fatigue).

Keep the multipliers in one file with a comment justifying each. Every one of them will be questioned.

### Action space is `(type, time, channel)`

**Timing is a first-class decision dimension.** It is the highest-leverage variable in payment recovery and almost nobody models it. `RETRY_SCHEDULED` at the right hour beats five messages at the wrong one. Timing inputs: bank downtime windows (Razorpay Downtime API), the customer's historical successful-payment hour, salary-cycle proximity for `FUNDS`, and mandate cycle position.

### Cost model

Direct costs per channel in `config/costs.yaml` (SMS, WhatsApp, voice, email, retry attempt). `attention_cost` rises superlinearly with recent contact count — this is what makes the agent stop.

---

## 6. Policy engine

`policy.yaml` is a contract a merchant could read. The engine is a deterministic evaluator; **no LLM involvement**.

Rules to implement:

```yaml
contact:
  max_per_customer_per_7d: 3
  min_hours_between: 24
  quiet_hours: { start: "19:00", end: "09:00", tz: "Asia/Kolkata" }  # VERIFIED 2026-08-26: see below
  require_consent: [sms, whatsapp, voice]

retry:
  max_attempts_per_episode: 3
  max_attempts_per_mandate_cycle: 2
  pre_debit_notification_hours: 24        # VERIFIED 2026-08-26: RBI E-Mandate Framework 2026
  forbidden_for_classes: [RISK_DECLINE, INSTRUMENT_INVALID]

episode:
  max_days: 21
  stop_on_payment: true
  stop_on_opt_out: true
  stop_on_dispute: true

merchant:
  daily_action_budget: 500
  daily_spend_cap_paise: 500000

escalation:
  to_human_above_paise: 5000000
  after_broken_promise_to_pay: true
```

Every rule returns pass/block **with a human-readable reason**. Blocked actions are written to the ledger — **a blocked action is evidence, not an error.** The count of refusals is a headline metric.

### Verified 2026-08-26

Three findings from grounding the rules in real regulation (full citations in `eval/CALIBRATION.md`):

1. **Contact window tightened to 09:00–19:00 IST.** TRAI's TCCCPR allows 09:00–21:00 for
   promotional messaging, but RBI's Fair Practices Code direction on recovery agents limits
   borrower contact to 08:00–19:00 across *all* channels. A recovery nudge is causally a
   collections contact, so the stricter evening bound governs. The draft value of 21:00 above
   was two hours non-compliant and has been corrected.
2. **`pre_debit_notification_hours: 24` confirmed — but under new law.** RBI's *Digital Payments
   — E-Mandate Framework, 2026* (issued 21 April 2026) consolidates and **replaces** all earlier
   e-mandate circulars. Cite the 2026 framework; the 2019/2021 circulars are superseded.
   Post-debit confirmation is also mandatory. AFA exemption: ₹15,000 general, ₹1,00,000 for
   insurance / mutual funds / credit-card bills.
3. **Registered templates constrain the LLM.** DLT template registration means generated copy
   cannot be free-form. The LLM selects and fills a registered template; it never authors an
   unbounded SMS. Mixing promotional content into a transactional message reclassifies it.

### Checked again 2026-12-01

Three rules the contract does not yet encode, plus one correction. Each rule is a
`docs/ROADMAP.md` item; when it lands it must not move `make eval`, because the benchmark
keeps today's contract.

4. **RBI recovery directions, 2026.** Commercial banks: RBI/2026-27/223; NBFCs:
   RBI/2026-27/230; the same package covers SFBs, UCBs, RRBs, HFCs and others under their
   own numbers (press release 2026-2027/827). Issued 6 August 2026, in force **1 January
   2027**. Contact only 08:00–19:00 (paras 454Y(4) / 100Y(4)); calling or messaging
   excessively or outside those hours is a harsh practice (454Z(4) / 100Z(4)); the time and
   number of calls are documented and call content recorded, kept six months
   (454P / 100P); for NBFCs, written communication needs the lender's prior approval
   (100Y(8)). The duty binds the lender and is worded for an "employee / recovery agent":
   whether an automated nudge is covered is not settled, so never claim it is. Our
   09:00–19:00 sits inside. Read 2026-12-26: until 31 December 2026 the text in force is
   the Responsible Business Conduct Directions, 2025 (RBI/2025-26/170), para 445 (no
   calls before 8 a.m. or after 7 p.m.), which repealed the 2022 circular (para 464); the
   2026 amendment deletes para 445 from 1 January 2027 (its para 4(2)). `policy.yaml`
   cites both, the earlier one under `before_effective`.
5. **NPCI UPI Consolidated Circular v1.0 (18 September 2026).** AutoPay: at most one attempt
   and three retries per mandate per sequence number, executed outside peak hours, which the
   circular is read to define as 10:00–13:00 and 17:00–21:30. Press reports date the same
   limits to an NPCI circular of 21 May 2025, live since 1 August 2025; cite both once the
   original is read, and re-transcribe the clause verbatim before encoding it. As read, it
   binds the initiating PSP rather than the merchant, so the rule defers or explains rather
   than blames. `retry.max_attempts_per_mandate_cycle: 2` already sits inside 1 + 3; only
   the peak-hour rule is missing.
6. **TRAI TCCCPR, Second Amendment (12 February 2025)**, Schedule-I (g): a sender may seek
   consent again only 90 days after an opt-out. Seen via TRAI's 2026 press release; read the
   amendment's own text before encoding it.
7. **Correction to finding 1.** The TRAI 09:00–21:00 promotional window was not found on a
   TRAI page on 2026-12-01, only in vendor docs. The 19:00 bound rests on RBI alone; do not
   cite TRAI for it until the clause is transcribed. "All channels" above is wider than the
   2026 text, which names calling and messaging.

### Regulatory grounding — verify before hardcoding

Ground quiet hours, consent, and pre-debit notification in the real Indian rules: RBI's pre-debit notification requirement for e-mandates, TRAI's commercial-messaging restrictions and registered templates, and fair-practice limits on collections contact. **Cite the source in a comment next to each rule with the date checked.** These regulations move; a citation turns a potential gotcha into evidence of rigour.

---

## 7. Razorpay integration

### Use their error taxonomy as our ground truth

Razorpay's error object carries `code`, `description`, `source`, `step`, `reason`, `metadata`, and their docs are explicit that the purpose is to let merchants build their own remedial logic. **Our `FailureClass` mapping must be driven by their real `reason` values — do not invent categories.** Pull the published error-reasons list from their docs and commit it as `data/razorpay_error_reasons.csv`. The mapping table lives in `taxonomy/mapping.py` with one row per real reason.

This is the single highest-leverage integration decision. It is what makes the repo droppable into their world.

### Webhooks

Consume `payment.failed`, `payment.authorized`, `subscription.halted`, `subscription.charged`, `order.paid`, `invoice.*`.

- Verify HMAC-SHA256 over the **raw request body**, before parsing. Re-serialising breaks the signature.
- Public URL required — localhost is rejected, ports 80/443 only.
- **CORRECTED 2026-08-26: do NOT use ngrok.** Razorpay blacklists `ngrok.io` along with
  `webhook.site`, `requestbin.com`, `beeceptor.com`, `hookbin.com`, `mockbin.org`,
  `loca.lt` and several pentest collaborator domains. Their documented recommendation
  for local development is **zrok**. Test-mode webhook setup prompts for OTP `754081`.
- **Idempotency key is the `x-razorpay-event-id` header** — Razorpay documents it as
  unique per event and as the intended dedupe key. Do not invent our own.
- **Webhook order is NOT guaranteed.** Razorpay states `payment.authorized` then
  `payment.captured` "may not be followed at all times". Ingest classifies every payload
  on its own merits and never assumes ordering.
- If the webhook secret is rotated, old retries must still be verified with the OLD secret.
- Handle **late authorisation**: `payment.authorized` can arrive after an apparent failure. Handling this edge case is a differentiator; treat it as a stop condition.
- Idempotency keys on every write. Webhooks can be redelivered.

### Downtime API

Poll or subscribe to Razorpay's payment downtime signals and feed them into the timing decision. An agent that says *"don't retry — this bank is degraded, wait 20 minutes"* is using a Razorpay-native capability few integrations use. Cheap to add, highly visible.

### Adapter boundary

One `PaymentProvider` protocol, one `RazorpayProvider` implementation, one `SimulatedProvider` for eval. The decision core must be fully testable with zero network. `RazorpayProvider` exists for `make tier1` only; its retry, switch and nudge methods stay unimplemented for good (§2).

### Test-mode gotchas

- Test mode is free, no KYC. Keys start `rzp_test_`. Secret shown once.
- Subscriptions may need enabling on the account — **check before relying on them**, and raise support if off.
- Disputes cannot be created in test mode. Do not build a chargeback scenario.
- Rate limits return HTTP 429. **Never push the benchmark cohort at the live test API** — that is what `SimulatedProvider` is for. Test mode proves the plumbing; the simulator produces the statistics.

---

## 8. Evaluation — the evidence

This is the most important module in the repo. Build it before the UI.

### Three-tier validation ladder

1. **Tier 1 — real API, small N.** Handful of live test-mode transactions proving the plumbing is authentic. Screenshot-able.
2. **Tier 2 — synthetic cohort at scale.** 10,000 events, 80/20 treatment/holdout, seeded.
   (Raised from 2,000 on 2026-08-26 after an a-priori power calculation — 2,000 gave a
   95% CI containing zero. See the POST-FREEZE CHANGE LOG in `eval/generate_cohort.py`.) This produces the headline numbers.
3. **Tier 3 — sensitivity sweep.** Same eval across 5 generator parameterisations (pessimistic/optimistic baseline recovery, different failure mixes). Report the envelope.

### Required metrics

| Metric | Treatment | Holdout |
|---|---|---|
| Events | 8,058 | 1,942 |
| Recovery rate | — | — |
| Recovered (₹) | — | — |
| **Incremental recovered (₹)** | **headline** | — |
| Intervention cost (₹) | — | ₹0 |
| Net incremental (₹) | — | — |
| Cost per recovery (₹) | — | — |
| Contacts per customer | — | 0 |
| Actions blocked by policy | — | — |
| Escalated to human | — | — |
| Refused (EV < 0) | — | — |

### Ablation study — highest-value single item

Deliberately cripple the agent and show metrics degrade. Run all four:

1. Random intervention chooser → lift should collapse
2. No taxonomy (all failures treated identically) → lift drops
3. No policy gate → more actions, worse cost-per-recovery
4. **LLM removed, rules only** → shows what the LLM actually contributes

**Publish result 4 honestly even if unflattering.** If the LLM only adds 12% over rules, say 12%. Most AI tools imply the LLM does all the work. Measuring it and reporting an uncomfortable number is what makes the *other* numbers believable.

### Determinism requirement

`make eval` run twice must produce byte-identical metrics. Seeded generator, pinned model, and **every LLM response cached to `fixtures/`** under a content-addressed key. Temperature 0 is not available (and was never a real guarantee — server-side batching makes identical requests diverge). The committed fixture set is the guarantee, and it also means `make eval` needs **no API key at all**, which is what makes the 10-minute clone-and-reproduce benchmark achievable.

---

## 9. Credibility invariants — never violate

The single biggest risk to this project is **fooling ourselves with our own synthetic data.** Anyone evaluating the numbers will look for circularity first. These rules are non-negotiable:

1. **Hidden latents.** Each synthetic event carries a latent recovery propensity. The agent sees only observables: error object, amount, customer's *past outcome history*, hour, bank, method. It must never read a latent field.
2. **Non-zero baseline.** Some customers recover with no intervention. Without this the holdout is 0% and the comparison is meaningless.
3. **Freeze the generator.** `eval/generate_cohort.py` is frozen: do not modify it while tuning the agent. Any post-freeze change must be a separate commit with a stated reason.
4. **Calibrate, don't invent.** Every generator parameter (failure mix, baseline recovery rates, amount distributions) cites a published source in `eval/CALIBRATION.md` — RBI/NPCI payment statistics, Razorpay's own published error and downtime material, industry dunning benchmarks.
5. **No peeking.** Never tune the agent by inspecting latent variables.
6. **Report failures.** `RESULTS.md` must contain a "Where this breaks" section with at least five honest failure cases.

---

## 10. Repo structure

```
recura/
├── CLAUDE.md               ← this file
├── README.md               ← metrics table FIRST, then 3-command quickstart
├── RESULTS.md              ← full eval output + "Where this breaks"
├── ARCHITECTURE.md         ← diagram, data flow, failure modes
├── policy.yaml
├── Makefile                ← seed | run | eval | ablate | sweep | replay
├── Dockerfile              ← the gate service image (Dockerfile.bench reproduces the benchmark)
├── docs/adr/               ← 0001-no-agent-framework.md, 0002-ev-over-rules.md, ...
├── data/razorpay_error_reasons.csv
├── config/costs.yaml
├── src/
│   ├── models.py
│   ├── clock.py            ← injected virtual clock; no datetime.now() anywhere else
│   ├── ingest/
│   ├── taxonomy/
│   ├── decide/  (llm.py, ev.py, bandit.py, prompts/)
│   ├── policy/
│   ├── act/     (simulated executors, templates, test-mode adapter)
│   ├── ledger/
│   └── api/     (FastAPI, /health, structured JSON logs)
├── eval/
│   ├── generate_cohort.py  ← FROZEN
│   ├── CALIBRATION.md
│   ├── run_batch.py
│   ├── metrics.py
│   ├── ablate.py
│   ├── sweep.py
│   └── replay.py           ← policy-diff harness
├── fixtures/               ← cached LLM responses
├── console/                ← minimal: ledger view + metrics, nothing else.
└── tests/
```

Storage: SQLAlchemy over SQLite locally. **No Postgres-specific SQL** — Razorpay runs MySQL and the schema should port.

---

## 11. How work proceeds

The plan lives in `docs/ROADMAP.md`, in order: trust fixes and the contact audit; then the
current rules, an installable package, and reach from agents (MCP server, plugin); then
what users ask for. Real execution is not on it (§2). Each step
ships as its own branch and PR, with tests, and leaves `make eval` byte-identical. A
change that would move a benchmark number is a separate, stated decision, never a side
effect.

---

## 12. Anti-goals

Things that feel like progress and are not:

- ❌ **Any agent framework** (LangChain, CrewAI, LangGraph). We need deterministic replay and a policy gate the model cannot reach. Hand-rolled loop, ~200 lines, walkable line by line.
- ❌ **A beautiful dashboard.** A polished UI on an unmeasured system is the failure mode this project exists to avoid. Ugly and instrumented beats polished and unproven.
- ❌ **Breadth over depth.** One failure class done rigorously beats seven done shallowly. Do not add a use case without a measured number for it.
- ❌ **A retry bot.** Razorpay already ships smart retries and dunning. We are the decision layer *above* them, not a reimplementation.
- ❌ **`datetime.now()`** anywhere outside `clock.py`.
- ❌ **Floats for money.** Integer paise only.
- ❌ **Sending anything real, or moving money.** Not now and not later: the sender acts; Recura decides whether it may and keeps the record.
- ❌ **Leading with "AI agent".** On the synthetic benchmark the model's measured lift is 0.03pp, which `RESULTS.md` treats as noise. Lead with the rules, the evidence and the tool.
- ❌ **A hosted service that holds customer data, or any telemetry.**
- ❌ **Any rule, verdict or breach check behind a licence.**
- ❌ **One giant commit.** One reviewable change per commit.

---

## 13. Definition of done

Per component:

- **Ingest** — a real test-mode `payment.failed` webhook produces a valid `RiskEvent`, signature verified, replay-safe.
- **Taxonomy** — every reason in `razorpay_error_reasons.csv` maps to a `FailureClass`; unmapped reasons fall to `UNKNOWN` and are counted.
- **Decide** — emits a valid typed `Decision` with `considered` populated; invalid LLM output falls back to rules and is logged as a handled failure.
- **Policy** — every rule in `policy.yaml` has a test proving it blocks; blocks appear in the ledger with reasons.
- **Ledger** — append-only enforced at the DB layer on every database the README names, each tested in CI; every action traceable to its reason.
- **Gate** — no code path reachable from the CLI, HTTP API or MCP server sends, retries, switches or captures anything; a test proves it.
- **Eval** — `make eval` twice → identical output. Metrics table matches README.

Project done when: `git clone && make eval` reproduces the README headline number in under 10 minutes on a clean machine, and, once the package ships, install to first verdict takes under 2 minutes on Linux, macOS and Windows in CI.

---

## 14. Recura in one paragraph

> *"Recura is the open-source decision and compliance layer for failed payments. It explains the published failure codes transcribed from eight gateways, prices every next step including doing nothing, checks each retry and customer contact a sender submits against a contract no model can change, its regulatory rules dated and cited, and reports what recovery added against a randomised control group. It never sends a message or moves money."*

Every clause is pointable-to in the repo. Keep it that way: a claim the code cannot show
does not go in the README.

---

## 15. Beyond the benchmark (added 2026-11-16)

The repo is the base for taking Recura to real merchants, and these were added for
that. None of them may change a
benchmark number: `make eval` output must stay byte-identical.

- **`Agent.preview()`** — the first decision for an event plus the contract's verdict,
  through the same `_decide` and `_govern` as `run_episode`. Used by `make import`,
  `make audit` and shadow mode. Previews use `Agent.for_preview()`: posterior means, no
  network, and capped priors from `config/benchmark_priors.json` (`make priors`). The
  benchmark still starts from Beta(1, 1).
- **PSP profiles** — `config/psp/<name>.yaml` maps a gateway's export onto the importer's
  columns and its codes onto Razorpay reasons. A profile may never translate to a reason
  `taxonomy/mapping.py` does not map, and code lists are transcribed from the gateway's
  published docs with the date, never recalled. See `docs/PSP_PROFILES.md`.
- **Shadow mode** — `src/shadow.py`. `RECURA_SHADOW_DB` makes the webhook receiver decide
  and log under `arm="shadow"` with `executed=false`. Insert-only. Reading it back needs
  `RECURA_API_KEY`.
- **Arm assignment** — `src/assignment.py`. A salted hash of the customer id, stored on
  arrival. Never assign by event, never from random state, and never rewrite a stored arm.
  The default salt is public. Anything that holds out a third party's customers must use a
  secret per-deployment salt, set before the first arm is stored; arms stored under the
  public salt are never reused for a holdout. Set it in `RECURA_ASSIGNMENT_SALT`; each
  arm stores the salt's version, never the salt, and a shadow database refuses to start
  under a salt other than the one its arms were stored with.
- **Contract check** — `POST /policy/check` (`src/policy/check.py`) puts another system's
  proposed action to `evaluate()` and logs it. No model on this path, ever. Contact
  history is the stricter of the caller's report and the confirmed-contact record
  (`POST /policy/contacts`); never let a caller's figure loosen an answer.
- **Append-only means triggers.** Any table described as insert-only gets
  `make_append_only()` from `src/ledger/store.py`, and a test that UPDATE and DELETE fail.

`business/` is gitignored and holds private commercial material. The repo is public:
never commit anything from it, and never put pricing, outreach or plans under `docs/`.

---

## 16. Public contracts (added 2026-12-01)

What anyone building on Recura can rely on. The HTTP API exists today; the CLI and the MCP
server hold to these from the day they ship. Where today's code falls short, the bullet
says so and the gap is a `docs/ROADMAP.md` item.

- **v0.x interfaces are unstable until 1.0.** From v0.2.0 each one says so: CLI `--help`,
  the OpenAPI description, and the MCP server's instructions.
- **A verdict depends only on the proposal, the record, the time it is asked, and the
  versioned files it names** (the contract, the taxonomy, the cost and market files):
  never on a licence, a flag, or who is asking. The ablation switches on `Agent`
  (`use_policy=False` among them) are for `eval/` only.
- **A caller's report may only tighten what the record says, never loosen it.** Today the
  record covers contact history only (§1). The record changes only by appending: a consent
  given after an opt-out is a new row, and the contract decides whether it counts.
- **No MCP tool or plugin skill accepts customer-state facts or returns the contract
  itself.** It submits a proposal and gets back a verdict whose reasons name the rule. A
  rule whose facts have no record answers "cannot check". The HTTP API and CLI accept
  caller-reported state from senders, bounded by the bullet above.
- **No telemetry, no phone-home.** A deployment makes no outbound call its operator did not
  configure, and Recura sends no customer data off the machine.
