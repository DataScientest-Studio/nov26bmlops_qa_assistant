import pytest
from langchain_openai import ChatOpenAI
from pydantic import ValidationError


def test_get_llm_uses_litellm_proxy(monkeypatch):
    monkeypatch.setenv("PROXY_URL", "http://litellm:4000/")
    monkeypatch.setenv("PROXY_KEY", "test-proxy-key")
    monkeypatch.setenv("LITELLM_MODEL", "groq-gpt-oss")

    from backend.api.assistant_api.core.llm import get_llm

    llm = get_llm()

    assert isinstance(llm, ChatOpenAI)
    assert llm.model_name == "groq-gpt-oss"
    assert llm.openai_api_base == "http://litellm:4000/v1"


def test_get_llm_falls_back_to_provider_model(monkeypatch):
    monkeypatch.delenv("PROXY_URL", raising=False)
    monkeypatch.delenv("PROXY_KEY", raising=False)
    monkeypatch.setenv("CHAT_MODEL", "groq:openai/gpt-oss-120b")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")

    from backend.api.assistant_api.core.llm import get_llm

    llm = get_llm()

    assert llm.model_name == "openai/gpt-oss-120b"


@pytest.mark.parametrize(
    "values",
    [
        {"proxy_url": "http://litellm:4000"},
        {"proxy_key": "test-key"},
        {"proxy_url": "http://litellm:4000", "proxy_key": " "},
        {"proxy_url": "not-a-url", "proxy_key": "test-key"},
        {"meili_url": "http://meilisearch:7700"},
        {"redis_url": "http://redis:6379"},
        {"embed_dim": 0},
    ],
)
def test_invalid_settings_are_rejected(values):
    from backend.api.assistant_api.core.config import Settings

    with pytest.raises(ValidationError):
        Settings.model_validate(values)


@pytest.mark.parametrize("missing", ["PROXY_URL", "PROXY_KEY"])
def test_incomplete_proxy_configuration_does_not_fall_back(monkeypatch, missing):
    from backend.api.assistant_api.core.llm import get_llm

    monkeypatch.setenv("PROXY_URL", "http://litellm:4000")
    monkeypatch.setenv("PROXY_KEY", "test-key")
    monkeypatch.delenv(missing)
    with pytest.raises(ValidationError, match="PROXY_URL and PROXY_KEY must both be set"):
        get_llm()


def test_settings_validate_environment_without_exposing_secrets(monkeypatch):
    from backend.api.assistant_api.core.config import Settings

    monkeypatch.setenv("PROXY_KEY", "sensitive-test-key")
    monkeypatch.setenv("EMBED_DIM", "invalid")
    with pytest.raises(ValidationError) as error:
        Settings.from_env()
    assert "sensitive-test-key" not in str(error.value)
    assert "embed_dim" in str(error.value)
