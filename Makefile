PY ?= .venv/bin/python
STUDY_END ?= $(shell date -u +%Y-%m-01)

.PHONY: venv test simulate simulate-urgent simulate-market study study-refresh analytics-build tax-demo check-sources run run-sim docker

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
		&& $(PY) -m analysis.backtest && $(PY) -m analysis.backtest --sweep && $(PY) -m analysis.report > /dev/null \
		&& $(PY) -m analysis.significant && $(PY) -m analysis.impact_study

# Quarterly review: fresh data, then the study, the macro surprises and the analytics page's study events.
study-refresh:
	STUDY_END=$(STUDY_END) $(PY) -m analysis.refresh && STUDY_END=$(STUDY_END) $(MAKE) study \
		&& STUDY_END=$(STUDY_END) $(PY) -m analysis.macro && STUDY_END=$(STUDY_END) $(PY) -m analytics.build --skip-candles

# The analytics page's database (data/analytics.db) from the study and the full price history; copy it to the server.
analytics-build:
	$(PY) -m analytics.build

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
