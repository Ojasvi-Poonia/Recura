# ADR 0012: Postgres and a multi-worker gate

## Decision

Support PostgreSQL 16 and MySQL 8 for the policy gate. Each gate startup installs
append-only triggers for every insert-only table and fails if installation fails. Checks
for a customer first ensure a permanent `customer_locks` row exists, then lock that row
with `SELECT ... FOR UPDATE`. The lock spans history reads, verdict calculation, the
check/hold write, and receipt-chain append. Lock rows are append-only: their existence
is permanent, while the database lock itself is transient.

## Why a row table

Advisory locks have database-specific APIs, can be accidentally keyed differently by
callers, and have no inspectable customer-to-lock record. A lock row gives the same
SQLAlchemy path on PostgreSQL and MySQL, has an explicit customer key, and makes the
serialization rule visible in the schema. `SERIALIZABLE` would add broad transaction
retries and does not express the intended per-customer scope as directly. SQLite keeps
its process lock; SQLite already serializes writers.

## Guarantees and limits

For workers sharing one supported database, gate checks for the same customer serialize
from the start of the check through recording its result. Concurrent callers therefore
cannot both read the same history and independently approve the same final weekly slot.
Different customers can proceed independently. Receipts append under the same customer
lock, so chain-head reads cannot fork for concurrent gate writers.

The lock does not make caller-supplied facts true, prevent a sender from acting after a
hold expires, coordinate separate databases, or stop a database administrator from
dropping a trigger. Signed receipt roots can expose later edits to anchored history.
Checks without a `PolicyCheckLog` have no durable serialization.

CI exercises PostgreSQL 16 and MySQL 8. Other dialects fail at startup rather than
silently running without append-only enforcement.
