# Overridable so the container can use its system interpreter.
VENV ?= ./.venv/bin
# pyproject declares >=3.11. This used to hardcode python3.13, so `make install` - the
# FIRST command in the README quickstart - failed outright on 3.11 and 3.12.
PYTHON ?= python3
PORT ?= 8000
.PHONY: help install test seed run eval ablate sweep replay contact-audit serve-gate power-table openapi counts

help:
	@grep -E '^[a-z-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-10s\033[0m %s\n",$$1,$$2}'

install:  ## create venv and install dependencies
	@$(PYTHON) -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
	  || { echo "Recura needs Python 3.11+. Found: $$($(PYTHON) -V 2>&1)."; \
	       echo "Point make at a newer one, e.g.  make install PYTHON=python3.12"; \
	       exit 1; }
	$(PYTHON) -m venv .venv && $(VENV)/pip install -q -e ".[api,llm,mcp,receipts,dev]"

test:  ## run the test suite
	$(VENV)/python -m pytest -q

seed:  ## generate the frozen synthetic cohort
	$(VENV)/python -m eval.generate_cohort

run:  ## run the agent over one episode (demo)
	$(VENV)/python -m src.api.demo

fixtures: seed  ## one-off: generate the committed LLM fixture set (needs a provider key)
	$(VENV)/python -m eval.generate_fixtures

fixtures-plan: seed  ## how many model calls the fixture set still needs
	$(VENV)/python -m eval.generate_fixtures --dry-run

SHADOW_DB ?= sqlite:///recura_shadow.db

serve:  ## run the webhook receiver on :8000; SHADOW=1 also decides and logs, sending nothing
	$(if $(SHADOW),RECURA_SHADOW_DB=$(SHADOW_DB) RECURA_SHADOW_TICK_SECONDS=60 )$(VENV)/python -m uvicorn src.api.main:app --host 127.0.0.1 --port $(PORT)

serve-gate:  ## serve only the contract check on :8000 (needs RECURA_API_KEY; RECURA_SHADOW_DB keeps records)
	$(VENV)/python -m uvicorn src.api.gate:gate_app --host 127.0.0.1 --port $(PORT)

counts:  ## print the counts the docs quote and fail on any that disagree
	$(VENV)/python -m eval.doc_counts

openapi:  ## regenerate docs/openapi-gate.json, the contract check's routes as the image serves them
	$(VENV)/python -c "import json; from src.api.gate import gate_app; print(json.dumps(gate_app.openapi(), indent=2, sort_keys=True))" > docs/openapi-gate.json

shadow-tick:  ## decide due shadow follow-ups once (cron), only when the server is not ticking itself
	$(VENV)/python -m src.shadow --db $(SHADOW_DB) --tick

shadow-report:  ## what shadow mode saw, would have done, and what came back unaided
	$(VENV)/python -m src.shadow --db $(SHADOW_DB)

.PHONY: shadow-episode
shadow-episode:  ## show one shadow episode: make shadow-episode ID=pay_1
	$(VENV)/python -m src.shadow --db "$(SHADOW_DB)" --episode="$$ID"

contact-export:  ## every recorded contact, with contract breaches: make contact-export OUT=contacts.csv
	$(VENV)/python -m src.policy.check --db $(SHADOW_DB) --out $(OUT)

import:  ## run Recura against YOUR data: make import FILE=failures.csv [DECIDE=1] [PSP=stripe]
	$(VENV)/python -m src.ingest.import_file --file $(FILE) $(if $(MAJOR),--major) $(if $(DECIDE),--decide) $(if $(PSP),--psp $(PSP))

audit:  ## recovery audit report for YOUR data: make audit FILE=failures.csv [MAJOR=1] [PSP=stripe] [OUT=report.html]
	$(VENV)/python -m src.ingest.audit_report --file $(FILE) $(if $(MAJOR),--major) $(if $(PSP),--psp $(PSP)) $(if $(OUT),--out $(OUT))

contact-audit:  ## audit a sender contact log offline: make contact-audit FILE=contacts.csv [DB=URL] [OUT=report.html]
	$(VENV)/python -m src.ingest.contact_audit --file $(FILE) $(if $(DB),--db $(DB)) --out $(if $(OUT),$(OUT),reports/contact_audit.html)

priors: seed  ## regenerate config/benchmark_priors.json from what the benchmark run learns
	$(VENV)/python -m eval.export_priors

voice:  ## render Hinglish recovery voice samples (demo only)
	$(VENV)/python -m src.act.voice

calibration: seed  ## is the model's stated confidence trustworthy?
	$(VENV)/python -m eval.calibration

tier1:  ## Tier 1: prove the Razorpay integration is authentic (needs test keys)
	$(VENV)/python -m eval.tier1 $(if $(ORDER),--order)

mutants:  ## mutation testing: plant known bugs, check the suite notices
	$(VENV)/python -m eval.mutants

validate: seed  ## benchmark validity suite: negative controls + randomisation checks
	$(VENV)/python -m eval.validate

# LIVE=1 streams every decision; PACE and LIMIT make it filmable.
#   make eval                       the table
#   make eval LIVE=1                the table, with the decisions that produced it
#   make eval LIVE=1 PACE=0.06      slow enough to record
LIVE_ARGS = $(if $(LIVE),--live)$(if $(PACE), --pace $(PACE))$(if $(LIMIT), --limit $(LIMIT))

eval: seed  ## Tier 2: batch run + metrics. Must be byte-identical across runs.
	$(VENV)/python -m eval.run_batch $(LIVE_ARGS)

ablate: seed  ## ablation study (random / no-taxonomy / no-policy / no-LLM)
	$(VENV)/python -m eval.ablate

sweep: seed  ## Tier 3: sensitivity sweep across generator parameterisations
	$(VENV)/python -m eval.sweep

replay: seed  ## policy-diff harness: replay the cohort under altered contracts
	$(VENV)/python -m eval.replay

power-table:  ## customers a real holdout needs: make power-table [M=4 CV=0.49 ICC=0.05 OUT=pilot.md]
	$(VENV)/python -m eval.power$(if $(M), --failures-per-customer $(M))$(if $(CV), --cv $(CV))$(if $(ICC), --icc $(ICC))$(if $(OUT), --out $(OUT))
