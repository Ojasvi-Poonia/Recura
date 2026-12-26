# Contributing to Recura

Thanks for helping. Recura is a decision and compliance layer for failed payments. It
never sends a message and never moves money, and every contribution has to keep that
promise. Please read [CLAUDE.md](CLAUDE.md) for the design rules before a large change.

## Ways to contribute

Bug reports, documentation fixes, tests and code are all welcome.

- **Report a bug or suggest a feature** by opening an
  [issue](https://github.com/Ojasvi-Poonia/Recura/issues). Include the command or request,
  what you expected and what happened.
- **Pick up an existing issue.** Many are about transcribing a gateway's published codes or
  a regulation's text, which needs care more than knowledge of the codebase. See
  [Good first contributions](#good-first-contributions) below.
- **Improve the docs.** Small fixes like typos and unclear wording are welcome as direct
  pull requests.

For a new feature or a larger change, please open an issue first so we can agree on the
approach before you spend time on it.

## Setting up

```bash
make install     # Python 3.11+; creates .venv with the api, llm, mcp, receipts and dev extras
make seed        # the frozen synthetic cohort; the tests need it
make test
make eval        # the headline table; it must not change unless you meant it to
```

No API key is needed. The language-model path replays from `fixtures/`.

## What every pull request keeps true

- **`make eval` is byte-identical** unless the pull request is about the benchmark and
  says why the output moved. CI runs it twice and diffs the runs.
- **The frozen generator stays frozen.** `eval/generate_cohort.py` changes only through its
  post-freeze change log.
- **Nothing sends, retries or captures.** `tests/test_invariants.py` walks the imports, and
  the gate-only service (`recura serve --gate-only`) never imports the decision engine or
  a model provider.
- **The counts the docs quote stay current.** Run `make counts` after changing a code list
  or the contract; it checks rule, code and fixture counts. Don't quote the total number
  of tests, which changes with every commit.
- **Lint what you touch.** `ruff check` on the files you change. Don't reformat
  neighbouring code.
- **A line in [CHANGELOG.md](CHANGELOG.md)** under Unreleased for anything a user would
  notice.

## Sign your commits (DCO)

Recura uses the [Developer Certificate of Origin](https://developercertificate.org/), not a
contributor licence agreement. By signing off, you certify that you wrote the change or
have the right to submit it under Apache-2.0 ([LICENSING.md](LICENSING.md)). Add the line
with `-s`:

```bash
git commit -s -m "feat: ..."
```

This adds `Signed-off-by: Your Name <you@example.com>`. Sign-off is required for
contributions from v0.2.0 on. No CI check enforces it yet, so reviewers check it by hand;
earlier commits were made by the maintainer without it.

## Transcribing codes and rules

Recura's value rests on code lists and rules that someone can check against the source.
A table recalled from memory is how invented categories get in, so the procedure is
strict.

**Gateway failure codes**

1. Find the gateway's own published table: its documentation, not a blog, an SDK comment
   or another library's copy.
2. Transcribe it verbatim into `data/psp_codes/<gateway>.csv`, one row per published code,
   with the gateway's own wording. Leave out nothing that is a customer-facing failure. If
   you skip rows (refund-stage codes, for example), say which and why.
3. Cite the URL and the date you read it in the profile's header
   (`config/psp/<gateway>.yaml`) and in [docs/GATEWAYS.md](docs/GATEWAYS.md).
4. Translate each code to a reason that `src/taxonomy/mapping.py` already maps. A profile
   adds no categories. Every published code needs a translation; mark each judgement
   call with a comment beside it. A code that isn't in the gateway's published table
   doesn't belong in the profile: at run time it passes through as unknown, which is the
   honest outcome.
5. Declare the transcribed file as `published_codes` in the profile. `tests/test_psp.py`
   checks every profile that does, and fails until each published code is translated.
   Then `make test` and `make counts`.

See [docs/PSP_PROFILES.md](docs/PSP_PROFILES.md) for the profile format.

**Regulatory rules**

1. Read the regulation's own text: the RBI, NPCI or TRAI document, not a press report or a
   vendor's summary.
2. In `policy.yaml`'s `provenance`, give the source, URL, clause, a verbatim quote, the
   issue and effective dates, the date you read it, and whom it binds. That marks it
   `verified: true`.
3. If you couldn't read the original, mark it `verified: false` and say what is missing in
   `todo`. Never present a rule as verified that isn't.
4. Give the rule a test that makes it fire and one that makes it pass.
   `tests/test_policy.py` fails on a rule without a complete provenance entry.

## Opening a pull request

1. Fork the repository and create a branch from `main`.
2. Keep the pull request focused on one change, and link the issue it addresses.
3. Run `make test` (and `make eval` if you touched the decision path) before you push.
4. Fill in the pull request template: what changed, why, and how you tested it. Short and
   plain is fine, and nobody minds imperfect English. A check confirms the template's
   checklist statement is ticked.

Never commit secrets, API keys, credentials or real customer data, including in fixtures.
Reviews are about the code, and questions are welcome at any point. Please be respectful
and constructive in issues, pull requests and reviews.

## Reporting a vulnerability

Privately, as [SECURITY.md](SECURITY.md) describes. Please don't open a public issue for it.

## Good first contributions

- A gateway's published code list that isn't transcribed yet, or rows a profile leaves out
  (see the "What is missing" column in [docs/GATEWAYS.md](docs/GATEWAYS.md)).
- A `verified: false` rule in `policy.yaml` whose original text you can read and quote.
- An export mapping that's still partial (Braintree, Juspay).

## License

By contributing, you agree that your contributions are licensed under the
[Apache License 2.0](LICENSE), as [LICENSING.md](LICENSING.md) describes.
