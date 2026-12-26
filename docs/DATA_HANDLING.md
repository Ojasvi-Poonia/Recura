# Data handling

What Recura reads, what it keeps, where, and for how long. Written for an operator
running a pilot and for whoever reviews that pilot on the operator's side. Checked against
the code on 2026-12-21; if this page and the code disagree, the code is right and this
page has a bug.

## The short version

- Recura runs on your machine and stores what it keeps in **a database you name**
  (`RECURA_SHADOW_DB`, SQLite by default). There is no Recura service, no account and no
  telemetry. Nothing is sent off the machine unless you configure it.
- It never sends a message and never moves money, so it never needs a customer's phone
  number, email address, card or bank details, and it does not store them.
- What it does store is keyed by **the customer id your gateway or your system gives it**.
  If that id is something a person could be identified by, pseudonymise it before it
  reaches Recura (see [Pseudonymising ids](#pseudonymising-ids)).
- Every recorded table is **insert-only**, enforced by database triggers. That is what
  makes it evidence, and it also means nothing is erased by Recura itself; retention is
  managed by the operator at the database level (see [Retention and erasure](#retention-and-erasure)).

## What comes in, and what is kept

| Entry point | Reads | Keeps |
|---|---|---|
| `POST /webhooks/{gateway}` (shadow mode) | The gateway's signed webhook body | A normalised `RiskEvent`: event id, merchant id, customer id, source type, amount in paise, currency, time, the gateway's error object (code, description, source, step, reason, metadata), method, bank, attempt number. Plus the order, invoice, subscription and payment ids used to join a failure to the payment that later settles it, the delivery id for de-duplication, and the decision and verdict Recura reached |
| `POST /policy/check` | A proposed action and the caller's reported customer state | The proposal as sent, the verdict, the rules that blocked it, and the history the answer was based on |
| `POST /policy/contacts` | A contact the caller says it made | Customer id, event id, channel, template, time, and the caller's reference |
| `POST /records/consent`, `/records/opt-out`, `/records/debit-attempts`, `/records/pre-debit-notices`, `/records/episode-events` | A fact the operator records about a customer | Customer id, the fact (channel and given or withdrawn; opt-out; event, mandate and sequence; mandate and sequence; event and whether it was paid, disputed, late-authorised or promised, with the promise's due time), its time, and the operator's reference |
| `make import`, `make audit` | A CSV or JSON export you point it at | Nothing in a database. `make audit` writes an HTML report under `reports/`, which is gitignored |

What is **not** kept from a webhook: the payer's email, phone number, VPA, card details,
name or address. The Razorpay normaliser takes the customer id from `customer_id` or
`notes.customer_id` and, when there is none, uses a synthetic `anon_<payment id>` handle
rather than fall back to an email or phone number (`src/ingest/webhook.py`).

Two caveats an operator should know:

- **The error object's `metadata` and `description` are kept as the gateway sent them.**
  They hold payment and order ids in the gateways checked so far, not contact details, but
  Recura does not inspect them for personal data.
- **Free-text fields you send are kept as sent**: a hold-release `reason`, a template id,
  a contact reference. Do not put personal data in them.

## Where it lives

One database, the URL in `RECURA_SHADOW_DB`. The tables, all insert-only:

| Table | Holds | Defined in |
|---|---|---|
| `ledger_entries` | Each decision, its considered options, the verdict | `src/ledger/store.py` |
| `shadow_assignments` | Each customer's arm and the salt version (never the salt) | `src/shadow.py` |
| `shadow_episode_keys`, `shadow_stops`, `shadow_follow_ups`, `webhook_receipts` | Joins, settlements, scheduled looks, delivery ids | `src/shadow.py` |
| `policy_checks`, `policy_contacts`, `policy_holds`, `policy_hold_releases` | The contract check's record; with a measurement holdout, each check's arm, salt version and held-out fraction (never the salt) | `src/policy/check.py` |
| `consent_records`, `opt_out_records`, `debit_attempts`, `pre_debit_notices`, `episode_events` | Operator records the check reads | `src/policy/records.py` |
| `receipts`, `receipt_roots` | Hash chains over contract-check records and all shadow ledger rows, plus the operator's signed roots. Hashes only: no customer id, amount or decision | `src/ledger/receipts.py` |

Reading any of it back over HTTP needs `RECURA_API_KEY`. Anyone with the database file
can read all of it, so protect the file the way you protect any database of payment
events: disk encryption, file permissions, and backups that are as protected as the
original.

## Where each fact in a verdict comes from

`POST /policy/check` takes a `customer` block from the caller. With a database configured,
each field below is combined with the record, and the stricter answer wins: a caller can
make an answer more cautious, never less. The reply's `history.records` shows what the
record said and names every field where the caller claimed more than the record supports.

| `CustomerState` field | Source |
|---|---|
| `contacts_last_7d`, `last_contact_at` | Record: confirmed contacts (`POST /policy/contacts`) plus slots held by allowed checks |
| `consented_channels` | Record: `consent_records`. A customer with no consent row has no consent |
| `opted_out`, `opted_out_at` | Record: `opt_out_records`; a consent given after the last opt-out lifts it |
| `attempts_made` | Record: `debit_attempts` on the same event |
| `attempts_this_mandate_cycle` | Record: `debit_attempts` on the same `mandate_id` and `sequence`, when both are given |
| `pre_debit_notice_sent_at` | Record only: `pre_debit_notices` for the proposal's `mandate_id`. A caller's claim can delay, never supply, a notice |
| `merchant_actions_today`, `merchant_spend_today_paise`, `escalations_today` | The gate's own count of what it allowed that day |
| `paid`, `disputed`, `late_authorised` | Record: `episode_events` for the same customer and event, dated at or before the time asked; either the record or the caller saying so is enough. A record proves these true, never false, so with no record the caller's report stands, and `recura check` and the MCP server answer "cannot check" |
| `broken_promise_to_pay` | Record: any `promise_to_pay` for the customer and event whose `due_at` (stored in UTC) has passed with no payment recorded at or before it; or the caller saying so. Once broken it stays broken: neither a newer promise nor a later payment unbreaks it |

Without a database (`RECURA_SHADOW_DB` unset) there is no record, and the caller's report
stands for every field. Shadow mode's own previews read the webhook, not these records.

## What leaves the machine

Nothing, by default. The only outbound calls in the code are:

- **`make tier1`**, which calls Razorpay's test-mode API with your `rzp_test_` key. A live
  key is refused.
- **`make fixtures`**, which calls the language-model provider you configured to
  regenerate cached responses for the synthetic benchmark. It sends synthetic events
  only. Shadow mode, the contract check, `make import` and `make audit` run with
  `allow_network=False` and never call a model.

## Pseudonymising ids

The customer id is the only field Recura needs that can point at a person, and it needs
it only to count contacts and to keep one customer in one arm. It does not need to know
who the customer is. So the safest deployment never gives it a real id:

```text
customer_id = HMAC-SHA256(key = a secret you keep, message = your internal customer id)
```

Do this in the system that sends to Recura, keep the key outside Recura, and Recura holds
only pseudonyms. The same customer always gets the same pseudonym, so counting and arm
assignment work unchanged. Deleting the key later makes the pseudonyms unlinkable.

## Retention and erasure

Insert-only tables cannot be edited or have rows deleted through Recura, by design: a
record that its subject's operator can quietly rewrite is not evidence. That leaves three
options, in order of preference:

1. **Pseudonymise before ingest** (above), so erasure is deleting your key.
2. **Retire a whole database** at the end of a pilot or a retention period: stop the
   server, archive or delete the file, start a new one. A shadow database also refuses a
   new assignment salt, so a new salt needs a new database anyway.
3. **Drop the triggers deliberately**, as a database administrator, to remove specific
   rows. This is outside Recura and should itself be recorded by the operator.

How long to keep a record is the operator's decision, not Recura's. One reference point:
RBI's 2026 recovery directions ask a regulated lender to keep call records for six months
(see `CLAUDE.md` §6, finding 4). Recura sets no expiry.

## India's DPDP Act

The Digital Personal Data Protection Act, 2023 and its Rules apply to the operator, not to
Recura, which is software the operator runs. The operator decides the purpose, the notice
to customers, and retention. Recura's part is to keep its footprint small: no contact
details, a pseudonymisable key, no outbound transfer and no processor relationship with
the Recura project. Keyed pseudonyms and erasure-by-key-deletion as a built-in feature are
on the roadmap (`docs/ROADMAP.md`, "DPDP notes"); the dates on which the Act's core
obligations begin are to be re-verified against the notified Rules before anything here
cites them.

This page is not legal advice.
