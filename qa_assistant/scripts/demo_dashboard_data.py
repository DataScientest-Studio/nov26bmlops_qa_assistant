"""Write invented metrics and marked dashboard copies for the demo Grafana.

Nothing here is measured. The data is only loaded into the separate demo
Prometheus, never into the one that scrapes the application. With --incident the
recent data breaks every alert rule.
"""

import argparse
import json
import math
import random
import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / ".data" / "demo-dashboards"

STEP = 30
# Data continues past now, so the dashboards keep moving during a presentation.
HOURS_BEFORE, HOURS_AFTER = 7, 5
INCIDENT_SECONDS = 45 * 60

# Added to the demo copy of the assistant dashboard only.
ALERT_PANEL = {
    "id": 1000,
    "type": "alertlist",
    "title": "Alerts",
    "gridPos": {"x": 0, "y": 0, "w": 24, "h": 14},
    "options": {
        "viewMode": "list",
        "groupMode": "default",
        "maxItems": 20,
        "sortOrder": 3,
        "stateFilter": {"firing": True, "pending": True, "normal": True, "error": True},
    },
}

SECONDS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 40, 80)
PASSAGES = (0, 1, 2, 3, 5, 10, 20, 50, 100)

# (method, route, status, requests per step, typical seconds)
HTTP = (
    ("GET", "/tickets", "200", 5.0, 0.04),
    ("GET", "/reviews", "200", 3.0, 0.03),
    ("GET", "/documents", "200", 1.5, 0.03),
    ("GET", "/monitoring/summary", "200", 1.0, 0.02),
    ("POST", "/reviews", "201", 1.5, 8.0),
    ("POST", "/chat", "200", 1.2, 1.5),
    ("POST", "/analyze", "200", 0.6, 3.0),
    ("POST", "/generate_test", "200", 0.4, 4.0),
    ("POST", "/trello/webhook", "202", 0.8, 0.08),
    ("GET", "/tickets", "401", 0.3, 0.01),
    ("GET", "/reviews/{review_id}", "404", 0.15, 0.02),
    ("POST", "/analyze", "422", 0.2, 0.02),
    ("POST", "/chat", "500", 0.03, 2.0),
)
# (model, calls per step, typical seconds, input tokens, output tokens)
MODELS = (
    ("groq-gpt-oss", 2.0, 2.5, 500, 150),
    ("groq-gpt-oss-120b", 1.2, 7.0, 900, 300),
)
# (kind, searches per step, typical seconds, typical passages)
RAG = (
    ("spec", 1.6, 0.12, 5),
    ("test", 1.2, 0.09, 4),
    ("source", 1.2, 0.15, 3),
    ("test_case", 1.0, 0.07, 2),
)
# (compose service, CPU cores, memory in MiB)
CONTAINERS = (
    ("assistant", 0.35, 420),
    ("auth", 0.02, 70),
    ("streamlit", 0.08, 190),
    ("litellm", 0.18, 610),
    ("meilisearch", 0.10, 260),
    ("tei-embeddings", 0.55, 780),
    ("redis", 0.03, 25),
    ("prometheus", 0.04, 180),
    ("grafana", 0.05, 230),
)


class Series:
    """Collects samples in the OpenMetrics text format of promtool."""

    def __init__(self) -> None:
        self.lines: dict[str, list[str]] = {}
        self.totals: dict[str, float] = {}

    def set(self, name: str, value: float, at: int, **labels: str) -> None:
        pairs = ",".join(f'{key}="{val}"' for key, val in labels.items())
        key = f"{name}{{{pairs}}}"
        lines = self.lines.setdefault(key, [])
        # A route appears once per status but has one latency series: keep the latest.
        if lines and lines[-1].endswith(f" {at}"):
            lines.pop()
        lines.append(f"{key} {round(value, 6)} {at}")

    def add(self, name: str, amount: float, at: int, **labels: str) -> None:
        """Advance a counter and record its new value."""
        key = f"{name}{sorted(labels.items())}"
        self.totals[key] = self.totals.get(key, 0) + amount
        self.set(name, self.totals[key], at, **labels)

    def observe(
        self, name: str, buckets: tuple, count: int, typical: float, at: int, **labels: str
    ) -> None:
        """Add observations spread log-normally around the typical value."""
        typical *= random.uniform(0.9, 1.1)
        for bound in (*buckets, math.inf):
            le = "+Inf" if bound == math.inf else str(float(bound))
            share = 1.0
            if bound != math.inf:
                distance = math.log(bound / typical) if bound else -math.inf
                share = 0.5 * (1 + math.erf(distance / (0.45 * math.sqrt(2))))
            self.add(f"{name}_bucket", count * share, at, **labels, le=le)
        self.add(f"{name}_sum", count * typical, at, **labels)
        self.add(f"{name}_count", count, at, **labels)

    def text(self) -> str:
        return "\n".join(line for lines in self.lines.values() for line in lines) + "\n# EOF\n"


def events(mean: float) -> int:
    """A noisy whole number of events around the mean."""
    mean *= random.uniform(0.75, 1.25)
    return int(mean) + (random.random() < mean % 1)


