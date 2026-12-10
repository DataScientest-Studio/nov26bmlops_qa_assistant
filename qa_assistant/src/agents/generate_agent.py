from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy
from src.prompts.prompts import unit_test_generation_prompt
from src.core.schemas import GeneratedTestResult
from src.memory.memory import checkpointer
from src.core.llm import llm

TOOLS = []

# Free conversation agent
# allows for open-ended dialogue with the LLM.
generate_agent = create_agent(
    model=llm,
    tools=[],
    system_prompt=unit_test_generation_prompt.messages[0].format(),
    response_format=ProviderStrategy(GeneratedTestResult),
    checkpointer=checkpointer,
)
