"""Guard the deployment files against regressions found in review."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
litellm = yaml.safe_load((ROOT / "litellm" / "config.yaml").read_text())


def test_infrastructure_ports_are_bound_to_loopback():
    for name in ("meilisearch", "litellm", "prometheus"):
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


def test_litellm_langsmith_callbacks_are_configured():
    settings = litellm["litellm_settings"]
    assert "langsmith" in settings["success_callback"]
    assert "langsmith" in settings["failure_callback"]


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
