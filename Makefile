PYTHON ?= python3
export PYTHONPATH := $(CURDIR)/src

.PHONY: demo test reset version check routing

demo:
	$(PYTHON) -m ansi_linear demo

test:
	$(PYTHON) -m unittest discover -s tests -v
	$(PYTHON) -m unittest discover -s examples/packing-list -v

reset:
	$(PYTHON) -m ansi_linear reset

version:
	@test "$$(ansi --version)" = "ansi 0.10.0" || { echo "Install ansi v0.10.0 first."; exit 1; }

check: version
	cd workspace && ansi doctor && ansi agents graph

routing: version
	uv run --locked --extra runtime --inexact python tests/routing.py

.PHONY: prepare-live test-live

prepare-live:
	mkdir -p live/reference
	cp examples/packing-list/packlist.py examples/packing-list/test_packlist.py examples/packing-list/TASK.md live/reference/

test-live: version prepare-live
	uv run --locked --extra live --extra runtime --extra github python -m unittest discover -s tests/live -v

.PHONY: test-github
test-github:
	@command -v github-mcp-server >/dev/null || { echo "Install GitHub MCP Server v2.3.0 on PATH first."; exit 1; }
	uv run --locked --extra live --extra github --inexact python tests/live/official_github.py -v
