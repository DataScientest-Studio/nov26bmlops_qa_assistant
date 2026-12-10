from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy
from src.prompts.prompts import free_conversation_prompt
from src.core.schemas import FreeConversationResponse
from src.memory.memory import checkpointer
from src.core.llm import llm

TOOLS = []

# Free conversation agent
# allows for open-ended dialogue with the LLM.
chat_agent = create_agent(
    model=llm,
    tools=[],
    system_prompt=free_conversation_prompt.messages[0].format(),
    response_format=ProviderStrategy(FreeConversationResponse),
    checkpointer=checkpointer,
)
