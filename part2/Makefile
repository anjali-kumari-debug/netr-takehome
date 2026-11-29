# Netr part 2. Run every target from part2/. Override, e.g.: make crawl DAYS=2026-11-08..2026-11-09
PY         ?= .venv/bin/python
PORT       ?= 8765
BASE       ?= http://127.0.0.1:$(PORT)
DB         ?= data/netr.db
DAYS       ?= 2026-11-01..2026-11-14
API_PORT   ?= 8000
KILLS      ?= 3
CHAOS_DB   ?= data/chaos.db
CHAOS_DAYS ?= 2026-11-08..2026-11-09

.PHONY: setup mock crawl check serve test test-live chaos eval demo fixture compare

setup:
	@if command -v uv >/dev/null 2>&1; then uv sync; \
	else python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt; fi

mock:
	$(PY) quickshelf_mock.py --port $(PORT)

crawl:
	$(PY) -m netr.crawl --base-url $(BASE) --db $(DB) --days $(DAYS)

check:
	$(PY) -m netr.checks --db $(DB)

serve:
	NETR_DB=$(DB) $(PY) -m uvicorn netr.api:app --port $(API_PORT)

test:
	$(PY) -m pytest -m "not live and not llm" -rs

test-live:
	$(PY) -m pytest -m "live and not llm" -rs

# SIGKILLs the crawler $(KILLS) times, restarts it, verifies the DB against ground truth.
# Starts its own mock on $(PORT) unless one is already healthy there.
chaos:
	$(PY) scripts/chaos_restart.py --kills $(KILLS) --port $(PORT) --db $(CHAOS_DB) --days $(CHAOS_DAYS) --fresh

eval:
	$(PY) evals/run_evals.py --db $(DB)

# make compare A=data/netr.db B=data/chaos.db
compare:
	$(PY) scripts/compare_dbs.py $(A) $(B)

fixture:
	$(PY) tests/fixtures/make_fixture_db.py data/fixture.db

# Mock in the background (stopped on exit) -> full crawl -> checks -> API + page on :$(API_PORT).
demo:
	@mkdir -p data; \
	$(PY) quickshelf_mock.py --port $(PORT) > data/mock.log 2>&1 & MOCK=$$!; \
	trap 'kill $$MOCK 2>/dev/null' EXIT INT TERM; \
	for i in $$(seq 50); do curl -sf $(BASE)/health >/dev/null && break; sleep 0.2; done; \
	$(PY) -m netr.crawl --base-url $(BASE) --db $(DB) --days $(DAYS) && \
	$(PY) -m netr.checks --db $(DB) && \
	echo "open http://127.0.0.1:$(API_PORT)" && \
	NETR_DB=$(DB) $(PY) -m uvicorn netr.api:app --port $(API_PORT)
