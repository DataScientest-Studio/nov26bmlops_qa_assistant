# Makefile

.PHONY: up down build rebuild logs test tests requirements demo monitoring

# Commit of the inspected checkout, recorded in review reports.
export SUT_REVISION ?= $(shell git rev-parse HEAD 2>/dev/null)

up:
	docker compose up -d auth main streamlit

down:
	docker compose --profile monitoring down

build:
	docker compose build

rebuild:
	docker compose down
	docker compose build
	docker compose up -d

logs:
	docker compose logs -f --tail=50

# Prometheus on http://localhost:9090, scraping the assistant API.
monitoring:
	docker compose --profile monitoring up -d prometheus

# Simulated review of TX-101, TX-109 and TX-999; no service or model needed.
demo:
	uv run python -m src.workflow.demo

tests:
	docker compose up -d --build auth main
	docker compose run --build --rm tests
	docker compose stop auth main

# Regenerate each service requirements.txt from pyproject.toml (uv.lock versions)
requirements:
	uv lock
	uv export --frozen --no-default-groups --group auth --no-hashes --no-emit-project -o src/api/authentification/requirements.txt
	uv export --frozen --no-default-groups --group assistant --no-hashes --no-emit-project -o src/api/assistant/requirements.txt
	uv export --frozen --no-default-groups --group streamlit --no-hashes --no-emit-project -o src/requirements.txt
