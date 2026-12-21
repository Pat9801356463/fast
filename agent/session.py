"""Wire one call: providers, session events, controller. Shared by the phone worker and text chat."""

import logging

from livekit.agents import AgentSession

from agent import script
from agent.assistant import RenewalAgent
from agent.config import AgentSettings
from agent.controller import CallController, SilenceMonitor
from agent.recorder import Recorder
from app.clock import today_ist

log = logging.getLogger("renewal-agent")


def build_llm(settings: AgentSettings):
    if settings.llm_provider == "openai":
        from livekit.plugins import openai

        return openai.LLM(model=settings.llm_model)
    if settings.llm_provider == "sarvam":
        from livekit.plugins import sarvam

        return sarvam.LLM(model=settings.llm_model)
    raise ValueError("LLM_PROVIDER must be sarvam or openai")


def voice_session(settings: AgentSettings) -> AgentSession:
    from livekit.plugins import sarvam

    # Settings follow Sarvam's LiveKit guide: its STT detects turns, so no local VAD.
    return AgentSession(
        stt=sarvam.STT(language="unknown", model=settings.stt_model, mode="codemix"),
        llm=build_llm(settings),
        tts=sarvam.TTS(target_language_code="hi-IN", model=settings.tts_model, speaker=settings.tts_speaker),
        vad=None,
        turn_handling={"turn_detection": "stt", "endpointing": {"min_delay": 0.25}},
        user_away_timeout=None,
    )


def build_call(session: AgentSession, backend, context: dict, settings: AgentSettings, hang_up):
    recorder = Recorder(backend, context["call_id"], context["next_seq"])
    controller = CallController(
        backend=backend,
        recorder=recorder,
        session=session,
        call_id=context["call_id"],
        hang_up=hang_up,
        hangup_delay=settings.hangup_delay_seconds,
    )
    agent = RenewalAgent(script.instructions(context, settings.agency_name, today_ist()), controller)
    monitor = SilenceMonitor(settings.silence_seconds)

    @session.on("conversation_item_added")
    def on_item(event):
        recorder.add(event.item)
        metrics = getattr(event.item, "metrics", None)
        if metrics:
            timings = {k: round(v, 3) for k, v in metrics.items() if isinstance(v, float) and v < 1e6}
            log.info("latency call=%s %s", context["call_id"], timings)

    @session.on("agent_state_changed")
    def on_agent_state(event):
        monitor.busy(event.new_state in ("speaking", "thinking", "initializing"))

    @session.on("user_state_changed")
    def on_user_state(event):
        if event.new_state == "speaking":
            monitor.heard_caller()
            monitor.busy(True)
        else:
            monitor.busy(False)

    return agent, controller, monitor
