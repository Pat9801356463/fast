"""Text-mode conversation with the real prompt, tools and backend. No telephony or audio.

Usage: python -m scripts.chat --call-id 1
Needs the backend running and an LLM key. Tools really change data, so use seeded customers.
"""

import argparse
import asyncio

from dotenv import load_dotenv
from livekit.agents import AgentSession, ChatMessage

from agent import script
from agent.backend import Backend
from agent.config import AgentSettings
from agent.session import build_call, build_llm


async def chat(call_id: int) -> None:
    settings = AgentSettings()
    backend = Backend(settings.backend_url, settings.agent_token)
    context = await backend.context(call_id)

    async def hang_up() -> None:
        print("[call ended]")

    async with build_llm(settings) as llm, AgentSession(llm=llm) as session:
        agent, controller, _ = build_call(session, backend, context, settings, hang_up)
        printed: set[str] = set()

        def show(item) -> None:
            if isinstance(item, ChatMessage) and item.role == "assistant" and item.id not in printed:
                printed.add(item.id)
                print(f"agent> {item.text_content}")

        session.on("conversation_item_added", lambda event: show(event.item))
        await session.start(agent=agent)
        await session.say(script.greeting(context, settings.agency_name))
        while not controller.closing:
            text = (await asyncio.to_thread(input, "you> ")).strip()
            if not text or text == "/quit":
                break
            message = ChatMessage(role="user", content=[text])
            if not await agent.handle_caller_text(message):
                await session.run(user_input=text)
        if controller.closing:
            await controller.ended.wait()
        await controller.finalize("completed", "text_chat")
    await backend.aclose()


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--call-id", type=int, required=True)
    asyncio.run(chat(parser.parse_args().call_id))


if __name__ == "__main__":
    main()
