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
	uv run --locked --extra runtime python tests/routing.py
