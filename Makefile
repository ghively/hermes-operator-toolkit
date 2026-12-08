# One-command entry points. `make demo` sets up a local virtualenv the first time.
PY ?= python3
VENV := .venv
BIN := $(VENV)/bin

.PHONY: demo test lint check-template setup clean

$(BIN)/python:
	$(PY) -m venv $(VENV)
	$(BIN)/pip install -q -r requirements-dev.txt

setup: $(BIN)/python

demo: setup
	PYTHONPATH=src $(BIN)/python -m hermes_ops demo

test: setup
	$(BIN)/python -m pytest -q

lint: setup
	$(BIN)/ruff check .
	PYTHONPATH=src $(BIN)/python -m hermes_ops skills lint

check-template: setup
	PYTHONPATH=src $(BIN)/python -m hermes_ops check templates/production-gateway --env-file templates/production-gateway/.env.example

clean:
	rm -rf $(VENV) .pytest_cache .ruff_cache build dist *.egg-info
