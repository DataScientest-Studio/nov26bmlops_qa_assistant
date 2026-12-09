import os
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy
from backend.api.assistant_api.prompts.prompts import unit_test_generation_prompt
from backend.api.assistant_api.core.schemas import GeneratedTestResult
from backend.api.assistant_api.memory.memory import checkpointer

load_dotenv()

TOOLS = []

# Generate agent
# responsible for generating unit tests based on the provided code.
generate_agent = create_agent(
    model=os.getenv("CHAT_MODEL", "groq:openai/gpt-oss-120b"),
    tools=[],
    system_prompt=unit_test_generation_prompt.messages[0].format(),
    response_format=ProviderStrategy(GeneratedTestResult),
    checkpointer=checkpointer,
)
