# Roadmap

What exists, what does not, and what comes next. Dated 2026-11-16, rewritten 2026-12-01
around the RBI recovery directions that take effect on 1 January 2027.

## Direction

Gateways are shipping their own recovery agents, with review-first approval for those
agents. What no single sender can be is a neutral layer beside every sender. That is what
Recura is for:

- **Explain** a failure: the published codes transcribed from eight gateways (gaps are
  listed in [`GATEWAYS.md`](GATEWAYS.md)), mapped to what went wrong and whether the
  customer can fix it at all.
- **Advise** the next step and when to take it, priced in money, with "do nothing" as a
  real option. Timing is likely to matter most on UPI AutoPay and eNACH, where gateway
  retry schedules are fixed or absent; the benchmark does not yet measure that.
- **Check** each retry and customer contact a sender submits against a contract no model
  can change, its regulatory rules dated and cited, and **audit** the contacts already made
  from the sender's own logs.
- **Measure** what any recovery system added, against a randomised holdout.

It never sends a message and never moves money. The sender acts; Recura decides whether it
may, and keeps the record. Staying out of execution is also what keeps it neutral, and
neutrality is the reason it exists.

## What is built

| Capability | Entry point | State |
|---|---|---|
| Decision loop: triage, diagnose, decide, govern, learn | `src/agent.py` | Measured on a synthetic cohort only |
| Policy contract, 24 rules, outside the model's reach | `policy.yaml`, `src/policy/` | Every rule has a test proving it blocks and a provenance entry; the benchmark runs a frozen 20-rule copy |
| Operator records | `POST /records/*`, `src/policy/records.py` | Consent, opt-out, debit attempts, pre-debit notices, and payments, disputes, late authorisations and promises to pay on an episode; the stricter of record and caller wins |
| `recura` command and package | `pip install recura` (PyPI, v0.2.0), `src/cli.py` | `classify`, `check`, `rules status`, `audit`, `serve` (`read-reply` on main, after 0.2.0); CI installs the wheel on three OSes; released by trusted publishing |
| Customer reply reader | `recura read-reply`, `src/replies.py` | Reads one SMS or WhatsApp reply and proposes opt-out and promise-to-pay records, or flags it for review; rules only (English keywords, negations flagged), no model call; records and sends nothing |
| Sender holdout and lift report | `RECURA_HOLDOUT_FRACTION`, `recura lift`, `src/holdout.py`, `src/lift.py` | Opt-in; needs a private salt and the record. Turns an allowed recovery action for a held-out customer into "held out", never a refusal into an allowance, and never touches a consent request. Lift is the paid rate of each customer's first episode by arm, with a bootstrap interval; already-paid and running episodes left out, contamination counted, no pooled figure across a changed split. No real sender has run it yet |
| Advisory MCP server | `recura mcp`, `src/mcp_server.py` | Takes proposals only; unknown facts answer `cannot_check`. Registry metadata ready; the listing waits on the owner's registry sign-in |
| Claude Code plugin | `/plugin install recura --marketplace Ojasvi-Poonia/Recura`, `plugins/recura/` | The MCP server with `decode-payment-failure` and `check-before-contact` skills; `claude plugin validate --strict` in CI. Starts `recura[mcp]==0.2.0` from PyPI |
| Tamper-evident receipts | `recura receipts sign`, `recura verify` | Contract-check and shadow-ledger rows covered by per-customer (or episode/event) hash chains and Ed25519-signed roots |
| Append-only ledger | `src/ledger/` | Database triggers on SQLite, PostgreSQL 16 and MySQL 8; a failed install stops start-up. CI refuses UPDATE/DELETE on operator-record tables on PostgreSQL and MySQL; no missing-privilege test yet |
| Benchmark with holdout, A/A, placebo, ablations, sweep, replay | `make eval` and friends | Byte-identical across runs |
| Power table for real holdouts | `make power-table`, [`docs/POWER.md`](POWER.md) | Customers per arm and failed payments needed per baseline, lift and holdout share; failures per customer and their spread from the synthetic cohort, ICC assumed at 0.05 until a pilot measures it |
| Bring-your-own-data import and audit report | `make import`, `make audit` | Eight gateway profiles; export mapping is partial for Braintree and Juspay (see `GATEWAYS.md`) |
| Shadow mode with a measured unaided baseline | `make serve SHADOW=1` | Single tenant, SQLite |
| Shadow episodes that run their course in real time | `ShadowRecorder.tick()`, `make shadow-tick` | Follow-ups scheduled on the loop's spacing, replayable on a virtual clock |
| Shadow ledger lookup by event id | `GET /shadow/episodes/{event_id}`, `make shadow-episode ID=pay_1` | Opening failure, decision history with EVs and policy reasons, outcome and next look |
| Arm assignment on arrival, and an A/A check on live traffic | `src/assignment.py`, `make shadow-report` | Both arms untreated; no live test yet |
| Contract check served alone | `recura serve --gate-only`, `make serve-gate`, `src/api/gate.py` | Check, contacts, holds and records without the agent, model providers or shadow mode; an import-graph test and a fresh-process test keep it that way |
| Gate service image | `Dockerfile`, `compose.yaml`, `docs/openapi-gate.json` | Non-root, health-checked, built from the wheel; compose adds PostgreSQL 16. The benchmark image is `Dockerfile.bench`. Both build contexts come from an allowlist `.dockerignore`, checked by a test |
| Contract check for other systems | `POST /policy/check` | Counts contacts from its own record and the caller's, whichever is stricter; PostgreSQL 16 and MySQL 8 serialize each customer's checks across workers |
| Contact record, judged against the contract | `POST /policy/contacts`, `make contact-export` | Single tenant; an allowed check holds the slot in one server process; `POST /policy/holds/{check_id}/release` gives it back early |
| Sender contact-log audit | `make contact-audit`, `recura contact-audit` | Offline HTML and breach CSV; local HMAC pseudonyms; evaluates the live contract. Database comparison requires gate customer ids stored as the same pseudonyms |
| Counts in the docs checked against the files | `make counts`, `eval/doc_counts.py` | Rule, code-row and fixture counts; a test fails on any stale figure, and the test count is no longer quoted |
| Simulated sends labelled, salt from configuration | `make eval`, `RECURA_ASSIGNMENT_SALT` | The eval prints "Messages sent (simulated)"; `make serve SHADOW=1` warns when the salt is the public default |
| UPI Reserve Pay debits checked against their block | `retry.upi_reserve_pay.debit_within_block`, `reserve_pay` on `POST /policy/check`, `recura check --reserve-*`, MCP `check_action` | NPCI circular section 16, quoted; revoked, expired, exhausted and over-block debits refused. The block is the caller's word, so it only adds refusals: AutoPay limits still apply until a record says which mandates are Reserve Pay. A pass for a scheduled debit is provisional. The circular states no amount or validity cap, so none is encoded |
| Razorpay test-mode integration | `make tier1` | Verified against the live test API |
| Gateways: Razorpay, Stripe, Cashfree, PhonePe, Juspay, Adyen, Braintree, Checkout.com | `/webhooks/{gateway}`, `config/psp/` | Every transcribed code translated, by test; Razorpay, Stripe and Cashfree post directly; only INR decided on |

