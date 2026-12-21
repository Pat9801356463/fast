"""HTTP client for the backend. The worker never touches the database."""

import asyncio

import httpx


class Backend:
    def __init__(self, base_url: str, token: str, transport: httpx.AsyncBaseTransport | None = None):
        self._client = httpx.AsyncClient(
            base_url=base_url, headers={"Authorization": f"Bearer {token}"}, timeout=5, transport=transport
        )

    async def _send(self, method: str, path: str, body: dict | None = None, retries: int = 2) -> dict:
        for attempt in range(retries + 1):
            try:
                response = await self._client.request(method, path, json=body)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPError as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if attempt == retries or (status is not None and status < 500):
                    raise
                await asyncio.sleep(0.2 * (attempt + 1))
        raise AssertionError("unreachable")

    async def context(self, call_id: int) -> dict:
        return await self._send("GET", f"/agent/calls/{call_id}/context")

    async def claim(self, call_id: int) -> dict:
        # No retry: a claim that may have succeeded must not lead to a second dial.
        return await self._send("POST", f"/agent/calls/{call_id}/claim", retries=0)

    async def turn(self, call_id: int, seq: int, speaker: str, text: str) -> None:
        await self._send("POST", f"/agent/calls/{call_id}/turns", {"seq": seq, "speaker": speaker, "text": text})

    async def status(self, call_id: int, status: str, reason: str | None = None) -> None:
        await self._send("POST", f"/agent/calls/{call_id}/status", {"status": status, "ended_reason": reason})

    async def tool(self, call_id: int, name: str, args: dict | None = None) -> dict:
        return await self._send("POST", f"/agent/calls/{call_id}/tools/{name}", args)

    async def aclose(self) -> None:
        await self._client.aclose()
