# QA Assistant for the TaxiFare platform

When a developer moves a GitHub issue into the **Test** column, the QA Assistant reports which acceptance criteria the existing tests really verify and what still needs testing. After a human approves individual cases, it writes and runs the missing tests in isolation and opens a pull request for review. Humans make every merge decision.

The repository contains:

- **The QA Assistant**, the project we build: it lives at the repository root.
- **TaxiFare**, the system under test, in [`sut/taxifare/`](sut/taxifare/README.md). It predicts the fare of a New York taxi trip: a Prefect pipeline trains and promotes a model in an MLflow registry, and a FastAPI service serves it. This is a fork of the upstream `v1.0` teaching platform with a deliberately thin test suite. It is kept unchanged and is treated by the assistant as data.

**Status:** TaxiFare works. The QA Assistant is a scaffold: structure, configuration templates and guardrail tests exist, but the workflow, GitHub/Slack adapters, RAG and agent are not implemented yet.

## Repository layout

| Path | What |
| --- | --- |
| `src/qa_assistant/` | The assistant: `domain`, `workflow`, `rag`, `agent`, `adapters/{github,slack,llm}`, `sandbox`, `store`, `api`, `observability` |
| `configs/` | Configuration: `assistant.example.yml`, `retrieval_sources.yml`, `agent_tools.yml` |
| `prompts/` | Versioned prompts (`<task>/v<N>.md`) |
| `data/catalogue/` | Provided inputs: user stories, tickets, incident history, module coverage map, held-out reference cases |
| `evaluation/` | Evaluation runners and raw results (held out from retrieval and prompts) |
| `demo/` | Demo scenarios with simulated providers |
| `deploy/` | Receiver and sandbox images |
| `monitoring/` | Prometheus and Grafana configuration |
| `tests/` | `unit/`, `contract/`, `integration/`, `e2e/`, `fixtures/payloads/` |
| `sut/taxifare/` | TaxiFare, the system under test, with its own toolchain (Python 3.12) |
| `archive/qa_assistant_poc/` | Earlier proof of concept (Streamlit + FastAPI + LangGraph). Self-contained, run from inside its folder |
| `.github/workflows/` | `assistant-ci.yml` and `sut-ci.yml` |
| `pyproject.toml`, `uv.lock`, `Makefile`, `.env.example` | Assistant toolchain |

## Getting started

### Prerequisites

- [uv](https://docs.astral.sh/uv/) and `make`
- Python 3.12 or newer
- Docker with Compose v2 and internet access, only to run the full TaxiFare platform

### Work on the QA Assistant

```bash
cp .env.example .env     # placeholders only; ASSISTANT_MODE=simulated is the safe default
make sync                # install dependencies from uv.lock
make lint                # ruff check and format check
make test                # guardrail tests today; simulated providers only, never a live service
```

Configuration lives in `configs/`. Secrets come from `.env`, which is git-ignored. In `simulated` mode nothing is sent to GitHub, Slack or a model provider.

### Run the TaxiFare tests (no Docker needed)

```bash
make sut-sync
make sut-test         # 4 unit tests pass; the 2 end-to-end tests are skipped without the platform
make sut-coverage     # branch coverage of services/ (baseline: 43%)
```

### Run the full TaxiFare platform

```bash
make sut-up           # creates sut/taxifare/.env from .env.example if missing, builds and starts everything
make sut-down         # stops it, data is kept
make sut-reset        # stops it and erases all data
```

The first build takes several minutes, and the first training run takes a few more. Until a model is promoted, the API answers 503. Then:

```bash
curl -s localhost:8000/health
curl -s -X POST localhost:8000/fare_predict -H 'Content-Type: application/json' \
  -d '{"pu_location_id": 132, "do_location_id": 230, "pickup_hour": 18}'
```

| Service | URL |
| --- | --- |
| Prediction API | http://localhost:8000 (docs at `/docs`) |
| MLflow | http://localhost:5000 |
| Prefect | http://localhost:4200 |
| MinIO console | http://localhost:9001 |

More on the TaxiFare services and its architecture: [sut/taxifare/README.md](sut/taxifare/README.md). Expected TaxiFare behaviour, the reference for every test: [sut/taxifare/docs/FUNCTIONAL_SPEC.md](sut/taxifare/docs/FUNCTIONAL_SPEC.md).

## Notes

- `sut/taxifare/.env.example` contains local-only passwords. Change them before exposing any port beyond localhost.
- The TaxiFare compose file publishes PostgreSQL, MinIO, MLflow, Prefect and the API without authentication. Keep it on a local machine.
