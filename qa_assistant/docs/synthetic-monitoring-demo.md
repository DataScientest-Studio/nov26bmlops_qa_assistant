# Synthetic Monitoring Demo

This optional presentation environment is separate from the
[real monitoring stack](./architecture.md). Its metrics are invented, not
measurements, and it does not scrape the application.

```mermaid
flowchart LR
    USER["Presenter"]
    MAKE["make demo-dashboards"]
    GEN["Synthetic data generator"]
    CONFIG["Real dashboard and alert rule files"]
    DATA["Generated metrics and demo copies"]
    PROM["Demo Prometheus"]
    GRAFANA["Demo Grafana: localhost:3001"]

    USER --> MAKE
    MAKE --> GEN
    CONFIG -->|Copy dashboards and rules| GEN
    GEN -->|OpenMetrics and marked copies| DATA
    MAKE -->|Recreate demo services| PROM
    MAKE -->|Recreate demo services| GRAFANA
    DATA -->|Backfill with promtool| PROM
    DATA -->|Provision demo dashboards and rules| GRAFANA
    GRAFANA -->|Query synthetic metrics and evaluate rules| PROM
    USER -->|View dashboards and alert states| GRAFANA
```

From `qa_assistant/`:

- `make demo-dashboards` starts the healthy synthetic scenario.
- `make demo-dashboards INCIDENT=1` creates an incident intended to trigger all
  six alerts. It sets the waiting periods to zero **only in the demo rule
  copies**; Grafana still needs to evaluate them.
- Open [http://localhost:3001](http://localhost:3001). The demo dashboard
  titles identify the data as synthetic, and the assistant dashboard includes
  an Alerts panel.
- Run the command again without `INCIDENT=1` to return to the healthy scenario.
  The generated samples cover seven hours before and five hours after the
  generation time; rerun the command to refresh them.
- Stop only the demo services with
  `docker compose --profile demo-dashboards rm -sfv demo-grafana demo-prometheus`.

The scenarios are illustrative rather than a faithful simulation of a live
outage: for example, requests can continue while the synthetic API is down.
The real monitoring data, dashboards, and alert rules are not changed.