## What is not

Stated plainly, because each one changes what the benchmark number means or who can use
the code.

- **No real-world result.** Every lift figure in the README comes from a simulator.
- **No published image.** `pip install recura` gives the command, but the service image is
  built from source (`Dockerfile`).
- **Four facts can be proven but not ruled out.** A recorded payment, dispute, late
  authorisation or broken promise to pay refuses what its rule covers (a broken promise
  still allows escalating to a person); with no record, the
  caller's word stands, and `recura check` and the MCP server answer "cannot check".
  Answering "allowed" would need the operator to say its payment and dispute feeds are
  complete. Everything else is the stricter of the operator's records and the caller's
  report (`docs/DATA_HANDLING.md`).
- **Three India rules are new and partly transcribed.** NPCI's UPI AutoPay limits, TRAI's
  90-day re-consent bar and the RBI 2026 contact-window citation are in `policy.yaml`
  with verbatim quotes. Consent, template and opt-out rules still cite TRAI without a
  transcribed clause (`verified: false`), and whether RBI's directions reach an
  automated nudge is unsettled.
- **Single tenant.** One contract, one cost file, one set of posteriors.
- **Shadow mode does not learn**, and it joins subscription failures to later charges only
  when both payloads carry the subscription id.
- **One verified market.** India. `config/markets.yaml` is built for more, and ships none
  that has not been checked against primary regulation.

## Next, in order

Each item is one or a few PRs and leaves `make eval` byte-identical unless it says
otherwise.

### Now: trust fixes and the contact audit

Done: the counts the docs quote are checked by `make counts`, simulated sends are labelled
as simulated, and the assignment salt is read from configuration (see the built table).

### Next: current rules, installable, reachable from agents

Pinned rule packs, the India rules, operator records, the package and command, and the
advisory MCP server landed on 2026-12-21; step-by-step status and what remains of each is
in [`docs/plans/pilot-readiness.md`](plans/pilot-readiness.md).

