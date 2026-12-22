# ADR 0011: Receipts make the record tamper-evident, not only append-only

**Status:** Accepted · **Date:** 2026-12-21

## Context

ADR 0008 made the ledger append-only with database triggers. That stops the application,
a migration or a repair script from rewriting history. It does not stop the person who
runs the database: drop the trigger, edit the row, recreate the trigger, and nothing
records that it happened.

For Recura that person is the operator, and the operator is often the party whose
conduct the record is evidence of: a lender showing it kept to RBI's contact hours, a
sender showing it asked the gate before every message. A record that its subject can
quietly rewrite is weak evidence. The point of a neutral layer is lost if its record is
only as trustworthy as whoever hosts it.

## Decision

Every row the contract check writes (checks, holds, contacts, releases, operator
records) and every insert-only row in shadow mode (the decision ledger, arm assignments,
episode keys, stops, follow-up schedules and webhook idempotency records) gets a receipt
in the same transaction, in an insert-only `receipts` table:

- `row_hash = sha256(canonical JSON of every column as stored)`
- `chain_hash = sha256(previous chain_hash || row_hash)`, one chain per customer, keyed
  by a hash of the customer id when the row itself carries one, starting from 32 zero
  bytes. A ledger row uses the customer id in its own `observed_state`. Other shadow rows
  use `episode:<event_id>`, then `episode:<correlation_key>`, then `event:<receipt_id>`.
  This keeps the chain key independent of other tables, whose contents may differ between
  the time a row is written and the time it is verified.

The operator signs the current chain heads with an Ed25519 key (`recura receipts sign`):
the signed root is a hash over every `chain:seq:head`. Publishing the root anywhere the
operator does not control pins every row it covers. `recura verify` recomputes all of it
offline and reports each edited, dropped, unreceipted or reordered row, with its table,
id and place in the chain.

Receipts and roots carry hashes only, so a root can be published without revealing a
customer, an amount or a decision.

## Alternatives rejected

- **A blockchain.** Anchoring a root is the part that needs a third party, and any public,
  timestamped place does it: a git commit, an RFC 3161 timestamp, a counterparty's inbox.
  A chain of our own adds a dependency and a token and proves nothing more.
- **One global chain.** Simpler, but every write for every customer would serialise on
  one head, and a verifier could not check one customer's history alone.
- **Signing every row.** Costs a signature per write and still needs anchoring to stop
  the operator re-signing a rewritten history with the same key.

## Consequences

- Before a root is published, a determined operator who rewrites rows *and* recomputes
  every receipt can pass `recura verify`. The signed, published root is what closes that;
  `verify` reports how many rows are not yet under a signed root.
- It proves the record has not changed since it was written (or since a root). It does
  not prove a recorded fact was true, or that nothing was kept out of the record.
- `--db` names one database. Signing and verification include shadow tables when that
  database contains them; a separately configured shadow database is signed and verified
  by passing its `RECURA_SHADOW_DB` URL as `--db`.
- Signing and verifying need `cryptography` (`pip install 'recura[receipts]'`); writing
  receipts needs nothing beyond the standard library.
