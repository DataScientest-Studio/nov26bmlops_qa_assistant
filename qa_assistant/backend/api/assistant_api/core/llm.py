import os
from dotenv import load_dotenv
from langchain.chat_models import init_chat_model
from langchain_openai import ChatOpenAI

load_dotenv()


def get_llm():
    proxy_url = os.getenv("PROXY_URL", "").strip()
    proxy_key = os.getenv("PROXY_KEY", "").strip()
    if proxy_url and proxy_key:
        model_name = os.getenv(
            "LITELLM_MODEL",
            os.getenv("CHAT_MODEL", "groq-gpt-oss"),
        )
        return ChatOpenAI(
            model=model_name,
            base_url=f"{proxy_url.rstrip('/')}/v1",
            api_key=proxy_key,
            temperature=0,
        )

    model_name = os.getenv("CHAT_MODEL", "groq:openai/gpt-oss-120b")
    return init_chat_model(model_name)


llm = get_llm()
