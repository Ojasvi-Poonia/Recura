# Plan: ready for shadow-mode pilots, then the agent gate and signed receipts

Started 2026-12-21. An engineering plan any agent (Claude, Codex, a person) can pick up:
each step says what to build, where, how to prove it, and what must not move. Read
`CLAUDE.md` first; where this plan and `CLAUDE.md` disagree, `CLAUDE.md` wins.

Status is kept in the checkbox on each step. Tick it in the same commit that finishes the
step, and add the commit or PR beside it.

## Ground rules for every step

- `make eval` output stays byte-identical. Check it the same way every time:
  `make seed && make eval > /tmp/before.txt` on `main`, then the same on your branch, then
  `diff /tmp/before.txt /tmp/after.txt` must print nothing.
- One reviewable commit per step, with tests. `make test` passes (it needs `make seed`
  first, or one test fails with "cohort not found").
- Do not fix unrelated pre-existing ruff errors (about 80 on `main`). Lint only the lines
  you touch.
- Never commit anything from `business/`; no pricing, outreach or commercial plans in the
  repo. This file is an engineering plan only.
- The repository allows merge commits only (squash merge is refused).
- Regulatory facts are transcribed from the primary source with the date read, never
  recalled. The sources already read for this plan are listed at the end.

## Part 1: pilot readiness (the roadmap's "Next" items)

### 1.1 Security policy and data-handling note
- [x] `SECURITY.md` (private reporting, severity ranking, operator checklist) and
  `docs/DATA_HANDLING.md` (what is kept, where, outbound calls, pseudonymising ids,
  retention under insert-only tables). PR #14.

### 1.2 Pinned benchmark contract and rule provenance
The benchmark must not move when the live contract follows the law.
- [x] Copy today's `policy.yaml` to `config/benchmark_policy.yaml`, frozen, with a header
  saying so. `src/policy/engine.py` gains `BENCHMARK_POLICY_PATH` and
  `load_benchmark_policy()`.
- [x] `eval/run_batch.py` (`RunConfig.policy=None`), `eval/replay.py` and
  `eval/validate.py` read the benchmark contract, not `policy.yaml`.
- [x] A rule can declare the policy key it needs (`@rule(id, needs=("retry", "upi_autopay"))`).
  `evaluate()` skips a rule whose key is absent from the contract it was given, and
  `rule_ids(policy)` lists only the rules that contract contains. `run_batch` lists the
  benchmark contract's rules, so "Not triggered by this cohort (7 of 20)" does not change.
- [x] `policy.yaml` gains a `provenance:` block: for every rule id, `kind`
  (`regulatory`, `operational`, `merchant`); a regulatory rule also gives `source`,
  `url`, `clause`, `quote`, `issued`, `effective`, `checked`, `binds`. A test fails on a
  rule with no entry or a regulatory entry with a missing field. (`provenance` is
  informational, so the term check in `tests/test_policy.py` skips it.) A regulatory
  entry whose text is not yet transcribed says `verified: false` and what is missing in
  `todo`; consent, template and opt-out are in that state today.
- Not in this step: honouring effective dates in the engine. Listed under "Later".

