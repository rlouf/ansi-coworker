PYTHON ?= python3
export PYTHONPATH := $(CURDIR)/src:$(CURDIR)/examples/packing/src:$(CURDIR)/tools

.PHONY: demo test reset version check routing

# Keep the sample usable with stock Python on a disconnected machine.
demo reset:
	$(PYTHON) -c 'from coworker_packing.demo import $@; $@()'

test:
	$(PYTHON) -m unittest discover -s tests -v
	$(PYTHON) -m unittest discover -s examples/packing-list -v

.PHONY: test-setup test-offline check-docs walkthrough test-runtime test-vm test-drafts smoke-live receipts
test-setup:
	uv sync --locked --extra live --extra runtime --group example

# No dependency resolution or downloads on the default regression path.
profile = PATH="$(CURDIR)/.venv/bin:$$PATH" .venv/bin/python -I tests/live/profiles.py

test-offline: prepare-live
	$(profile) offline

.PHONY: contracts check-contracts
contracts:
	$(PYTHON) tools/render_contracts.py

check-contracts:
	$(PYTHON) tools/render_contracts.py --check

check-docs: version check-contracts
	.venv/bin/python -I tests/check_docs.py

walkthrough: version prepare-live
	$(profile) walkthrough

test-runtime: version prepare-live
	$(profile) runtime

test-vm: version prepare-live
	$(profile) vm

test-drafts: version prepare-live
	$(profile) drafts

smoke-live:
	.venv/bin/python -I tests/live/smoke.py

receipts:
	@.venv/bin/python -I tests/live/receipts.py

version:
	@test "$$(ansi --version)" = "ansi 0.11.0" || { echo "Install ansi v0.11.0 first."; exit 1; }

check: version
	cd workspace && ansi doctor && ansi agents graph

routing: version
	uv run --locked --extra runtime --inexact python tests/routing.py

.PHONY: prepare-live test-live check-hooks

check-hooks: version
	@set -e; cd live; profile=$$(mktemp -d); trap 'rm -rf "$$profile"' EXIT; \
	export HOME="$$profile"; \
	for plugin in linear-reads github-reads; do \
		ansi plugins install "../plugins/$$plugin" --no-connect >/dev/null && \
		ansi plugins show "$$plugin" --json | \
		$(PYTHON) -c 'import json, sys; h=json.load(sys.stdin)["hooks"]; sys.exit(not (h["before-call"] and h["after-call"]))' || \
		{ echo "Install the paired ansi release as described in docs/runtime.md."; exit 1; }; \
	done

prepare-live:
	$(PYTHON) examples/packing/prepare.py

test-live: check-hooks prepare-live
	uv run --locked --extra live --extra runtime --group example python -m unittest discover -s tests/live -v

.PHONY: test-github
test-github: check-hooks prepare-live
	@command -v github-mcp-server >/dev/null || { echo "Install GitHub MCP Server v2.3.0 on PATH first."; exit 1; }
	uv run --locked --extra live --extra runtime --inexact python tests/live/official_github.py -v
