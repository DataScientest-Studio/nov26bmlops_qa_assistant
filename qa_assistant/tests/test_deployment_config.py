"""Guard the deployment files against regressions found in review."""

import asyncio
import json
import logging
import re
from pathlib import Path

import pytest
import yaml

from scripts import litellm_entrypoint
from scripts.litellm_cache_log import cache_logger
from scripts.litellm_entrypoint import configure_callbacks

ROOT = Path(__file__).resolve().parents[1]
compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
litellm = yaml.safe_load((ROOT / "litellm" / "config.yaml").read_text())


def test_infrastructure_ports_are_bound_to_loopback():
    for name in ("meilisearch", "litellm", "prometheus",     "grafana", "demo-grafana"):
        for port in compose[name]["ports"]:
            assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port}"


def test_keys_have_no_built_in_default():
    text = (ROOT / "docker-compose.yml").read_text()
    for variable in ("MEILI_KEY", "PROXY_KEY"):
        assert not re.search(r"\$\{" + variable + r":-", text)
        assert "${" + variable + ":?" in text


def test_assistant_starts_without_the_rag_services():
    depends = set(compose["assistant"]["depends_on"])
    assert not depends & {"meilisearch", "meili-init", "tei-embeddings"}
    for name in ("meilisearch", "meili-init", "tei-embeddings"):
        assert compose[name]["profiles"] == ["rag"]


def test_tei_image_is_pinned_and_not_tied_to_one_platform():
    service = compose["tei-embeddings"]
    assert "platform" not in service
    assert "latest" not in service["image"]


def test_local_model_is_opt_in_and_reachable_through_litellm():
    service = compose["local-llm"]
    assert service["profiles"] == ["local-llm"]
    assert "ports" not in service
    assert "local-llm" not in compose["litellm"].get("depends_on", {})
    assert any("local_llm_cache:" in volume for volume in service["volumes"])
    model = next(m for m in litellm["model_list"] if m["model_name"] == "local-review")
    assert model["litellm_params"]["api_base"] == "http://local-llm:8080/v1"
    assert model["litellm_params"]["model"] == "openai/qwen3.5-4b-q4"


def test_litellm_langsmith_callbacks_are_configured():
    settings = litellm["litellm_settings"]
    assert "langsmith" in settings["success_callback"]
    assert "langsmith" in settings["failure_callback"]


def test_litellm_uses_shared_langsmith_endpoint_unless_overridden():
    assert compose["litellm"]["environment"]["LANGSMITH_BASE_URL"] == (
        "${LANGSMITH_BASE_URL:-${LANGSMITH_ENDPOINT:-https://api.smith.langchain.com}}"
    )


def test_prometheus_scrapes_unpublished_litellm_metrics_without_master_key():
    settings = litellm["litellm_settings"]
    assert "prometheus" in settings["callbacks"]
    assert "prometheus" not in settings["success_callback"]
    assert "litellm_cache_log.cache_logger" in settings["success_callback"]
    monitoring = yaml.safe_load((ROOT / "monitoring" / "prometheus.yml").read_text())
    target = next(job for job in monitoring["scrape_configs"] if job["job_name"] == "litellm")
    assert target["static_configs"] == [{"targets": ["litellm:4001"]}]
    assert "authorization" not in target
    assert compose["litellm"]["environment"]["PROMETHEUS_METRICS_PORT"] == "4001"
    assert all(str(port).rsplit(":", 1)[-1] != "4001" for port in compose["litellm"]["ports"])
    assert "secrets" not in compose["prometheus"]
    assert "PROXY_KEY" not in compose["prometheus"].get("environment", {})


def test_redis_metrics_use_an_unpublished_fixed_target_exporter():
    exporter = compose["redis-exporter"]
    assert exporter["profiles"] == ["monitoring"]
    assert "ports" not in exporter
    assert exporter["environment"]["REDIS_ADDR"] == "redis://redis:6379"
    assert exporter["environment"]["REDIS_EXPORTER_DISABLE_SCRAPE_ENDPOINT"] == "true"
    monitoring = yaml.safe_load((ROOT / "monitoring" / "prometheus.yml").read_text())
    target = next(job for job in monitoring["scrape_configs"] if job["job_name"] == "redis-exporter")
    assert target["static_configs"] == [{"targets": ["redis-exporter:9121"]}]


