from langchain.chat_models import init_chat_model
from langchain_openai import ChatOpenAI

from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.observability.llm import (
    LLMMetricsHandler,
    configured_prices,
)
from backend.api.assistant_api.observability.metrics import metrics


def get_llm(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    if settings.proxy_url is not None and settings.proxy_key is not None:
        handler = LLMMetricsHandler(
            metrics,
            settings.litellm_model,
            configured_prices(),
            proxy_cache_enabled=True,
        )
        return ChatOpenAI(
            model=settings.litellm_model,
            base_url=f"{settings.proxy_url}/v1",
            api_key=settings.proxy_key,
            temperature=0,
            # Needed to see whether the proxy answered through a fallback model.
            include_response_headers=True,
            callbacks=[handler],
        )

    handler = LLMMetricsHandler(metrics, settings.chat_model, configured_prices())
    return init_chat_model(settings.chat_model, callbacks=[handler])


llm = get_llm()
