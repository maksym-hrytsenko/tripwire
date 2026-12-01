PY ?= .venv/bin/python

.PHONY: venv test simulate simulate-urgent simulate-market study tax-demo check-sources run run-sim docker

venv:
	python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'

test:
	$(PY) -m pytest -q

simulate:
	$(PY) -m tripwire simulate --strict

simulate-urgent:
	$(PY) -m tripwire simulate-urgent --strict

# The urgent study on already downloaded data (docs/URGENT_STUDY.md, "Як повторити" for the downloads).
study:
	$(PY) -m analysis.moves && $(PY) -m analysis.attribute --z 6 && $(PY) -m analysis.build_filter \
		&& $(PY) -m analysis.backtest && $(PY) -m analysis.backtest --sweep && $(PY) -m analysis.report > /dev/null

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