@pytest.mark.parametrize(
    ("payload", "status"),
    [({"cache_hit": True}, "true"), ({"cache_hit": False}, "false"), ({}, "unknown"),
     ({"cache_hit": "true"}, "unknown")],
)
def test_litellm_cache_log_contains_only_reported_status(caplog, payload, status):
    kwargs = {"standard_logging_object": payload, "messages": ["private prompt"]}
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        asyncio.run(cache_logger(kwargs, "private response", None, None))
    assert caplog.messages == [f"litellm_cache cache_hit={status}"]


def test_tracing_flag_disables_only_langsmith_callbacks():
    settings = {
        "success_callback": ["langsmith", "other"],
        "failure_callback": ["langsmith"],
        "callbacks": ["detect_prompt_injection", "langsmith"],
    }
    config = {"litellm_settings": settings}
    configure_callbacks(config, tracing_enabled=False)
    assert settings == {
        "success_callback": ["other"],
        "failure_callback": [],
        "callbacks": ["detect_prompt_injection"],
    }


def test_tracing_flag_keeps_enabled_callbacks():
    settings = {
        "success_callback": ["langsmith"],
        "failure_callback": ["langsmith"],
        "callbacks": ["detect_prompt_injection"],
    }
    configure_callbacks({"litellm_settings": settings}, tracing_enabled=True)
    assert settings["success_callback"] == settings["failure_callback"] == ["langsmith"]
    assert settings["callbacks"] == ["detect_prompt_injection"]


@pytest.mark.parametrize(("flag", "enabled"), [("true", True), ("false", False), (None, False)])
def test_proxy_entrypoint_applies_environment_flag(tmp_path, monkeypatch, flag, enabled):
    source = tmp_path / "source.yaml"
    destination = tmp_path / "effective.yaml"
    source.write_text(yaml.safe_dump(litellm))
    monkeypatch.setattr(
        litellm_entrypoint, "Path",
        lambda value: source if value == "/app/config.yaml" else destination,
    )
    monkeypatch.setattr(litellm_entrypoint.sys, "argv", ["entrypoint", "--port", "4000"])
    calls = []
    monkeypatch.setattr(litellm_entrypoint.os, "execv", lambda path, args: calls.append((path, args)))
    if flag is None:
        monkeypatch.delenv("LANGSMITH_TRACING", raising=False)
    else:
        monkeypatch.setenv("LANGSMITH_TRACING", flag)

    litellm_entrypoint.main()

    settings = yaml.safe_load(destination.read_text())["litellm_settings"]
    assert ("langsmith" in settings["success_callback"]) is enabled
    assert ("langsmith" in settings["failure_callback"]) is enabled
    assert "prometheus" in settings["callbacks"]
    assert "prometheus" not in settings["success_callback"]
    assert "litellm_cache_log.cache_logger" in settings["success_callback"]
    assert "detect_prompt_injection" in settings["callbacks"]
    assert calls == [(
        "/app/docker/prod_entrypoint.sh",
        ["/app/docker/prod_entrypoint.sh", "--config", str(destination), "--port", "4000"],
    )]


def test_infrastructure_dashboard_includes_litellm_metrics():
    dashboard = json.loads(
        (ROOT / "monitoring" / "grafana" / "dashboards" / "infrastructure.json").read_text()
    )
    expressions = {
        target["expr"]
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    }

    assert any("litellm_cache_hits_metric_total" in expr for expr in expressions)
    assert any("litellm_cache_misses_metric_total" in expr for expr in expressions)
    assert any("litellm_proxy_failed_requests_metric_total" in expr for expr in expressions)


def test_compose_uses_the_same_tracing_flag_for_assistant_and_proxy():
    expected = "${LANGSMITH_TRACING:-false}"
    assert compose["litellm"]["environment"]["LANGSMITH_TRACING"] == expected
    for key in ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2"):
        assert compose["assistant"]["environment"][key] == expected


def test_litellm_prompt_injection_heuristics_are_enabled():
    settings = litellm["litellm_settings"]
    assert "detect_prompt_injection" in settings["callbacks"]
    assert settings["prompt_injection_params"]["heuristics_check"] is True


def test_litellm_config_has_no_ignored_top_level_keys():
    assert set(litellm) <= {"model_list", "litellm_settings", "router_settings"}


def test_local_embeddings_do_not_use_the_provider_key():
    entry = next(m for m in litellm["model_list"] if m["model_name"] == "local-embeddings")
    assert "GROQ_API_KEY" not in entry["litellm_params"]["api_key"]


def test_env_example_has_no_invalid_development_account():
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert not [line for line in lines if line.startswith("DEV_AUTH_")]


def test_env_example_disables_langsmith_tracing_by_default():
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert "LANGSMITH_TRACING=false" in lines
