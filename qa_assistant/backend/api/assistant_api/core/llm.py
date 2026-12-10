from langchain.chat_models import init_chat_model
from langchain_openai import ChatOpenAI

from backend.api.assistant_api.core.config import Settings


def get_llm():
    settings = Settings.from_env()
    if settings.proxy_url is not None and settings.proxy_key is not None:
        return ChatOpenAI(
            model=settings.litellm_model,
            base_url=f"{settings.proxy_url}/v1",
            api_key=settings.proxy_key,
            temperature=0,
        )

    return init_chat_model(settings.chat_model)


llm = get_llm()
