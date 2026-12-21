"""A scripted stand-in for the LLM: each request consumes the next step."""

import json
import uuid

from livekit.agents import DEFAULT_API_CONNECT_OPTIONS, llm


class FakeLLM(llm.LLM):
    def __init__(self):
        super().__init__()
        self.steps: list = []
        self.tool_outputs: list[str] = []

    def says(self, text: str):
        self.steps.append(llm.ChoiceDelta(role="assistant", content=text))

    def calls(self, name: str, **args):
        call = llm.FunctionToolCall(name=name, arguments=json.dumps(args), call_id=uuid.uuid4().hex)
        self.steps.append(llm.ChoiceDelta(role="assistant", tool_calls=[call]))

    def chat(self, *, chat_ctx, tools=None, conn_options=DEFAULT_API_CONNECT_OPTIONS, **_):
        self.tool_outputs = [i.output for i in chat_ctx.items if i.type == "function_call_output"]
        return _Stream(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


class _Stream(llm.LLMStream):
    async def _run(self) -> None:
        delta = self._llm.steps.pop(0) if self._llm.steps else llm.ChoiceDelta(role="assistant", content="ji")
        self._event_ch.send_nowait(llm.ChatChunk(id=uuid.uuid4().hex, delta=delta))
