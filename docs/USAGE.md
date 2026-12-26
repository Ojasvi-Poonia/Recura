# Usage guide

Every way to run Recura, from one command to a service another system asks before it acts.
Nothing here sends a message or moves money.

- [Install](#install)
- [Command line](#command-line)
- [Audit a failure export](#audit-a-failure-export)
- [Audit contacts already made](#audit-contacts-already-made)
- [Shadow mode](#shadow-mode)
- [Contract check API](#contract-check-api)
- [MCP server for AI agents](#mcp-server-for-ai-agents)
- [Tamper-evident receipts](#tamper-evident-receipts)
- [Benchmark commands](#benchmark-commands)
- [Regenerating model fixtures](#regenerating-model-fixtures)

## Install

Python 3.11 or later.

```bash
pip install recura                  # classify, check, rules, audit, contact-audit
pip install "recura[api]"           # adds `recura serve`
pip install "recura[mcp]"           # adds `recura mcp`
pip install "recura[receipts]"      # adds receipt signing and verification
pip install "recura[api,postgres]"  # the service on PostgreSQL 16 (or `mysql` for MySQL 8)
```

The `make` commands below need a clone and `make install`. v0.x interfaces are unstable
until 1.0.

## Command line

```bash
recura classify --gateway stripe --code insufficient_funds
recura check --action RETRY_NOW --source mandate --method upi --amount 49900 \
  --at 2027-01-04T14:00     # IST; leave --at out to ask about now
recura rules status          # every rule, its kind and its citation
```

`recura check` takes the proposed action only, never facts about the customer. Its exit code
is the verdict:

| Exit code | Meaning |
|---:|---|
| 0 | Allowed |
| 3 | Cannot check: a rule needs a fact nobody has recorded. This is never an allowance |
| 4 | Blocked |

With `--db` it reads the operator's records: consent, opt-out, debit attempts and pre-debit
notices, and, after 0.2.0, payments, disputes, late authorisations and promises to pay.

For a UPI Reserve Pay debit, name the block it draws on with `--reserve-remaining` (paise)
and `--reserve-expires` (ISO time), given together, and `--reserve-revoked` if it applies. A
debit that does not fit the block is refused. Naming a block never makes an answer looser,
and a scheduled debit should be checked again before it runs.

## Read a customer's reply

After 0.2.0 (from source until the next release), `recura read-reply` reads one SMS or
WhatsApp reply to a reminder:

```bash
recura read-reply "STOP. I'll pay on Friday" --customer cus_1 --event pay_1 \
  --ref msg_881 --at 2026-12-23T10:00:00+05:30
echo "I already paid" | recura read-reply - --customer cus_1 --event pay_1
```

"STOP" proposes an opt-out record and "I'll pay on Friday" a promise to pay, due at the end
of that day, as bodies ready to post to `/records/opt-out` and `/records/episode-events`.
"I already paid", "this is fraud", "wrong number", an undated promise, or anything said
inside a negation ("I never said I'd pay") is flagged for review instead. The keywords are
English and rules only: the command records nothing, sends nothing and calls no model, and
every record it can propose only adds refusals. With `--ref` (the message's id) give `--at`
(when it arrived), so a rerun proposes the same records and posting twice is harmless.

## Audit a failure export

To see one first, `recura demo` (after 0.2.0; from source until the next release) audits a
bundled sample of made-up failures and writes `recura_demo.html`.

No integration and no keys. Point it at a gateway's export as exported:

```bash
recura audit charges.json --psp stripe
make audit FILE=data/samples/example_failures.csv MAJOR=1    # the same, from a clone
```

`--major` (`MAJOR=1`) says the amounts are in rupees rather than paise. Gateway profiles are
listed in [`GATEWAYS.md`](GATEWAYS.md). Without one, a CSV needs `event_id`, `amount` and
`failed_at`; see [`PSP_PROFILES.md`](PSP_PROFILES.md).

The result is one self-contained HTML page ([sample](sample_audit.html)): how much is
recoverable from the customer at all, which failures are your own integration bugs, what the
agent would do first, what the contract would refuse, and how much of the file the taxonomy
understood. It is a triage, not a forecast.

After 0.2.0, failures in a currency other than INR are explained too: what went wrong and
whether the customer can fix it. They get no advice and no verdict, because Recura has
checked contact and retry rules for India only, and their amounts are left out of every
total. In 0.2.0 those rows are rejected.

Proposed actions here and in shadow mode start from priors learned on the synthetic cohort,
capped at twenty pseudo-observations ([`src/decide/priors.py`](../src/decide/priors.py)).
They show the decision path and are not tuned to your customers. The benchmark never reads
them.

## Audit contacts already made

This checks each contact in a sender's log against the live `policy.yaml`:

```bash
export RECURA_AUDIT_KEY='deployment-secret'
recura contact-audit data/samples/contact_log.csv --out reports/contacts.html
make contact-audit FILE=data/samples/contact_log.csv OUT=reports/contacts.html
```

- The header must be exactly `customer_ref,channel,sent_at,sender,template_id`, and
  timestamps need an ISO-8601 offset.
- A blank template is treated as missing, so the registered-template rule can block it.
- Customer refs are pseudonymised locally with HMAC-SHA256 under `RECURA_AUDIT_KEY` (or
  `--key-file`) and never appear in a report.
- The HTML report and the breach CSV are written offline. `--json` prints a summary.

With `--db`, contacts that had no prior allowed check are listed too. That comparison works
only if the gate's `customer_id` values are the same HMAC pseudonyms, so configure both sides
to use them before relying on it.

## Shadow mode

Point a webhook at Recura. It decides and logs, and executes nothing.

```bash
RAZORPAY_WEBHOOK_SECRET=… RECURA_API_KEY=… make serve SHADOW=1
./demo/shadow_demo.sh        # three failures, then the payment that settles one
make shadow-report
make shadow-episode ID=pay_1
```

Every verified failure goes through the same decide and govern steps as the benchmark and is
written to the append-only ledger with `executed: false`. Because nothing is sent, every
later payment arrived under your existing process. The report's **paid unaided** line is
therefore your real baseline, the number any recovery claim has to beat.

**Episodes run their course.** Each decision schedules the next look, on the same spacing as
the benchmark loop. `make serve SHADOW=1` takes them as they come due; if the server is not
ticking, run `make shadow-tick` from cron. An episode ends when money arrives on its order,
invoice or subscription, after the contract's 21 days, or after five decisions.

**Look up an episode** by event id to see each decision, the options and policy reasons
behind it, and the outcome or next look. The same view is at
`GET /shadow/episodes/{event_id}` with `Authorization: Bearer $RECURA_API_KEY`.

**An A/A test runs on your traffic.** Each customer is given, on arrival, the arm a live
test would put them in, stored in a table the database refuses to update. Neither arm is
treated, so both must recover at the same rate, and the report gives the difference with a
bootstrap interval.

**Set the assignment salt first.** The arm is a salted hash of the customer id. Set
`RECURA_ASSIGNMENT_SALT` to a private value, and optionally `RECURA_ASSIGNMENT_SALT_VERSION`
to name it, before the first arm is stored. Each arm records the salt's version, never the
salt, and a shadow database refuses to start under a different one, so a new salt needs a new
database. Without a salt the public default is used and the server warns: fine for shadow
mode, which treats no one, but anyone could recompute who is held out.

## Measure your recovery against a holdout

A sender that asks `POST /policy/check` before every recovery action can hold out a share of
its customers and measure what its recovery adds (after 0.2.0; from source until the next
release):

```bash
export RECURA_API_KEY=$(openssl rand -hex 32)
export RECURA_SHADOW_DB=postgresql://…              # a lasting database; in-memory is refused
export RECURA_ASSIGNMENT_SALT=$(openssl rand -hex 32)   # required; the public one is refused
export RECURA_ASSIGNMENT_SALT_VERSION=holdout-1     # optional label, stored and shown
export RECURA_HOLDOUT_FRACTION=0.1                  # above 0, at most 0.5
recura serve --gate-only
recura lift --db "$RECURA_SHADOW_DB"                # any time later; reads only
```

For a held-out customer, a recovery action the contract would allow is answered "held out"
(rule `recura.holdout`) instead. A refusal stays the contract's refusal, and a consent
request or `NO_ACTION` is never held back. Notices you are required to send are not
proposals to the check, so nothing stops them. Every check records the customer's arm, the
salt's version and the fraction, never the salt. `recura check` and the MCP server are
advisory and never hold anyone out.

`recura lift` counts each customer once, in the arm and episode of their first recovery
check that recorded an arm, and reports how many ended with a payment recorded
(`POST /records/episode-events`, kind `paid`):

- episodes already paid when enrolled, and episodes younger than the contract's
  `episode.max_days`, are left out and counted;
- held-out customers who were contacted or allowed an action anyway are counted as
  contaminated and kept in the holdout arm;
- the difference comes with a bootstrap interval over customers, and is not reported with
  fewer than 30 counted customers in an arm or when the split changed. `--since` keeps
  customers first enrolled at or after a time, to read a new split alone.

It is the observed difference in recorded payments: it measures what your recovery adds
only if payments are recorded the same way in both arms. [`POWER.md`](POWER.md) says how
many customers a result needs.

## Contract check API

Your dunning tool, a collections vendor or a voice bot can ask before it acts:

```bash
export RECURA_API_KEY=$(openssl rand -hex 32)
export RECURA_SHADOW_DB=sqlite:///recura_shadow.db    # keeps the record
recura serve --gate-only
```

| Endpoint | Purpose |
|---|---|
| `POST /policy/check` | May this action be taken? |
| `POST /policy/contacts` | Record a contact that was made, citing the `check_id` that allowed it |
| `POST /policy/holds/{check_id}/release` | Give back the slot of an allowed contact that will not be sent |
| `GET /policy/customers/{id}/contacts` | One customer's contacts, each marked with any rule it broke |
| `POST /records/consent`, `/records/opt-out`, `/records/debit-attempts`, `/records/pre-debit-notices` | Record a fact about a customer or mandate |
| `POST /records/episode-events` | Record a payment, dispute, late authorisation or promise to pay on an episode (added after 0.2.0) |

Every request needs `Authorization: Bearer $RECURA_API_KEY`. Request and response schemas are
in [`openapi-gate.json`](openapi-gate.json), and the README has a worked request.

**The answer comes from `policy.yaml` and no model.** A contact proposed for 21:30 comes back
allowed with `send_at` moved to 09:00. An amount above the ceiling comes back with
`required_action: ESCALATE_HUMAN`.

**A caller can tighten an answer, never loosen it.** With a database set, contact counts,
consent, opt-out, debit attempts and pre-debit notices are read from the record as well as
the request, and the stricter of the two is used. A customer with no consent row has no
consent. A recorded payment, dispute, late authorisation or broken promise to pay counts even
if the caller leaves it out. A caller that reports fewer contacts than the record holds is told so
(`history.caller_under_reported`). Which facts still rest on the caller alone is listed in
[`DATA_HANDLING.md`](DATA_HANDLING.md#where-each-fact-in-a-verdict-comes-from).

**One allowed check is permission for one contact**: the event and channel it asked about,
sent between the check and the end of its hold. The hold keeps that customer's slot until the
contact is confirmed, the check is released, or 15 minutes after the time it was cleared for.
A second sender asking in the meantime is refused with `check.slot_held`. A contact made
without asking is still recorded and counted, and is marked unchecked. A confirmed contact
cannot be released.

**Every question and answer is kept** in a table that refuses updates and deletes, when a
database is set. `make contact-export OUT=contacts.csv` writes every customer's contacts with
the breaches found.

**Several workers need PostgreSQL 16 or MySQL 8**, where a database lock serialises each
customer's checks. On SQLite the lock is inside one server process, so run one
([ADR 0012](adr/0012-postgres-and-multi-worker-gate.md)).

### Run it as a container

The image is non-root and serves only the contract check. Compose adds PostgreSQL 16:

```bash
export RECURA_API_KEY=$(openssl rand -hex 32)
docker compose up --build
```

To build the image alone, use `docker build -t recura-gate .`; `Dockerfile.bench` is the
benchmark's image.

## MCP server for AI agents

`recura mcp` is a server an agent calls before it retries a payment or messages a customer.
It has three tools: `classify_failure`, `check_action` and `preview_decision`.

```json
{ "mcpServers": { "recura": {
    "command": "recura", "args": ["mcp", "--db", "sqlite:///recura_shadow.db"] } } }
```

`check_action` takes the proposed action only. The agent cannot tell it that a customer
consented or has not paid. Those facts come from the operator's records or stay unknown, and
an unknown fact answers `cannot_check`, never `allowed`.

The Claude Code plugin starts the published package and adds two skills,
`decode-payment-failure` and `check-before-contact`. It needs
[uv](https://docs.astral.sh/uv/):

```
/plugin install recura --marketplace Ojasvi-Poonia/Recura
```

## Tamper-evident receipts

Every check, contact, operator record and shadow-ledger row gets a receipt in a hash chain.
Signing the chain heads makes later edits detectable, even by whoever runs the database:

```bash
recura receipts keygen
RECURA_RECEIPT_KEY=… recura receipts sign --db sqlite:///recura_shadow.db
recura verify --db sqlite:///recura_shadow.db --public-key <hex>
```

`keygen` prints an Ed25519 key pair; keep the private key out of the database host. Publish each signed root somewhere
you do not control. `recura verify` then recomputes every receipt offline and exits 5 on any
failure. Receipts hold hashes only. The design and its limits are in
[ADR 0011](adr/0011-tamper-evident-receipts.md).

## Benchmark commands

All of these run offline from committed fixtures, with no API key.

| Command | What it does |
|---|---|
| `make eval` | The headline table |
| `make eval LIVE=1` | Streams every decision as it is made; `PACE=0.06` slows it down |
| `make validate` | Negative controls and randomisation checks |
| `make ablate` | What each component contributes |
| `make sweep` | The result across ten parameterisations |
| `make replay` | What a different contract would have cost |
| `make calibration` | Whether the model's stated confidence means anything |
| `make power-table` | Customers a real holdout needs |
| `make run` | Traces a few single episodes, decision by decision |
| `make mutants` | Plants thirteen known bugs and checks the tests notice |
| `make test` | The test suite |
| `make counts` | Checks every count the docs quote against the files behind it |

`make voice` renders the Hinglish voice samples in `demo/audio/`. In a `LIVE=1` stream,
`BLOCKED` marks an action with positive expected value that the contract vetoed.

## Regenerating model fixtures

`fixtures/` holds every model response the benchmark uses, so a key is needed only to
regenerate them:

```bash
cp .env.example .env    # then add GEMINI_API_KEYS (free tier) or ANTHROPIC_API_KEY
make fixtures
```

Variables already exported in your shell win over `.env`. The same file supplies
`RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` for `make tier1`, which exercises the integration
against Razorpay's test-mode API. A live key is refused at construction.
