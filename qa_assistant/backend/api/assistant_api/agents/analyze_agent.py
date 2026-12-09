import os
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy
from backend.api.assistant_api.prompts.prompts import code_analysis_prompt
from backend.api.assistant_api.core.schemas import CodeAnalysisResult
from backend.api.assistant_api.memory.memory import checkpointer

load_dotenv()

TOOLS = []

# Analyze agent
# responsible for analyzing code and providing structured feedback.
analyze_agent = create_agent(
    model=os.getenv("CHAT_MODEL", "groq:openai/gpt-oss-120b"),
    tools=[],
    system_prompt=code_analysis_prompt.messages[0].format(),
    response_format=ProviderStrategy(CodeAnalysisResult),
    checkpointer=checkpointer,
)
