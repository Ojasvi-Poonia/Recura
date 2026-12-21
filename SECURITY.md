# Security policy

## Reporting a vulnerability

Please report it privately through GitHub's
[private vulnerability reporting](https://github.com/Ojasvi-Poonia/Recura/security/advisories/new)
for this repository. Do not open a public issue, pull request or discussion for it.

Include what you can of: the affected file or route, the version or commit, how to
reproduce it, and what an attacker gains. A report is acknowledged within 7 days. A fix,
or a reasoned decision not to fix, follows within 90 days, and the advisory is published
with the fix. Reporters are credited unless they ask not to be.

There is no bug bounty.

## Supported versions

Recura is at v0.x, and v0.x interfaces are unstable until 1.0. Only the latest release and
`main` receive security fixes.

## What counts

Recura never sends a message and never moves money, so the most serious class of bug is
one that breaks that promise or the contract around it. In rough order of severity:

1. **Any code path, reachable from the HTTP API, the CLI or an MCP server, that sends,
   retries, switches or captures anything.** `tests/test_invariants.py` is meant to make
   this impossible.
2. **A verdict that can be loosened.** A caller, a model or a crafted payload getting
   `allowed: true` where the contract and the record say no: for example by reporting
   fewer contacts than the record holds, or by injecting text that reaches the policy
   engine through a model.
3. **The language model seeing or changing `policy.yaml`.** The model proposes; the
   contract is evaluated outside its context.
4. **Rewriting the record.** UPDATE or DELETE succeeding on a table described as
   insert-only, or a shadow database accepting arms stored under a different salt.
5. **Webhook signature bypass**, replay of a delivered event, or verification over
   anything other than the raw request body.
6. **Reading recorded data without `RECURA_API_KEY`**, or a timing leak in its comparison.
7. **Predictable holdout assignment** when a secret salt is configured.
8. **Any outbound call** the operator did not configure. Recura has no telemetry.

Out of scope: findings that need the operator's own environment variables or database
file; the public default assignment salt (it is documented as public, and the server
warns when it is in use); denial of service by volume against a single-process
development server; and the synthetic benchmark's numbers, which are a research question
rather than a security one (open an ordinary issue).

## For operators

How Recura stores and protects the data you point at it is in
[`docs/DATA_HANDLING.md`](docs/DATA_HANDLING.md). In short:

- Set `RECURA_API_KEY` to a long random value. With none set, every route that reads or
  writes recorded data answers 503.
- Set a webhook secret per gateway (`RECURA_WEBHOOK_SECRET_<GATEWAY>`, or
  `RAZORPAY_WEBHOOK_SECRET`). An unsigned or mis-signed delivery is refused.
- Set `RECURA_ASSIGNMENT_SALT` to a secret before the first arm is stored if you will ever
  hold out real customers.
- `make serve` binds to 127.0.0.1. Put TLS and any public exposure in front of it with a
  reverse proxy you control.
- Keep secrets in the environment or a secrets manager, never in the repository or the
  database URL in shell history.
