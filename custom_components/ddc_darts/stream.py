"""Push-Kanal zum DDC-App-Server (Server-Sent Events, GET /v1/ha/stream).

Ereignisse: `hello` (verbunden), `poll` (neues Ereignis bei der Website abholen),
`light` (Lichtbefehle fürs Band), `room` (Raumlicht der Siegerehrung). Bei Abbruch neu verbinden (2 s, dann bis 60 s).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

import aiohttp

from .const import STREAM_URL, VERSION

_LOGGER = logging.getLogger(__name__)

Handler = Callable[[str, dict], Awaitable[None] | None]


class StreamClient:
    def __init__(self, session: aiohttp.ClientSession, token: str, on_event: Handler, on_state: Callable[[bool], None]):
        self._session = session
        self._token = token
        self._on_event = on_event
        self._on_state = on_state
        self._task: asyncio.Task | None = None
        self.connected = False

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self._set(False)

    def _set(self, value: bool) -> None:
        if value != self.connected:
            self.connected = value
            self._on_state(value)

    async def _loop(self) -> None:
        delay = 2
        while True:
            try:
                await self._run()
                delay = 2
            except asyncio.CancelledError:
                raise
            except _AuthError:
                _LOGGER.error("DDC Darts: Verbindungscode ungültig — Push-Kanal aus")
                self._set(False)
                return
            except Exception as err:
                _LOGGER.debug("DDC Darts: Push-Kanal unterbrochen: %s", err)
            self._set(False)
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)

    async def _run(self) -> None:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "text/event-stream"}
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=45)
        async with self._session.get(f"{STREAM_URL}?v={VERSION}", headers=headers, timeout=timeout) as resp:
            if resp.status == 401:
                raise _AuthError()
            resp.raise_for_status()
            event, data = None, []
            async for raw in resp.content:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line == "":
                    if event and data:
                        await self._dispatch(event, "\n".join(data))
                    event, data = None, []
                elif line.startswith(":"):
                    continue
                elif line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].lstrip())

    async def _dispatch(self, event: str, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except ValueError:
            return
        if event == "hello":
            self._set(True)
        res = self._on_event(event, payload if isinstance(payload, dict) else {})
        if asyncio.iscoroutine(res):
            await res


class _AuthError(Exception):
    pass
