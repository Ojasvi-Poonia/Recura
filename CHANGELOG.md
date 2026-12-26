# Changelog

Notable changes to Recura, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow
[semantic versioning](https://semver.org/), and v0.x interfaces are unstable until 1.0.
Every pull request that changes behaviour adds a line under **Unreleased**.

## Unreleased

- Contribution policy: outside pull requests and commits made with AI tools are rejected,
  and the description has to be in the contributor's own words. A template asks for this
  and a check on the pull request enforces what a script can see.
- `recura audit` and `make import` explain failures in other currencies instead of
  rejecting them: diagnosis and triage only, with no advice, verdict or amount, because
  contact and retry rules are checked for India alone.
- `recura demo` audits a bundled sample of made-up failures and writes the report, so the
  audit can be seen without an export.
- `recura mcp` without the `mcp` extra says what to install instead of printing a traceback.
- The README's first `recura check` names a time, so it gives the answer the README shows
  at any hour.
- A measurement holdout for any sender: with `RECURA_HOLDOUT_FRACTION` and a private salt,
  the contract check answers "held out" for a share of customers and records each arm;
  `recura lift` reports the paid-rate difference by arm with a bootstrap interval and
  counts contamination.
- The Claude Code plugin starts `recura[mcp]==0.2.0` from PyPI instead of a GitHub commit.
- `recura read-reply` reads a customer's reply to a reminder and proposes the opt-out or
  promise-to-pay record it supports, or flags it for review. Rules only: it records,
  sends and calls nothing.
- A broken promise to pay stays broken: a newer promise no longer unbreaks it.
- An opt-out the caller reports without a time is no longer dated by an older opt-out
  record, which could let the 90-day re-consent bar expire.
- A record `ref` sent again compares event and mandate ids literally, even when they look
  like times.
- `POST /records/episode-events` records a payment, dispute, late authorisation or promise
  to pay on an episode. A recorded payment, dispute or late authorisation, or a promise
  whose due time passed unpaid, refuses what its rule covers on the check, `recura check
  --db` and the MCP server; with no record, those facts stay unknown (the HTTP check still
  takes the caller's report). A record `ref` sent again with a different fact is now
  refused (409) instead of being reported as already recorded.

## 0.2.0

The first release on PyPI: `pip install "recura[api,mcp]"`, or `uvx --from "recura[mcp]"
recura mcp` for the MCP server. Published by `.github/workflows/release.yml` with PyPI
trusted publishing when the `v0.2.0` GitHub release is published.

### Added

- UPI Reserve Pay: a debit that names its block is refused when the block is revoked,
  expired, exhausted or smaller than the debit (NPCI consolidated circular, section 16).
  The block only tightens a verdict. (#25)
- `recura check` (`--reserve-remaining`, `--reserve-expires`, `--reserve-revoked`) and the
  MCP `check_action` tool can name a Reserve Pay block too.
- A Claude Code plugin: `/plugin install recura --marketplace Ojasvi-Poonia/Recura` adds
  the MCP server and two skills, decoding a payment failure and checking before a contact.
  (#22)
- The contract check ships as a non-root service image (`Dockerfile`, `compose.yaml` with
  PostgreSQL 16, `docs/openapi-gate.json`). CI builds and probes it. The benchmark image
  is now `Dockerfile.bench`. (#21)
- `make power-table` writes `docs/POWER.md`, which gives the customers per arm and the
  failed payments a real holdout needs for a 2, 3 or 5 point lift. (#20)
- `recura serve --gate-only` and `make serve-gate` serve the contract check, contacts,
  holds and records without loading the decision engine, a language model or shadow mode.
  (#19)
- PostgreSQL 16 and MySQL 8 for the gate's record, with append-only triggers and a
  per-customer lock that serialises checks across workers. (#18)
- Tamper-evident receipts on the shadow-mode ledger. (#17)
- MCP registry metadata (`server.json`). It isn't published, and the listing waits on a
  PyPI release. (#16)
- `recura contact-audit` / `make contact-audit` audits a sender's own contact log offline
  against the live contract. (#15)
- An advisory MCP server (`recura mcp`: `classify_failure`, `check_action`,
  `preview_decision`). Operator records for consent, opt-out, debit attempts and
  pre-debit notices. Tamper-evident receipts with Ed25519-signed roots and
  `recura verify`. The installable `recura` command. (#14)
- Cashfree posts its own webhooks, verified with its own signature. (#9)
- A sender can release the slot an allowed check holds. (#8)
- Shadow episodes run their course in real time, and can be read back decision by
  decision. (#6, #7)
- Checkout.com payment objects import. (#4)
- PhonePe's error table, without its refund-stage rows. (#3)
- One webhook receiver for every gateway, with eight gateways' codes. (#2)
- The recovery audit, PSP profiles, shadow mode, and the contract check with its contact
  record and holds. (#1)

### Changed

- The rule, code and fixture counts the docs quote are checked against the files behind
  them (`make counts`), and the README no longer quotes the test count.
- Simulated sends are labelled as simulated, and the assignment salt is read from
  configuration. (#12)
- The Docker build context is an allowlist. (#13)
- Buildathon framing removed from the docs. (#5)
- Recura is described as a decision and compliance layer, and the roadmap is re-planned.
  (#10, #11)
- Licensed under Apache-2.0. (#2)

### Fixed

- A check the gate could not answer (`cannot_check`) was recorded as allowed and took a
  contact hold, so asking again came back blocked. It is now recorded as refused by
  `check.cannot_check`, with no hold and no send time. Receipt verification no longer
  counts PostgreSQL and MySQL lock rows as unreceipted. (#23)
- `recura verify` requires `--public-key`, so a receipt can't be verified against a key
  the record supplies itself. (#14)
- A contact audit only counts a gate check made at or before the send. (#15)