| Item | Done when |
|---|---|
| **Pinned rule packs with provenance** | `make eval` reads a frozen copy of today's contract, so the benchmark cannot move when the live contract follows the law. Every live rule says whether it is regulatory, operational or merchant policy. Regulatory rules carry the source URL, clause, quote, issue and effective dates, the date checked, and whom the rule binds. The engine honours effective dates. CI fails on a missing field or a rule without a test |
| **The India rules** | The NPCI peak-hour rule is marked as binding the initiating PSP: scheduled retries are deferred out of peak hours, and immediate ones are blocked during them. The 1 + 3 limit has a test that raises the pack's cap so it fires. TRAI's 90-day bar blocks a consent request (a check-only proposal kind, not an action the loop can choose, so the benchmark and its priors do not move) made within 90 days of an opt-out recorded with its date; a test makes it fire at day 89 and pass at day 90. The template rule covers email, citing para 100Y(8) for NBFCs. The contact window cites the 2026 RBI texts with their effective date, and the 2025 Directions' para 445 (which replaced the 2022 text) as the one in force until then |
| **Installable package and `recura` command** | `pip install recura` / `uvx recura` provides `classify`, `audit`, `check`, `contact-audit`, `rules status` and `serve`, each with `--json`. Data loads through `importlib.resources`; importing the package reads no `.env` and changes no environment variable; `tzdata` is a dependency. The frozen generator is untouched, and `make eval` stays a source-checkout command. Until operator records land, `recura check` takes no consent, opt-out, attempt, pre-debit or status arguments: it answers those rules "cannot check". CI installs the wheel on Linux, macOS and Windows and times install to first verdict at under two minutes |
| **Release v0.2.0** | Published to PyPI with trusted publishing, and the first contributor issues opened. Already in place: CHANGELOG, CONTRIBUTING (DCO sign-off and the code-transcription procedure), LICENSING (Apache-2.0, no relicensing) and SECURITY; the CLI help, the OpenAPI description and the MCP server state that v0.x interfaces are unstable until 1.0 |
| **Operator records** | Consent, opt-out, debit-attempt and pre-debit-notice records are insert-only and written with the API key, and the gate counts its own allowed actions, spend and escalations per day. Every `CustomerState` field is listed with its source: a record, the gate's own count, or the caller. For a covered field the check uses the stricter of record and caller, and a customer with no consent row has no consent. A test proves no caller can loosen a verdict on a covered field |
| **Advisory MCP server** | `recura mcp` exposes `classify_failure`, `check_action` and `preview_decision`. `check_action` takes a proposal only. `preview_decision` takes failure fields only (gateway, code, amount, method, bank, source type). Customer state comes from operator records or is unknown, never from the model. A rule whose facts have no record answers "cannot check", and a test proves a missing fact never yields "allowed". No tool returns the contract itself. The AST invariant covers it. Registry metadata is ready; the listing waits on a PyPI release |

### Later: when someone asks for it

- **Contact-log adapters** for named SMS, WhatsApp and dialer exports, each transcribed
  from the vendor's own docs.
- **Learning from real outcomes** (fitted context multipliers, channel efficacy), once a
  sender's holdout produces outcomes to learn from.
- **Per-merchant contracts**, costs and posteriors, once a deployment serves more than one.
- **Vendor-neutral failure ids** (with an ADR), added beside today's fields before 1.0, so
  Razorpay's reasons become one profile of eight.
- **Episode and correlation ids namespaced by gateway.** Delivery ids are namespaced;
  payment and order ids are not, so one order id from two gateways would join their
  episodes. Harmless with one gateway per deployment, needed before several.
- **Verifiable receipts**: per-customer hash chains with a signed root, carrying hashes
  only, anchored outside the operator and checked offline by `recura verify`.
- **DPDP notes**: keyed pseudonyms, and erasure by deleting keys, written before the core
  obligations begin (expected May 2027, to be re-verified).
- **Sidecar recipes** for Hyperswitch, Lago and Kill Bill.
- **More gateways and markets**, as contributions transcribed from primary sources:
  - PhonePe's and Adyen's own webhook signing.
  - Cashfree card and netbanking codes, if it publishes them.
  - PayU and NPCI's own UPI reason list, neither of which could yet be read from an
    official source.

## What will not be built

- **Sending, or moving money.** Recura decides and records; the sender acts. This was
  section 4 of this plan until 2026-12-01. Real effects are to be measured by whoever runs
  a sender, through the reserved holdout.
- **A hosted service that holds customer data**, or any telemetry.
- **A dashboard** before there is a measured need for one.
- **A retry bot or a payment router.** Gateways ship both.
- **An agent framework dependency.** The loop stays hand-rolled and replayable.
- **Language-model work on opaque decline codes.** On the synthetic benchmark the model's
  measured lift is noise. Its place, if anywhere, is reading what customers write, with a
  model that runs inside the deployment.
- **Any rule, verdict or breach check behind a licence.**
