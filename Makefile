.PHONY: sync lint fmt test cov sut-sync sut-test sut-coverage sut-up sut-down sut-reset

# --- QA Assistant (this project, repository root) -------------------------------------------------

sync:   ## Install dependencies from uv.lock
	uv sync --frozen

lint:   ## Static checks (no changes)
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .

fmt:    ## Auto-fix lint findings and format
	uv run --no-sync ruff check --fix .
	uv run --no-sync ruff format .

test:   ## Unit, contract and integration tests with simulated providers (never touches a live service)
	uv run --no-sync pytest -q

cov:    ## Tests with branch coverage of src/qa_assistant
	uv run --no-sync pytest -q --cov --cov-report=term-missing

# `demo` and `eval` targets are added together with the code they run. Do not add placeholders.

# --- TaxiFare, the system under test (sut/taxifare, its own toolchain) ----------------------------

sut-sync:      ## Install the TaxiFare dependencies
	cd sut/taxifare && uv sync --frozen --all-groups

sut-test:      ## TaxiFare tests (end-to-end tests are skipped when the platform is not running)
	$(MAKE) -C sut/taxifare test

sut-coverage:  ## TaxiFare tests with branch coverage of services/
	$(MAKE) -C sut/taxifare coverage

sut-up:        ## Start the TaxiFare platform with Docker Compose
	$(MAKE) -C sut/taxifare up

sut-down:      ## Stop the platform (data volumes are kept)
	$(MAKE) -C sut/taxifare down

sut-reset:     ## Stop the platform and erase all its data
	$(MAKE) -C sut/taxifare reset
