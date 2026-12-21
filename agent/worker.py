"""LiveKit worker that places one outbound call per dispatch.

Run: python -m agent.worker dev    (or "start" in production)
"""

import json
import logging

from dotenv import load_dotenv
from livekit import api
from livekit.agents import JobContext, WorkerOptions, cli, room_io

from agent import script
from agent.backend import Backend
from agent.config import AgentSettings
from agent.session import build_call, voice_session

load_dotenv()
log = logging.getLogger("renewal-agent")
CALLEE = "callee"
# SIP codes meaning the person did not take the call.
_NOT_ANSWERED = {"408", "480", "486", "487", "600", "603"}


async def entrypoint(ctx: JobContext) -> None:
    settings = AgentSettings()
    call_id = int(json.loads(ctx.job.metadata)["call_id"])
    backend = Backend(settings.backend_url, settings.agent_token)
    if not settings.sip_outbound_trunk_id:
        log.error("SIP_OUTBOUND_TRUNK_ID is not set")
        await backend.aclose()
        return
    await ctx.connect()
    try:
        context = await backend.claim(call_id)  # runs every dialing gate
    except Exception as exc:
        detail = getattr(getattr(exc, "response", None), "text", type(exc).__name__)
        log.warning("call %s not dialed: %s", call_id, detail)
        await backend.aclose()
        ctx.shutdown(reason="not claimed")
        return

    async def hang_up() -> None:
        try:
            await ctx.api.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
        except Exception as exc:
            log.warning("could not delete room: %s", type(exc).__name__)
        ctx.shutdown(reason="call ended")

    session = voice_session(settings)
    agent, controller, monitor = build_call(session, backend, context, settings, hang_up)

    async def on_shutdown() -> None:
        # One callback, because LiveKit runs separate callbacks concurrently.
        await controller.finalize("completed", "disconnected")
        await backend.aclose()

    # Registered before dialing so every exit path records a status.
    ctx.add_shutdown_callback(on_shutdown)

    await session.start(
        agent=agent,
        room=ctx.room,
        room_options=room_io.RoomOptions(participant_identity=CALLEE, delete_room_on_close=False),
    )
    try:
        await ctx.api.sip.create_sip_participant(
            api.CreateSIPParticipantRequest(
                room_name=ctx.room.name,
                sip_trunk_id=settings.sip_outbound_trunk_id,
                sip_call_to=context["customer"]["phone"],
                participant_identity=CALLEE,
                wait_until_answered=True,
            )
        )
        await ctx.wait_for_participant(identity=CALLEE)
    except Exception as exc:
        sip = str(getattr(exc, "metadata", {}).get("sip_status_code", ""))
        status = "no_answer" if sip in _NOT_ANSWERED else "failed"
        await controller.finalize(status, f"sip_{sip or type(exc).__name__}")
        await hang_up()
        return

    def on_left(participant) -> None:
        if participant.identity == CALLEE:
            controller.spawn(hang_up())

    ctx.room.on("participant_disconnected", on_left)
    await backend.status(call_id, "in_progress")
    session.say(script.greeting(context, settings.agency_name), allow_interruptions=False)
    monitor.busy(True)
    controller.spawn(controller.watch(monitor, settings.max_call_seconds))


def main() -> None:
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, agent_name=AgentSettings().agent_name))


if __name__ == "__main__":
    main()
