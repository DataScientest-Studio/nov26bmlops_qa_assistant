import os
from dotenv import load_dotenv
from langchain.chat_models import init_chat_model
from src.observability.llm import LLMMetricsHandler, configured_prices
from src.observability.metrics import metrics

load_dotenv()


def get_llm():
    model_name = os.getenv("CHAT_MODEL", "groq:openai/gpt-oss-120b")
    handler = LLMMetricsHandler(metrics, model_name, configured_prices())
    return init_chat_model(model_name, callbacks=[handler])


llm = get_llm()
