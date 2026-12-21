"""The renewal agent and its tools. Tools only ask the backend, which decides."""

import logging

from livekit.agents import Agent, ChatContext, ChatMessage, RunContext, StopResponse, function_tool

from agent import script
from agent.controller import CallController
from app.services import intents

log = logging.getLogger("renewal-agent")
_UNAVAILABLE = {"ok": False, "message": "system unavailable; do not claim anything was done, offer a team member"}


class RenewalAgent(Agent):
    def __init__(self, instructions: str, controller: CallController):
        super().__init__(instructions=instructions)
        self.controller = controller
        self._caller_turns = 0

    async def _call(self, name: str, args: dict | None = None) -> dict:
        controller = self.controller
        # The backend checks confirmation against stored turns, so they must be saved first.
        controller.recorder.sync(self.session.history)
        await controller.recorder.flush()
        try:
            return await controller.backend.tool(controller.call_id, name, args)
        except Exception as exc:
            log.error("tool %s failed: %s", name, type(exc).__name__)
            return dict(_UNAVAILABLE)

    async def handle_caller_text(self, message: ChatMessage) -> bool:
        """Voicemail and opt-out are handled in code, without waiting for the LLM."""
        text = message.text_content or ""
        self._caller_turns += 1
        if self._caller_turns <= 2 and intents.is_voicemail(text):
            self.controller.recorder.add(message)
            self.controller.close("voicemail", status="voicemail")
            return True
        if intents.is_opt_out(text):
            self.controller.recorder.add(message)  # the backend sets do-not-call from this turn
            await self.controller.recorder.flush()
            self.controller.close("opt_out", line=script.CLOSINGS["opt_out"])
            return True
        return False

    async def on_user_turn_completed(self, turn_ctx: ChatContext, new_message: ChatMessage) -> None:
        if self.controller.closing or await self.handle_caller_text(new_message):
            raise StopResponse()

    @function_tool()
    async def get_customer_policy(self, context: RunContext) -> dict:
        """Get the current policy details for this customer."""
        return await self._call("get_customer_policy")

    @function_tool()
    async def get_previous_context(self, context: RunContext) -> dict:
        """Get earlier conversations and pending callbacks for this customer."""
        return await self._call("get_previous_context")

    @function_tool()
    async def schedule_callback(self, context: RunContext, day: str, time: str) -> dict:
        """Save a callback after the caller agrees to a day and time.

        Args:
            day: "today", "tomorrow", "day_after_tomorrow" or YYYY-MM-DD.
            time: 24 hour HH:MM in India time.
        """
        return await self._call("schedule_callback", {"day": day, "time": time})

    @function_tool()
    async def send_renewal_link(self, context: RunContext) -> dict:
        """Send the renewal link. Only after you asked about the link and the caller said yes."""
        return await self._call("send_renewal_link")

    @function_tool()
    async def record_price_objection(self, context: RunContext) -> dict:
        """Record that the caller finds the price too high or wants a discount."""
        return await self._call("record_price_objection")

    @function_tool()
    async def request_human_agent(self, context: RunContext, reason: str) -> dict | None:
        """Hand over to a human team member and end the call.

        Args:
            reason: Short reason in English.
        """
        result = await self._call("request_human_agent", {"reason": reason})
        if not result.get("ok"):
            return result
        self.controller.close("human_requested", line=script.CLOSINGS["human"])
        raise StopResponse()

    @function_tool()
    async def mark_do_not_call(self, context: RunContext) -> dict | None:
        """The caller asked not to be called again."""
        result = await self._call("mark_do_not_call")
        if not result.get("ok"):
            return result
        self.controller.close("opt_out", line=script.CLOSINGS["opt_out"])
        raise StopResponse()

    @function_tool()
    async def end_call(self, context: RunContext, outcome: str) -> None:
        """End the call when the conversation is over.

        Args:
            outcome: "done" or "wrong_person".
        """
        outcome = outcome if outcome == "wrong_person" else "done"
        self.controller.close(outcome, line=script.CLOSINGS[outcome])
        raise StopResponse()

    @function_tool()
    async def detected_voicemail(self, context: RunContext) -> None:
        """The call reached voicemail or a network announcement, not a person."""
        self.controller.close("voicemail", status="voicemail")
        raise StopResponse()
