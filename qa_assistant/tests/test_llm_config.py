from langchain_openai import ChatOpenAI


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
