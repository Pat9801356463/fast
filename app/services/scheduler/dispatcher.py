"""Handing a queued call to the voice worker.

Handing the same call over twice is harmless: the worker claims a call exactly once (queued to dialing
under a row lock), so the second job finds it taken and never dials. That is why a failed or uncertain
hand-over is simply retried, while creating two calls for one reminder is prevented by a unique key.
"""

import asyncio
import json
import logging
from typing import Protocol

from app.config import Settings

log = logging.getLogger(__name__)


class Dispatcher(Protocol):
    def dispatch(self, call_ids: list[int]) -> dict[int, str | None]:
        """Returns an error code for each call that could not be handed over, None for each that was."""


class RecordingDispatcher:
    """Dry runs, tests and simulations: remembers what it was given and rings nothing."""

    def __init__(self, fail: set[int] | None = None):
        self.sent: list[int] = []
        self.fail = fail or set()

    def dispatch(self, call_ids: list[int]) -> dict[int, str | None]:
        results: dict[int, str | None] = {}
        for call_id in call_ids:
            results[call_id] = "refused" if call_id in self.fail else None
            if results[call_id] is None:
                self.sent.append(call_id)
        return results


class LiveKitDispatcher:
    """Creates a LiveKit agent dispatch per call. The worker then claims the call and dials."""

    def __init__(self, agent_name: str):
        from livekit import api  # imported here so the API image does not need LiveKit

        self._api, self._agent_name = api, agent_name

    def dispatch(self, call_ids: list[int]) -> dict[int, str | None]:
        return asyncio.run(self._send(call_ids))

    async def _send(self, call_ids: list[int]) -> dict[int, str | None]:
        results: dict[int, str | None] = {}
        async with self._api.LiveKitAPI() as lk:
            for call_id in call_ids:
                try:
                    await lk.agent_dispatch.create_dispatch(
                        self._api.CreateAgentDispatchRequest(
                            agent_name=self._agent_name,
                            room=f"renewal-{call_id}",
                            metadata=json.dumps({"call_id": call_id}),
                        )
                    )
                    results[call_id] = None
                except Exception as exc:  # the class name only: messages can carry URLs and keys
                    log.warning("dispatch of call %s failed: %s", call_id, type(exc).__name__)
                    results[call_id] = type(exc).__name__
        return results


def build_dispatcher(settings: Settings, persist: bool) -> Dispatcher:
    """A real dispatcher only when the scheduler is live. Anything else can never ring a phone."""
    if persist and settings.scheduler_mode == "live":
        return LiveKitDispatcher(settings.agent_name)
    return RecordingDispatcher()
