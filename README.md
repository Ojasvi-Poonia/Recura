# Recura

<!-- mcp-name: io.github.Ojasvi-Poonia/recura -->

[![CI](https://github.com/Ojasvi-Poonia/Recura/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Ojasvi-Poonia/Recura/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/recura)](https://pypi.org/project/recura/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/Ojasvi-Poonia/Recura/blob/main/pyproject.toml)
[![Licence: Apache-2.0](https://img.shields.io/badge/licence-Apache--2.0-blue)](https://github.com/Ojasvi-Poonia/Recura/blob/main/LICENSE)

**The open-source decision and compliance layer for failed payments.**

Recura explains why a payment failed, prices every next step in money (doing nothing
included), checks each retry and customer contact against a contract no model can change,
and measures what recovery added against a randomised control group. It never sends a
message or moves money: your system acts, Recura decides whether it may and keeps the
record.

[Quickstart](#quickstart) ·
[How it works](#how-it-works) ·
[Gateways](#supported-gateways) ·
[Evidence](#evidence) ·
[Limitations](#limitations) ·
[Usage guide](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/USAGE.md) ·
[Roadmap](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/ROADMAP.md)

## Results

**+7.28 percentage points of recovery against a randomised holdout**, 95% CI
[+5.11, +9.54], on a synthetic benchmark of 10,000 seeded events. No real-world result
exists yet.

| Metric | Treatment | Holdout |
|---|---:|---:|
| Events | 8,058 | 1,942 |
| Recovery rate | **78.8%** | 71.5% |
| Recovered | ₹2,37,97,782 | ₹54,64,895 |
| Intervention cost | ₹2,35,648 | ₹0 |
| Contacts per event | 0.22 | 0 |
| Messages sent (simulated) | 281 | 0 |
| Actions blocked by policy | 6,249 | — |
| Refused, expected value below zero | 3,626 | — |
| Escalated to a human | 1,502 | — |
| Opted out | 11 | 0 |

That is ₹19,62,667 of incremental recovery net of cost, at ₹401 per extra recovery.
`make eval` reproduces the table in about ten seconds, offline, with no API key, and its
output is byte-identical across runs.

## Quickstart

**Use the command.** Python 3.11 or later:

```bash
pip install recura
recura classify --gateway stripe --code insufficient_funds
recura check --action RETRY_NOW --source mandate --method upi --amount 49900 \
  --at 2027-01-04T14:00    # amount in paise, time in IST
```

The first command explains the code. The second answers `CANNOT CHECK`, because nobody has
recorded whether this customer has paid, opted out or been notified. A missing fact is
never treated as permission. Change `14:00` to `18:00` and it answers `BLOCKED`, naming the
rule on UPI AutoPay's peak hours. Without `--at` it answers for the time you run it.

**Reproduce the benchmark.** From a clone:

```bash
git clone https://github.com/Ojasvi-Poonia/Recura && cd Recura
make install
make eval
```

## How it works

> The LLM proposes, the maths decides, the policy gate vetoes.

An episode runs these five steps up to five times over at most 21 days, looking again
before each decision:

| Step | Question | How it is answered |
|---|---|---|
| **1. Triage** | Is this recoverable at all? | 31 of 115 Razorpay error codes are *merchant* integration bugs, so no customer is contacted about them |
| **2. Diagnose** | What went wrong? | A taxonomy of published gateway codes; a model may add a probability distribution, never an action |
| **3. Decide** | Which action is worth most? | Expected value over every action, time and channel |
| **4. Govern** | Is it permitted? | 24 deterministic rules the model cannot read (the benchmark runs the frozen 20) |
| **5. Learn** | Did it work? | Beta posteriors with Thompson sampling |

```
EV(action) = (p(action) − p(no_action)) × (1−b)^(k−1) × amount × margin
             − direct_cost − attention_cost

chosen = argmax EV;  if max(EV) < 0 → NO_ACTION
```

Here `b` is the chance the customer pays unaided at each step and `k` the steps left, so an
action earns no credit for money that would have arrived anyway. Skipping a payment is
therefore a number in the ledger, not a special case.

What holds this together, each enforced by a test or a database trigger:

- **The model cannot reach the contract.** `src/decide/` may not import the policy engine,
  and the build fails if it does.
- **The model never writes customer copy.** It fills registered templates, and anything
  else is refused.
- **The ledger is append-only.** `UPDATE` and `DELETE` are refused by triggers on SQLite,
  PostgreSQL 16 and MySQL 8.
- **Money is integer paise, and time is injected.** No floats, and no wall clock outside
  `clock.py`.

[`ARCHITECTURE.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/ARCHITECTURE.md) has the data flow and failure modes, and the
[decision records](https://github.com/Ojasvi-Poonia/Recura/tree/main/docs/adr) say what was rejected and why.

## Ways to use it

Each step asks for a little more trust than the last, and none of them contacts a customer.

| Use | Start with | What you get |
|---|---|---|
| [Audit an export](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/USAGE.md#audit-a-failure-export) | `recura audit charges.json --psp stripe` | One HTML page: what is recoverable, what is your own bug, what the contract would refuse ([sample](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/sample_audit.html)) |
| [Audit past contacts](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/USAGE.md#audit-contacts-already-made) | `recura contact-audit log.csv` | Every contact in a sender's log that broke a rule |
| [Shadow mode](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/USAGE.md#shadow-mode) | `make serve SHADOW=1` | Decisions logged on live webhooks with nothing executed, and your real unaided recovery rate |
| [Contract check](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/USAGE.md#contract-check-api) | `POST /policy/check` | A verdict for your dunning tool, vendor or voice bot before it acts |
| [AI agent gate](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/USAGE.md#mcp-server-for-ai-agents) | `recura mcp` | The same check as an MCP server, for agents that can retry or message |
| [Tamper-evident receipts](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/USAGE.md#tamper-evident-receipts) | `recura receipts sign` | Offline proof that recorded rows were not edited or removed after signing |

### Check an action before taking it

```bash
pip install "recura[api]"
export RECURA_API_KEY=$(openssl rand -hex 32)
recura serve --gate-only
```

From another terminal with the same `RECURA_API_KEY`:

```bash
curl -s localhost:8000/policy/check -H "Authorization: Bearer $RECURA_API_KEY" \
  -H "content-type: application/json" -d '{
    "event_id": "pay_1", "customer_id": "cust_1", "action": "NUDGE", "channel": "sms",
    "template_id": "tpl_funds_01", "amount_paise": 249900,
    "episode_started_at": "'"$(date -u +%Y-%m-%dT%H:%M:%SZ)"'",
    "failure_reason": "insufficient_funds",
    "customer": {"consented_channels": ["sms"], "contacts_last_7d": 3}}'
```

The reply names the rule. Abridged:

```json
{"allowed": false,
 "blocked_by": [{"rule_id": "contact.max_per_customer_per_7d",
                 "reason": "Customer already contacted 3 times in 7 days (limit 3)."}]}
```

### Connect an AI agent

Install with `pip install "recura[mcp]"`, then add the server to your client:

```json
{ "mcpServers": { "recura": {
    "command": "recura", "args": ["mcp", "--db", "sqlite:///recura_shadow.db"] } } }
```

The agent submits a proposed action only. It cannot claim that a customer consented or has
not paid: those facts come from your records, and a missing one answers `cannot_check`.

In Claude Code, the plugin adds the server and two skills. It needs
[uv](https://docs.astral.sh/uv/):

```
/plugin install recura --marketplace Ojasvi-Poonia/Recura
```

## Supported gateways

| Gateway | Profile | Codes translated, from its own docs |
|---|---|---|
| Razorpay | `razorpay` | all 115 published reasons |
| Stripe | `stripe` | all 50 card decline codes |
| Cashfree | `cashfree` | all 152 UPI codes |
| PhonePe | `phonepe` | 127 error codes; v2 order status objects |
| Juspay | `juspay` | its 3 failure statuses |
| Adyen | `adyen` | all 41 refusal reasons |
| Braintree | `braintree` | all 110 decline codes and the 2109–2999 range |
| Checkout.com | `checkout` | all 189 soft, hard and risk codes |

Razorpay, Stripe and Cashfree webhooks are received directly, and any other system can post
one signed neutral format. A code no profile lists is counted as unrecognised, never
guessed. Coverage and known gaps are in [`docs/GATEWAYS.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/GATEWAYS.md); a new gateway is
one YAML file ([`docs/PSP_PROFILES.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/PSP_PROFILES.md)).

## Evidence

Synthetic benchmarks are easy to fool yourself with, so `make validate` runs the checks
that would fail if this one were unsound:

| Check | Result |
|---|---|
| **Placebo**: every action made inert | +0.21pp, CI [−2.01, +2.49], spans zero |
| **A/A test**: both halves treated identically | +0.46pp, CI [−1.31, +2.21], spans zero |
| **Contact contract**: every customer's timeline replayed | 0 breaches, tightest gap 24.0h |
| Arm balance | worst standardised difference 0.036, against a threshold of 0.10 |
| Hidden variables | none in the cohort the agent reads |

Each kind of failure is also measured against its own holdout:

| Surface | Treated | Holdout | Lift | 95% CI |
|---|---:|---:|---:|---|
| Payment failure | 4,447 | 1,045 | +7.93pp | [+4.86, +10.89] |
| Checkout abandonment | 1,634 | 413 | +5.45pp | [+0.73, +10.26] |
| Mandate or subscription | 1,193 | 291 | +6.28pp | [+0.55, +12.03] |
| Overdue receivable | 784 | 193 | +9.29pp | [+3.08, +15.74] |

`make ablate` removes one part at a time:

| Configuration | Lift | Cost per recovery | Contacts per event |
|---|---:|---:|---:|
| **Full agent** | **+7.28pp** | **₹401** | **0.217** |
| Random action chooser | +5.99pp | ₹912 | 0.500 |
| No taxonomy | +7.29pp | ₹446 | 0.236 |
| No policy gate | +8.99pp | ₹461 | 0.270 |
| No LLM, rules only | +7.25pp | ₹417 | 0.233 |

- **Compliance has a price.** Without the policy gate, lift is 24% higher. Recura keeps the
  gate and reports the cost.
- **The language model adds nothing measurable**: 0.03pp, which is noise.
- **The result survives other assumptions.** Across ten parameterisations (`make sweep`)
  lift runs from +2.54pp to +10.58pp, and every interval excludes zero.

[`RESULTS.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/RESULTS.md) has every table, including stopping rules, which policy clauses
fire and what a different contract would cost. Parameter sources are in
[`eval/CALIBRATION.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/eval/CALIBRATION.md).

## Limitations

- **Every lift figure comes from a simulator.** Shadow mode measures your own baseline; a
  real lift needs a live test with a holdout, run by whoever sends.
  [`docs/POWER.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/POWER.md) says how many customers that takes.
- **44% of the net value depends on human escalation.** Without it, lift falls to +3.87pp.
- **The simulated holdout recovers 71.5% unaided**, which is probably too generous. Do not
  read the absolute rates as forecasts.
- **India only.** The 24 deterministic rules are written for Indian payments, and only INR
  amounts are decided on. `recura rules status` marks rules whose legal text has not yet been
  transcribed.
- **Four facts can be proven but not ruled out**: paid, disputed, late authorised, and a
  broken promise to pay. With no record, the HTTP check takes the caller's word, and the
  command and MCP server answer that they cannot check.
- **Single tenant**: one contract and one cost file per deployment.

[`RESULTS.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/RESULTS.md#9-where-this-breaks) works through nine failure cases.

## Documentation

| Document | Contents |
|---|---|
| [Usage guide](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/USAGE.md) | Every command, the HTTP API, shadow mode, deployment and configuration |
| [Results](https://github.com/Ojasvi-Poonia/Recura/blob/main/RESULTS.md) | The full evaluation, controls and failure cases |
| [Architecture](https://github.com/Ojasvi-Poonia/Recura/blob/main/ARCHITECTURE.md) | Data flow, module boundaries and failure modes |
| [Decision records](https://github.com/Ojasvi-Poonia/Recura/tree/main/docs/adr) | The contestable choices, and what was rejected |
| [Data handling](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/DATA_HANDLING.md) | What a deployment stores, where, and what never leaves the machine |
| [Roadmap](https://github.com/Ojasvi-Poonia/Recura/blob/main/docs/ROADMAP.md) | What is built, what is not, and what comes next |
| [Changelog](https://github.com/Ojasvi-Poonia/Recura/blob/main/CHANGELOG.md) | Notable changes by version |

## Project status

Recura is alpha software, and v0.x interfaces are unstable until 1.0. There is no hosted
service and no telemetry.

## Contributing

Contributions are welcome, and new gateway tables are especially useful.
[`CONTRIBUTING.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/CONTRIBUTING.md) covers setup, DCO sign-off, and how to transcribe a gateway's
codes or a regulation's text so a reader can check it. Please report vulnerabilities
privately, as [`SECURITY.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/SECURITY.md) describes.

## Licence

[Apache-2.0](https://github.com/Ojasvi-Poonia/Recura/blob/main/LICENSE). [`NOTICE`](https://github.com/Ojasvi-Poonia/Recura/blob/main/NOTICE) covers gateway trademarks and transcribed error
codes, and [`LICENSING.md`](https://github.com/Ojasvi-Poonia/Recura/blob/main/LICENSING.md) covers contributions.
