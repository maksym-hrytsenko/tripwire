PY ?= .venv/bin/python

.PHONY: venv test simulate simulate-urgent simulate-market crypto-backtest tax-demo check-sources run run-sim docker

venv:
	python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'

test:
	$(PY) -m pytest -q

simulate:
	$(PY) -m tripwire simulate --strict

simulate-urgent:
	$(PY) -m tripwire simulate-urgent --strict

crypto-backtest:
	$(PY) -m tripwire crypto-research analyze && $(PY) -m tripwire crypto-research backtest

simulate-market:
	$(PY) -m tripwire simulate-market

tax-demo:
	$(PY) -m tripwire tax demo --ticker VUAA --quantity 20 --price 160

check-sources:
	$(PY) -m tripwire check-sources

run:
	LOG_FORMAT=text $(PY) -m tripwire run

run-sim:
	LOG_FORMAT=text $(PY) -m tripwire run --simulation

docker:
	docker compose up -d --build
