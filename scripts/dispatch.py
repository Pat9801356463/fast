"""Create a call for a policy and dispatch it. Dry run by default: nothing rings.

Usage: python -m scripts.dispatch --policy-id 3 [--live] [--attempt 2]
"""

import argparse
import asyncio
import json
import sys

import httpx
from dotenv import load_dotenv
from livekit import api

from agent import script
from agent.backend import Backend
from agent.config import AgentSettings
from app.clock import today_ist
from app.config import get_settings


async def dispatch(policy_id: int, live: bool, attempt: int) -> int:
    settings = AgentSettings()
    async with httpx.AsyncClient(base_url=settings.backend_url, timeout=10) as client:
        response = await client.post(
            "/calls",
            headers={"Authorization": f"Bearer {get_settings().service_token}"},
            json={"policy_id": policy_id, "idempotency_key": f"manual-{policy_id}-{today_ist()}-{attempt}"},
        )
    if response.is_error:
        print(f"refused: {response.json().get('detail')}")
        return 1
    call_id = response.json()["id"]
    backend = Backend(settings.backend_url, settings.agent_token)
    context = await backend.context(call_id)
    await backend.aclose()

    print(f"call {call_id} for {context['customer']['name']}")
    print(f"greeting: {script.greeting(context, settings.agency_name)}")
    for reason in context["gate_failures"]:
        print(f"blocked: {reason}")
    if not live:
        print("dry run: nothing was dialed")
        return 0
    if context["gate_failures"]:
        return 1
    async with api.LiveKitAPI() as livekit:
        await livekit.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                agent_name=settings.agent_name,
                room=f"renewal-{call_id}",
                metadata=json.dumps({"call_id": call_id}),
            )
        )
    print("dispatched")
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy-id", type=int, required=True)
    parser.add_argument("--live", action="store_true", help="actually ring the phone")
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()
    return asyncio.run(dispatch(args.policy_id, args.live, args.attempt))


if __name__ == "__main__":
    sys.exit(main())
