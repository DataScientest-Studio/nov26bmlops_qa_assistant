from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy
from src.prompts.prompts import code_analysis_prompt
from src.core.schemas import CodeAnalysisResult
from src.memory.memory import checkpointer
from src.core.llm import llm

TOOLS = []

# Free conversation agent
# allows for open-ended dialogue with the LLM.
analyze_agent = create_agent(
    model=llm,
    tools=[],
    system_prompt=code_analysis_prompt.messages[0].format(),
    response_format=ProviderStrategy(CodeAnalysisResult),
    checkpointer=checkpointer,
)
