# QA Assistant Component Diagram

This diagram summarizes the components involved in the
[use cases](./use-cases.md); see also the
[sequence diagrams](./sequence-diagrams.md) and the separate
[synthetic monitoring demo](./synthetic-monitoring-demo.md). The TaxiFare source is
context for the assistant; the assistant does not run tests itself. GitHub
Actions runs them on a PR checkout, the assistant comments the result of the
ticket's run on the card, and a human reviews the result.

```mermaid
flowchart LR
    USER["QA / Developer"]
    TRELLO["Trello"]
    GITHUB["GitHub Projects and PRs"]
    CI["GitHub Actions"]
    CHECKOUT["PR checkout and tests"]

    subgraph APP["QA Assistant"]
        UI["Streamlit UI"]
        AUTH["Authentication API"]
        API["Assistant API"]
        WORK["Review and generation workflows"]
        DB[("Workflow SQLite")]
        AUTHDB[("Auth SQLite")]
        HISTORY[("Conversation history")]
    end

    subgraph RAG["RAG and source context"]
        INGEST["Ingestion"]
        SOURCE["TaxiFare spec, source and tests"]
        MEILI[("Meilisearch")]
        TEI["TEI embeddings"]
    end

    subgraph MODELS["Models and observability"]
        LITELLM["LiteLLM"]
        REDIS[("Redis cache")]
        GROQ["Groq models"]
        LOCAL["Local model - optional"]
        LANGSMITH["LangSmith - optional"]
        PROM["Prometheus - optional"]
        GRAFANA["Grafana - optional"]
        ALERTS["Grafana alert rules"]
        CADVISOR["cAdvisor - optional"]
    end

    USER --> UI
    USER --> TRELLO
    USER --> GITHUB

    UI -->|Login and signup| AUTH
    UI -->|Authenticated requests| API
    API -->|Verify token| AUTH
    AUTH --> AUTHDB

    TRELLO -->|Signed webhook| API
    GITHUB -->|Signed webhook| API
    API --> WORK
    WORK -->|Comments and labels| TRELLO
    WORK -->|Issue updates and test PR| GITHUB
    WORK --> DB
    API --> HISTORY

    SOURCE --> INGEST
    INGEST --> MEILI
    WORK -->|Retrieve and index context| MEILI
    WORK -->|Hybrid retrieval| TEI
    WORK -->|Model requests| LITELLM
    API -->|Chat and legacy model requests| LITELLM

    LITELLM --> REDIS
    LITELLM --> GROQ
    LITELLM --> LOCAL
    LITELLM -.->|Optional tracing| LANGSMITH
    PROM -.->|Scrape metrics| API
    PROM -.->|Scrape metrics| MEILI
    PROM -.->|Scrape metrics| TEI
    PROM -.->|Scrape container metrics| CADVISOR
    GRAFANA -.->|Query metrics| PROM
    ALERTS -.->|Evaluate Prometheus queries| PROM
    GRAFANA -.->|Display alert states| ALERTS
    USER -.->|View dashboards and alerts| GRAFANA

    GITHUB -->|Push or PR| CI
    WORK -->|Start ticket test run, read result| CI
    CI -->|Checkout and run tests| CHECKOUT
```

Grafana evaluates the provisioned alert rules; Prometheus stores the scraped
metrics. Alerts are visible in Grafana only: no notification contact point is
configured. See the [monitoring sequence](./sequence-diagrams.md#monitoring-and-alerts)
for the evaluation flow.

GitHub renders this Mermaid block in Markdown. To edit it visually, paste the
diagram source into **Arrange > Insert > Mermaid** in draw.io. The desktop
application can be used offline; avoid sending sensitive project information
to external diagram services.
