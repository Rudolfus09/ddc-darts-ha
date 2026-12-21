"""Das LED-Band an der Scheibe: Belegung, Ausgabe, Ruhe-Preset an einem Ort."""

from __future__ import annotations

import logging

from .board_map import BoardMap
from .renderer import Renderer
from .wled import DdpSender, WledClient

_LOGGER = logging.getLogger(__name__)


class Band:
    def __init__(self, session, host: str, idle_preset: int = 0, angle_offset: float = 0.0):
        self.host = host
        self.idle_preset = int(idle_preset or 0)
        self.angle_offset = float(angle_offset or 0.0)
        self.client = WledClient(session, host)
        self.sender = DdpSender(host)
        self.board = BoardMap(0, [], self.angle_offset)
        self.renderer = Renderer(self.board, self.sender.send, self._idle)
        self.error: str | None = None

    async def load(self) -> bool:
        try:
            self.board = await self.client.board(self.angle_offset)
            self.renderer.set_board(self.board)
            self.error = None if self.board.complete else f"nur {len(self.board.spans)} von 20 Feldern gefunden"
            _LOGGER.info("DDC Darts: Band %s mit %s LEDs, %s Felder", self.host, self.board.led_count, len(self.board.spans))
            return self.board.led_count > 0
        except Exception as err:
            self.error = f"WLED nicht erreichbar: {err}"
            _LOGGER.warning("DDC Darts: %s", self.error)
            return False

    async def light(self, cmds: list[dict]) -> None:
        # Kalibrieren liest die Segmente neu (geänderte Grenzen im WLED sofort übernehmen).
        if self.board.led_count == 0 or any(c.get("op") == "calibrate" for c in cmds):
            if not await self.load():
                return
        await self.renderer.apply(cmds)

    async def _idle(self) -> None:
        await self.client.idle(self.idle_preset)

    def info(self) -> dict:
        return {"host": self.host, "idle_preset": self.idle_preset, "error": self.error, **self.board.info()}

    async def close(self) -> None:
        await self.renderer.stop()
        self.sender.close()
