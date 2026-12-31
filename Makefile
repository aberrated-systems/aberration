.PHONY: check check-infra deploy-prod deploy-demo local-init local-up local-status local-logs local-stop local-bootstrap-admin
REVISION ?= $(shell git rev-parse HEAD)
BOOTSTRAP ?= false
# Erases the database, without a backup; set to the stack name (off-key or off-key-demo) to confirm.
RESET_DATABASE ?=
# deploy, or initialize for the demo's first-run setup after the invitation is accepted.
ACTION ?= deploy
# The fast CI suites this branch needs; run before every push (ARGS=--all for all).
ARGS ?=
check:
	python3 dev/check.py $(ARGS)
check-infra:
	$(MAKE) -C infra check-deploy
# Dispatches the Deploy Production workflow; infra/Makefile deploy-prod runs Ansible directly.
deploy-prod:
	gh workflow run deploy-production.yml --ref main -f revision=$(REVISION) -f bootstrap=$(BOOTSTRAP) -f reset_database=$(RESET_DATABASE)
# Dispatches the same workflow for the public demo stack.
deploy-demo:
	gh workflow run deploy-production.yml --ref main -f stack=demo -f action=$(ACTION) -f revision=$(REVISION) -f bootstrap=$(BOOTSTRAP) -f reset_database=$(RESET_DATABASE)

LOCAL_ARGS ?=
local-init:
	python3 dev/local/run.py init $(LOCAL_ARGS)
local-up:
	python3 dev/local/run.py up $(LOCAL_ARGS)
local-status:
	python3 dev/local/run.py status
local-logs:
	python3 dev/local/run.py logs $(LOCAL_ARGS)
local-stop:
	python3 dev/local/run.py stop
local-bootstrap-admin:
	python3 dev/local/run.py bootstrap-admin $(LOCAL_ARGS)

JOURNEY_UV := $(or $(wildcard dev/local/state/tools/bin/uv),uv)
.PHONY: test-agent-journey agent-trial
test-agent-journey:
	$(JOURNEY_UV) run --project backend --all-packages --frozen python -m dev.local.journey $(ARGS)
agent-trial:
	@set -e; uv=$(JOURNEY_UV); \
	if ! command -v "$$uv" >/dev/null; then \
		echo "Installing uv for this checkout with Python 3 and pip."; \
		version=$$(sed -n 's|^FROM ghcr.io/astral-sh/uv:\([^ ]*\) AS uv$$|\1|p' backend/Dockerfile); \
		python3 -m pip --isolated install --only-binary=:all: --no-deps --target dev/local/state/tools "uv==$$version"; \
		uv=dev/local/state/tools/bin/uv; \
	fi; \
	LOCAL_MODEL_TRIAL=1 "$$uv" run --project backend --all-packages --frozen python -u -m dev.local.journey.lifecycle $(ARGS)