### 1.3 NPCI UPI AutoPay rules
Source: NPCI UPI Consolidated Circular NPCI/UPI/CC/01 v1.0, 18 September 2026, §12.8
row 5 ("Maximum of 1 attempt and 3 retries per mandate (per sequence number)"; "To be
initiated in non-peak hours"; "Initiator PSPs to ensure ... moderated TPS"), and
Annexure A: peak hours "currently observed between 10:00 hours to 13:00 hours and from
17:00 hours to 21:30 hours". The clause names the initiating PSP, so reasons say the
rule defers or explains; they do not blame the merchant.
- [x] `EpisodeState.method` (default `None`); the agent fills it from `event.method`, the
  check from a new optional `ProposedAction.method`.
- [x] `retry.upi_autopay` in `policy.yaml`: `peak_hours` (the two windows, IST) and
  `max_attempts_per_sequence: 4`. Rule ids follow the term paths, as the term check needs:
  `retry.upi_autopay.peak_hours`, `retry.upi_autopay.max_attempts_per_sequence`. Applies to retries on `source_type == "mandate"` with
  `method == "upi"`.
- [x] Rule `retry.upi_autopay_off_peak` (modifying + blocking): a scheduled retry inside a
  peak window is moved to the window's end; `RETRY_NOW` inside one is blocked.
- [x] Rule `retry.upi_autopay_max_per_sequence`: blocks at 4 attempts this cycle. The
  existing cycle cap of 2 is stricter, so the test raises the cap to 5 to make it fire.
- [x] Tests: blocks, shifts, passes outside peak, ignores cards and non-mandates, absent
  from the benchmark contract.

### 1.4 TRAI 90-day bar on re-seeking consent
Source: TCCCPR (Second Amendment) Regulations, 2025, notified 12 February 2025,
Schedule-I item 4(2)(g), inserted by regulation 17(c)(ii): "the Sender shall be allowed
to re-acquire consent of such customer only after ninety (90) days". Regulation 17 takes
effect sixty days after Gazette publication.
- [x] A consent request is a check-only proposal: `ProposedAction.purpose:
  "recovery" | "consent_request"` (default `recovery`), valid only with `NUDGE`. The loop
  never proposes one, so the benchmark and its priors cannot move.
- [x] `EpisodeState.opted_out_at` and `CustomerState.opted_out_at`.
- [x] `contact.reconsent_after_opt_out_days: 90`. Rule blocks a consent request when the
  customer opted out less than 90 days ago, and when they opted out at an unknown time
  ("cannot check" is a block, never an allow). `episode.stop_on_opt_out` and
  `contact.require_consent` do not apply to a consent request; this rule governs it.
- [x] Tests: blocks at day 89, passes at day 90, blocks with no date.

### 1.5 RBI 2026 recovery directions on the contact window
Source: Reserve Bank of India (Commercial Banks - Responsible Business Conduct) Fourth
Amendment Directions, 2026, RBI/2026-27/223, 6 August 2026, in force 1 January 2027:
para 454Y(4) "An employee / recovery agent shall contact / visit the borrower / guarantor
only between 08:00 hours and 19:00 hours"; 454Z(4) excessive or out-of-hours calling or
messaging is a harsh practice; 454P call records kept six months. NBFCs: RBI/2026-27/230,
paras 100Y(4), 100Z(4), 100P, 100Y(8).
- [x] `policy.yaml` quiet-hours comment and its provenance entry cite these with the
  effective date; the 2022 text is marked "not re-read". `binds: lender` and a note that
  coverage of automated nudges is unsettled.
- [x] Remove the TRAI 09:00-21:00 citation from the quiet-hours comment (`CLAUDE.md` §6,
  finding 7): the 19:00 bound rests on RBI alone.
- [x] Do not add email to `require_registered_template` until 100Y(8) is transcribed
  verbatim; record that as an open item.

### 1.6 Operator records
- [x] Insert-only tables (with `make_append_only`) in `src/policy/records.py`:
  `consent_records` (customer, channel, given/withdrawn, at), `opt_out_records`
  (customer, at; a later consent is a new row), `debit_attempts` (customer, mandate,
  sequence, at), `pre_debit_notices` (customer, mandate, at).
- [x] Routes, all behind `RECURA_API_KEY`: `POST /records/consent`,
  `POST /records/opt-out`, `POST /records/debit-attempts`, `POST /records/pre-debit-notices`.
- [x] The gate counts its own allowed actions, spend and escalations per day from
  `policy_checks`.
- [x] `check()` merges record and caller field by field, stricter wins: consent is the
  intersection (no consent row means no consent when records are kept), opt-out is OR,
  `opted_out_at` the latest, attempts the max, pre-debit notice the latest that both
  agree on (the record's when the caller's is later), daily counters the max.
- [x] `docs/DATA_HANDLING.md` lists every `CustomerState` field with its source: record,
  gate count, or caller.
- [x] Property test: for any record and any caller report, a verdict with records is never
  more permissive than the record alone.

  Notes from building it: `ProposedAction` gained `mandate_id` and `sequence`; a
  pre-debit notice counts only when it is on record for the proposal's mandate. Shadow
  mode's previews do not read these records yet.

### 1.7 Installable package and `recura` command
- [x] Package data (`policy.yaml`, `config/`, `data/` files the runtime reads) ships in
  the wheel and loads through `importlib.resources`; a source checkout still works.
- [x] Importing the package reads no `.env` and changes no environment variable (move the
  `.env` load to the entry points that need it). `tzdata` becomes a dependency.
- [x] `[project.scripts] recura = "src.cli:main"` with `classify`, `check`, `audit`,
  `rules status` and `serve`, each with `--json`. `recura check` takes no consent,
  opt-out, attempt, pre-debit or status arguments until it reads operator records; those
  rules answer "cannot check". `--help` says v0.x interfaces are unstable until 1.0.
- [x] CI job: build the wheel, install it in a fresh venv on Linux, macOS and Windows,
  run `recura classify` on a sample, and fail if install to first verdict takes over two
  minutes. `make eval` stays a source-checkout command.
  Notes from building it: the code stays in `src/` (CLAUDE.md section 10) and every
  import inside it is relative, so it imports as `src` from a checkout and as `recura`
  from the wheel (`setup.py` maps the name and bundles the data). `recura check` returns
  `allowed`, `blocked` or `cannot_check` (`src/policy/unknowns.py`); a rule whose fact has
  no record is listed as unchecked, never allowed. `contact-audit` is not built yet: it
  is the roadmap's "Contact audit from a sender's own log" item. Publishing to PyPI is
  the "Release v0.2.0" item and needs the owner to set up trusted publishing.

## Part 2: the gate for AI payment agents (MCP server)

Gateways are shipping recovery agents. An agent that wants to retry or contact a customer
should have to ask a neutral checker first, and the checker must not take facts from the
agent.
- [x] `src/mcp_server.py`, started by `recura mcp` (stdio). Tools:
  `classify_failure(gateway, code, ...)`, `check_action(proposal)`,
  `preview_decision(gateway, code, amount_paise, method, bank, source_type)`.
- [x] `check_action` accepts the proposal only: event, customer id, action, channel,
  template, time, amount, source type, method. Never consent, opt-out, attempts or
  counters. Customer state comes from operator records, or is unknown; a rule whose
  facts are unknown answers "cannot check", and a test proves a missing fact never yields
  `allowed: true`.
- [x] No tool returns the contract itself; reasons name the rule. The server's
  instructions say v0.x is unstable until 1.0 and that Recura never sends or moves money.
- [x] `tests/test_invariants.py` AST check covers the MCP module: it imports nothing that
  sends, retries, switches or captures.
- [x] A client config example and a README section (README, "Let an AI agent ask first").
  Notes from building it: written against the MCP Python SDK 2.x (`MCPServer`; the 1.x
  `FastMCP` name is gone), pinned `mcp>=2,<3` in the `mcp` extra. The tool functions are
  plain functions in `src/mcp_server.py`, tested without a client. The gate invariant in
  `tests/test_invariants.py` walks every module reachable from `src.cli`,
  `src.mcp_server` and `src.api.main`. Not done: listing in the official MCP registry,
  which needs a PyPI release first.

## Part 3: tamper-evident signed receipts

Every verdict should be provable later without trusting the operator.
- [x] Each check, hold, contact, release and operator-record row gets a receipt:
  `sha256(prev_hash || sha256(canonical_json(row)))` per customer, stored in an
  insert-only `receipts` table. Only hashes, never the row.
- [x] On demand (`recura receipts sign`, run it from cron for "periodically") a root over
  all chain heads is signed with an Ed25519 key the operator holds (`RECURA_RECEIPT_KEY`),
  and stored with its time.
- [x] `recura verify --db ... --public-key ...` (required: the trusted key never comes from the database) recomputes every chain offline and checks the
  signed roots; any edited, dropped or reordered row fails with its position.
- [x] Anchoring a root outside the operator (for example a public git commit or a
  timestamping service) is documented as an operator choice; nothing is sent by default.
- [x] An ADR explaining the design and what it does and does not prove.
  Notes from building it: `docs/adr/0011-tamper-evident-receipts.md`. Shadow mode's own
  ledger is not receipted yet.

## Later (not in this plan)
- Engine honours rules' effective dates.
- Email under the registered-template rule for NBFCs, once 100Y(8) is transcribed.
- Postgres and a multi-worker gate; gate service image; power table; Claude Code plugin.

## Part 4: remaining roadmap items (picked up 2026-12-21)

### 4.1 Contact audit from a sender's own log
- [x] Read the strict neutral CSV, pseudonymize locally, evaluate the live contract,
  and produce offline HTML, CSV and JSON summary. Where: `src/ingest/contact_audit.py`,
  `src/cli.py`, Makefile, `data/samples/contact_log.csv`.
- Prove: breach and passing twins, invalid rows, raw-id exclusion, database comparison,
  CLI JSON, full tests and byte-identical `make eval`.

  Notes from building it: gate joins are only honest when `policy_checks.customer_id`
  already contains the same deployment HMAC pseudonym. Raw ids in existing rows cannot
  be matched to the audit's pseudonyms; the command documents this limitation.

### 4.2 Postgres and a multi-worker gate
- [ ] Add and verify Postgres append-only triggers and per-customer database locks.
- Where: `src/ledger/store.py`, `src/policy/check.py`, CI and a database ADR.
- Prove: concurrent checks on Postgres 16 and MySQL 8 allow exactly one contact.

### 4.3 Receipts on the shadow-mode ledger
- [ ] Extend tamper-evident receipts to shadow ledger rows.
- Where: `src/shadow.py`, `src/ledger/receipts.py`, tests and data-handling docs.
- Prove: offline verification fails after a shadow row is changed, dropped or reordered.

### 4.4 MCP registry listing prep
- [ ] Prepare registry metadata and `server.json`; publishing waits for the PyPI release,
  which needs the owner's trusted-publishing setup.
- Where: MCP server metadata, registry manifest and CI validation.
- Prove: validate metadata locally and document the publication dependency; do not publish.

## Sources read for this plan (2026-12-21)
- NPCI UPI Consolidated Circular v1.0: https://www.npci.org.in/uploads/UPI_Consolidated_Circular_f9c023a0ef.pdf
- RBI/2026-27/223: https://www.rbi.org.in/Scripts/NotificationUser.aspx?Id=13665&Mode=0
- TRAI TCCCPR Second Amendment, 2025: https://trai.gov.in/sites/default/files/2025-02/Regulation_12022025.pdf
