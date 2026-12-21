"""Das LED-Band an der Scheibe: Belegung, Ausgabe, Ruhezustand an einem Ort.

Ausgabe über WLED-Segmente mit WLED-eigenen Effekten (segments.py) — Einzelbilder per DDP
(renderer.py) ruckelten über WLAN (Test 2026-12-21) und bleiben nur als Reserve im Code.
"""

from __future__ import annotations

import logging

from .board_map import BoardMap
from .segments import SegmentRenderer
from .wled import WledClient

_LOGGER = logging.getLogger(__name__)


class Band:
    def __init__(self, session, host: str, idle_preset: int = 0, angle_offset: float = 0.0):
        self.host = host
        self.idle_preset = int(idle_preset or 0)
        self.angle_offset = float(angle_offset or 0.0)
        self.client = WledClient(session, host)
        self.board = BoardMap(0, [], self.angle_offset)
        self.renderer = SegmentRenderer(self.board, self.client.post_state, self.client.get_state, self.idle_preset)
        self.error: str | None = None

    async def load(self) -> bool:
        try:
            self.board = await self.client.board(self.angle_offset)
            self.renderer.set_board(self.board)
            self.error = None if self.board.complete else f"nur {len(self.board.spans)} von 20 Feldern gefunden"
            _LOGGER.info("DDC Darts: Band %s mit %s LEDs, %s Felder (%s)", self.host, self.board.led_count, len(self.board.spans), self.board.source)
            return self.board.led_count > 0
        except Exception as err:
            self.error = f"WLED nicht erreichbar: {err}"
            _LOGGER.warning("DDC Darts: %s", self.error)
            return False

    async def light(self, cmds: list[dict]) -> None:
        # Kalibrieren liest die Belegung neu (geänderte Grenzen im Preset sofort übernehmen).
        if self.board.led_count == 0 or any(c.get("op") == "calibrate" for c in cmds):
            if not await self.load():
                return
        await self.renderer.apply(cmds)

    def info(self) -> dict:
        return {"host": self.host, "idle_preset": self.idle_preset, "error": self.error, "output": "segmente", **self.board.info()}

    async def close(self) -> None:
        await self.renderer.stop()
