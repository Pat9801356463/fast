"""Register your provider's outbound SIP trunk with LiveKit and print its id.

Reads SIP_ADDRESS, SIP_NUMBER, SIP_USERNAME, SIP_PASSWORD and the LIVEKIT_* variables.
"""

import asyncio
import os

from dotenv import load_dotenv
from livekit import api


async def create() -> None:
    async with api.LiveKitAPI() as livekit:
        trunk = await livekit.sip.create_sip_outbound_trunk(
            api.CreateSIPOutboundTrunkRequest(
                trunk=api.SIPOutboundTrunkInfo(
                    name="renewal-outbound",
                    address=os.environ["SIP_ADDRESS"],
                    numbers=[os.environ["SIP_NUMBER"]],
                    auth_username=os.environ["SIP_USERNAME"],
                    auth_password=os.environ["SIP_PASSWORD"],
                )
            )
        )
    print(f"SIP_OUTBOUND_TRUNK_ID={trunk.sip_trunk_id}")


if __name__ == "__main__":
    load_dotenv()
    asyncio.run(create())
