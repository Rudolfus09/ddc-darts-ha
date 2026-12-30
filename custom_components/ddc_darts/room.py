"""Raumlicht der Siegerehrung (ab 2.4): die App steuert die Lampen direkt über den Push-Kanal.

Anders als die Effekte der Live-Regeln (light_controller.py) gibt es keine feste Dauer: `start` merkt
sich den Zustand der Lampen, `set` stellt sie um, `end` stellt den gemerkten Zustand wieder her.
Bleibt `end` aus (Gerät aus, kein Netz), geschieht das nach zehn Minuten von selbst.
"""

from __future__ import annotations

import asyncio
import logging

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

SCENE = "ddc_darts_room_restore"
MAX_SECONDS = 600


def _rgb(color) -> list[int]:
    if isinstance(color, str):
        h = color.lstrip("#")
        return [int(h[i : i + 2], 16) for i in (0, 2, 4)]
    return [int(c) for c in color]


class RoomLight:
    def __init__(self, hass: HomeAssistant, lights: list[str]):
        self._hass = hass
        self._lights = lights
        self._active = False
        self._watchdog: asyncio.Task | None = None
        # Befehle streng nacheinander: Merken muss fertig sein, bevor die erste Farbe kommt.
        self._lock = asyncio.Lock()

    @property
    def active(self) -> bool:
        return self._active

    async def run(self, cmds: list[dict]) -> None:
        if not self._lights:
            return
        async with self._lock:
            for cmd in cmds:
                try:
                    op = cmd.get("op")
                    if op == "start":
                        await self._start()
                    elif op == "set":
                        await self._start()
                        await self._set(cmd)
                    elif op == "end":
                        await self._end()
                except Exception as err:
                    _LOGGER.error("DDC Darts: Raumlicht: %s", err)

    async def _start(self) -> None:
        if self._active:
            return
        await self._hass.services.async_call(
            "scene", "create", {"scene_id": SCENE, "snapshot_entities": self._lights}, blocking=True
        )
        self._active = True
        self._watchdog = self._hass.async_create_background_task(self._timeout(), "ddc_darts_room")

    async def _set(self, cmd: dict) -> None:
        level = int(cmd.get("level", 100))
        data: dict = {"entity_id": self._lights}
        transition = cmd.get("transition")
        if transition:
            data["transition"] = transition / 1000
        if level <= 0:
            await self._hass.services.async_call("light", "turn_off", data)
            return
        data["brightness"] = max(1, round(level * 255 / 100))
        data["rgb_color"] = _rgb(cmd["color"])
        # Nicht abwarten: eine träge Lampe soll die nächsten Befehle nicht aufhalten.
        await self._hass.services.async_call("light", "turn_on", data)

    async def _end(self) -> None:
        if self._watchdog and self._watchdog is not asyncio.current_task():
            self._watchdog.cancel()
        self._watchdog = None
        if not self._active:
            return
        self._active = False
        await self._hass.services.async_call("scene", "turn_on", {"entity_id": f"scene.{SCENE}"})

    async def _timeout(self) -> None:
        await asyncio.sleep(MAX_SECONDS)
        _LOGGER.info("DDC Darts: Raumlicht nach %s s ohne Ende zurückgestellt", MAX_SECONDS)
        async with self._lock:
            await self._end()

    async def close(self) -> None:
        async with self._lock:
            await self._end()
