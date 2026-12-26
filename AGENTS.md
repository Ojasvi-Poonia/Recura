# AGENTS.md

For any coding agent the maintainer runs in this repository (Codex, Claude Code, or another).

1. Read [`CLAUDE.md`](CLAUDE.md) in full first. It is the single source of truth for what
   Recura is, its hard constraints and its anti-goals, whatever agent you are.
2. The current work plan is in [`docs/plans/`](docs/plans/). Pick the first unticked step,
   do only that step, tick it in the same commit, and stop.
3. Before and after your change: `make install && make seed && make test`, and
   `make eval` must be byte-identical to `main`'s output.
4. Never send a message, move money, or add an outbound call. Never commit `business/`.
