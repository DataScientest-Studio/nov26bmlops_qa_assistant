import os
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy
from backend.api.assistant_api.prompts.prompts import test_explanation_prompt
from backend.api.assistant_api.core.schemas import TestExplanationResult
from backend.api.assistant_api.memory.memory import checkpointer

load_dotenv()

TOOLS = []

# Explain agent
# responsible for providing explanations and insights about tests.
explain_agent = create_agent(
    model=os.getenv("CHAT_MODEL", "groq:openai/gpt-oss-120b"),
    tools=[],
    system_prompt=test_explanation_prompt.messages[0].format(),
    response_format=ProviderStrategy(TestExplanationResult),
    checkpointer=checkpointer,
)