def generate(now: int, incident: bool = False) -> str:
    random.seed(now)
    series = Series()
    start = now - HOURS_BEFORE * 3600
    for at in range(start, now + HOURS_AFTER * 3600, STEP):
        # Slow waves with a short busy period every two hours.
        load = 1 + 0.45 * math.sin((at - start) / 1500) + (0.9 if at % 7200 < 900 else 0)

        broken = incident and at >= now - INCIDENT_SECONDS

        for job in ("qa-assistant-api", "meilisearch", "tei", "cadvisor", "redis-exporter"):
            series.set("up", int(not (broken and job in ("qa-assistant-api", "tei"))), at, job=job)
        series.set("redis_up", 1, at, job="redis-exporter")
        series.add("redis_keyspace_hits_total", events(2.0 * load), at, job="redis-exporter")
        series.add("redis_keyspace_misses_total", events(0.7 * load), at, job="redis-exporter")

        for method, route, status, rate, seconds in HTTP:
            if broken and status == "500":
                rate *= 100
            count = events(rate * load)
            series.add("qa_http_requests_total", count, at, method=method, route=route, status=status)
            series.observe(
                "qa_http_request_duration_seconds", SECONDS, count, seconds, at,
                method=method, route=route,
            )

        for model, rate, seconds, tokens_in, tokens_out in MODELS:
            count = events(rate * load)
            errors = events((0.8 if broken else 0.04) * load)
            if broken:
                # Slow answers to bloated prompts, which also drives up the cost.
                seconds, tokens_in, tokens_out = seconds * 6, tokens_in * 15, tokens_out * 15
            series.add("qa_llm_calls_total", count, at, model=model, outcome="success")
            series.add("qa_llm_calls_total", errors, at, model=model, outcome="error")
            series.observe("qa_llm_call_duration_seconds", SECONDS, count, seconds, at, model=model)
            used_in = int(count * tokens_in * random.uniform(0.8, 1.2))
            used_out = int(count * tokens_out * random.uniform(0.8, 1.2))
            series.add("qa_llm_tokens_total", used_in, at, model=model, direction="input")
            series.add("qa_llm_tokens_total", used_out, at, model=model, direction="output")
            cost = (used_in * 0.17 + used_out * 0.36) / 1_000_000
            series.add("qa_llm_cost_usd_total", cost, at, model=model)
            series.add("qa_llm_unpriced_calls_total", events(0.002), at, model=model)
            series.add("qa_llm_fallbacks_total", events(0.06 * load), at, model=model)

        series.add("litellm_cache_hits_metric_total", events(0.8 * load), at)
        series.add("litellm_cache_misses_metric_total", events(0.5 * load), at)
        series.add(
            "litellm_proxy_failed_requests_metric_total",
            events((0.8 if broken else 0.04) * load),
            at,
            exception_class="SyntheticError",
        )

        for status, rate in (
            ("awaiting_assessment", 0.8), ("awaiting_clarification", 0.6), ("blocked", 0.1),
        ):
            series.add("qa_reviews_total", events(rate * load), at, status=status)

        for kind, rate, seconds, passages in RAG:
            found = events(rate * load)
            series.add("qa_rag_searches_total", found, at, kind=kind, outcome="success")
            series.observe("qa_rag_search_duration_seconds", SECONDS, found, seconds, at, kind=kind)
            series.observe("qa_rag_search_results", PASSAGES, found, passages, at, kind=kind)
        # A few unhappy outcomes; every combination would crowd the legend.
        for kind, outcome, rate in (
            ("test", "empty", 0.15), ("spec", "fallback", 0.08), ("source", "error", 0.03),
        ):
            series.add("qa_rag_searches_total", events(rate * load), at, kind=kind, outcome=outcome)

        for service, cores, mib in CONTAINERS:
            label = {"container_label_com_docker_compose_service": service}
            used = cores * load * random.uniform(0.8, 1.2) * STEP
            series.add("container_cpu_usage_seconds_total", used, at, **label)
            memory = mib * (0.93 + 0.07 * load) * random.uniform(0.98, 1.02) * 1024**2
            series.set("container_memory_working_set_bytes", memory, at, **label)

        embeddings = events(4 * load)
        series.add("te_request_count", embeddings, at)
        series.add("te_request_failure", events(0.05 * load), at, err="overloaded")
        series.observe("te_request_duration", SECONDS, embeddings, 0.08, at)
        series.set("te_queue_size", events(1.5 * load), at)

        for status, rate in (("200", 8.0), ("202", 0.6), ("404", 0.1)):
            series.add("meilisearch_http_requests_total", events(rate * load), at, status=status)
        grown = (at - start) // 3600
        for index, documents in (("qa_rag", 640), ("test_cases", 45)):
            series.set("meilisearch_index_docs_count", documents + 3 * grown, at, index=index)
        series.set("meilisearch_db_size_bytes", (48 + 0.6 * grown) * 1024**2, at)
        series.set("meilisearch_used_db_size_bytes", (31 + 0.5 * grown) * 1024**2, at)
    return series.text()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incident", action="store_true", help="make every alert fire")
    incident = parser.parse_args().incident

    grafana = ROOT / "monitoring" / "grafana"
    dashboards = OUTPUT / "dashboards"
    dashboards.mkdir(parents=True, exist_ok=True)
    for source in (grafana / "dashboards").glob("*.json"):
        dashboard = json.loads(source.read_text())
        dashboard["title"] += " (synthetic data)"
        if source.stem == "qa-assistant":
            for panel in dashboard["panels"]:
                panel["gridPos"]["y"] += ALERT_PANEL["gridPos"]["h"]
            dashboard["panels"].insert(0, ALERT_PANEL)
        (dashboards / source.name).write_text(json.dumps(dashboard, indent=2))

    rules = (grafana / "provisioning" / "alerting" / "rules.yml").read_text()
    if incident:
        # Fire at the first evaluation instead of after minutes of waiting.
        rules = re.sub(r"\bfor: \d+[smh]", "for: 0s", rules)
    (OUTPUT / "alerting").mkdir(exist_ok=True)
    (OUTPUT / "alerting" / "rules.yml").write_text(rules)
    (OUTPUT / "metrics.om").write_text(generate(int(time.time()), incident))


if __name__ == "__main__":
    main()
