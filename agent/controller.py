"""Call lifecycle: fixed goodbyes, silence, maximum duration, and one final status."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from agent import script

log = logging.getLogger("renewal-agent")


class SilenceMonitor:
    """Quiet time while nobody is talking: first nudge, then give up."""

    def __init__(self, timeout: float, clock: Callable[[], float] = time.monotonic):
        self.timeout, self._clock = timeout, clock
        self._since, self._nudged, self._busy = clock(), False, False

    def busy(self, value: bool) -> None:
        self._busy, self._since = value, self._clock()

    def heard_caller(self) -> None:
        self._nudged, self._since = False, self._clock()

    def poll(self) -> str | None:
        if self._busy or self._clock() - self._since < self.timeout:
            return None
        self._since = self._clock()
        if self._nudged:
            return "hangup"
        self._nudged = True
        return "nudge"


class CallController:
    def __init__(
        self,
        *,
        backend,
        recorder,
        session,
        call_id: int,
        hang_up: Callable[[], Awaitable[None]],
        hangup_delay: float = 1.0,
    ):
        self.backend, self.recorder, self.session, self.call_id = backend, recorder, session, call_id
        self._hang_up, self._delay = hang_up, hangup_delay
        self.closing = False
        self.ended = asyncio.Event()
        self._finalized = False
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def close(self, reason: str, *, line: str | None = None, status: str = "completed") -> None:
        """Say a fixed last line (if any), let the audio finish, then hang up. Runs once.

        Returns immediately: a tool that waited for speech here would deadlock.
        """
        if self.closing:
            return
        self.closing = True
        speech = self.session.say(line, allow_interruptions=False) if line else None
        self.spawn(self._finish(speech, status, reason))

    async def _finish(self, speech, status: str, reason: str) -> None:
        try:
            if speech is not None:
                await asyncio.wait_for(speech.wait_for_playout(), timeout=15)
                await asyncio.sleep(self._delay)
        except Exception as exc:
            log.warning("closing line failed: %s", type(exc).__name__)
        try:
            await self.finalize(status, reason)
        finally:
            await self._hang_up()
            self.ended.set()

    async def finalize(self, status: str = "completed", reason: str = "disconnected") -> None:
        if self._finalized:
            return
        self._finalized = True
        try:
            self.recorder.sync(self.session.history)
            await asyncio.wait_for(self.recorder.flush(), timeout=10)
            await self.backend.status(self.call_id, status, reason)
        except Exception as exc:
            log.error("could not finalize call %s: %s", self.call_id, type(exc).__name__)

    async def watch(self, monitor: SilenceMonitor, max_seconds: float) -> None:
        started = time.monotonic()
        while not self.closing:
            await asyncio.sleep(0.25)
            if time.monotonic() - started >= max_seconds:
                self.session.interrupt(force=True)
                self.close("max_duration", line=script.CLOSINGS["max_duration"])
            elif (action := monitor.poll()) == "nudge":
                self.session.say(script.NUDGE)
            elif action == "hangup":
                self.close("silence", line=script.CLOSINGS["silence"])
