from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy
from src.prompts.prompts import test_explanation_prompt
from src.core.schemas import TestExplanationResult
from src.memory.memory import checkpointer
from src.core.llm import llm

TOOLS = []

# Free conversation agent
# allows for open-ended dialogue with the LLM.
explain_agent = create_agent(
    model=llm,
    tools=[],
    system_prompt=test_explanation_prompt.messages[0].format(),
    response_format=ProviderStrategy(TestExplanationResult),
    checkpointer=checkpointer,
)
