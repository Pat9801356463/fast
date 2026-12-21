"""Persist each turn as it happens, in order, without blocking the conversation."""

import asyncio
import logging

from livekit.agents import ChatContext, ChatMessage

log = logging.getLogger("renewal-agent")
_SPEAKER = {"user": "customer", "assistant": "agent"}


class Recorder:
    def __init__(self, backend, call_id: int, next_seq: int = 0):
        self._backend, self._call_id, self._seq = backend, call_id, next_seq
        self._seen: set[str] = set()
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None

    def add(self, message) -> None:
        if not isinstance(message, ChatMessage) or message.id in self._seen:
            return
        speaker, text = _SPEAKER.get(message.role), (message.text_content or "").strip()
        if not speaker or not text:
            return
        self._seen.add(message.id)
        self._queue.put_nowait((self._seq, speaker, text[:4000]))
        self._seq += 1
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._drain())

    def sync(self, history: ChatContext) -> None:
        for item in history.items:
            self.add(item)

    async def _drain(self) -> None:
        while not self._queue.empty():
            seq, speaker, text = self._queue.get_nowait()
            try:
                await self._backend.turn(self._call_id, seq, speaker, text)
            except Exception as exc:  # losing one line must not end the call
                log.error("turn %s of call %s not saved: %s", seq, self._call_id, type(exc).__name__)
            finally:
                self._queue.task_done()

    async def flush(self) -> None:
        await self._queue.join()
