"""WLED im Heimnetz: Belegung lesen (JSON-API), Pixel senden (DDP über UDP, Port 4048),
Band freigeben und Ruhe-Preset laden."""

from __future__ import annotations

import asyncio
import re
import logging

from .board_map import BoardMap

_LOGGER = logging.getLogger(__name__)

DDP_PORT = 4048
DDP_MAX_BYTES = 1440  # 480 RGB-Pixel je Paket


def ddp_packets(frame: bytes, seq: int) -> list[bytes]:
    """Bild in DDP-Pakete teilen; nur das letzte trägt das Push-Flag (Bild anzeigen)."""
    out = []
    total = len(frame)
    offset = 0
    while True:
        chunk = frame[offset : offset + DDP_MAX_BYTES]
        last = offset + len(chunk) >= total
        flags = 0x40 | (0x01 if last else 0x00)  # Version 1, Push
        header = bytes(
            [
                flags,
                seq & 0x0F,
                0x0B,  # RGB, 8 Bit je Farbe
                0x01,  # Ausgabe/Anzeige
                (offset >> 24) & 0xFF,
                (offset >> 16) & 0xFF,
                (offset >> 8) & 0xFF,
                offset & 0xFF,
                (len(chunk) >> 8) & 0xFF,
                len(chunk) & 0xFF,
            ]
        )
        out.append(header + chunk)
        offset += len(chunk)
        if last:
            return out


class _Proto(asyncio.DatagramProtocol):
    def error_received(self, exc):  # pragma: no cover - nur Protokoll
        _LOGGER.debug("DDC Darts: UDP-Fehler %s", exc)


class DdpSender:
    def __init__(self, host: str):
        self.host = host
        self._transport: asyncio.DatagramTransport | None = None
        self._seq = 0

    async def send(self, frame: bytes) -> None:
        if self._transport is None or self._transport.is_closing():
            loop = asyncio.get_running_loop()
            self._transport, _ = await loop.create_datagram_endpoint(_Proto, remote_addr=(self.host, DDP_PORT))
        # Folgenummer 0 = „nicht benutzt“: WLED verwirft sonst nach einem Neustart der Integration
        # Bilder, deren Nummer kleiner ist als die zuletzt gesehene.
        for pkt in ddp_packets(frame, 0):
            self._transport.sendto(pkt)

    def close(self) -> None:
        if self._transport:
            self._transport.close()
        self._transport = None


LAYOUT_PRESET_RE = re.compile(r"dart\s*-?\s*feld|ddc\s*-?\s*feld", re.IGNORECASE)


def layout_preset(presets: dict) -> tuple[str | None, list[dict]]:
    """Preset mit der Feldaufteilung (Name enthält „Dartfelder“ bzw. „DDC Felder“)."""
    for pid, p in (presets or {}).items():
        if pid == "0" or not isinstance(p, dict):
            continue
        name = str(p.get("n") or "")
        segs = p.get("seg")
        if LAYOUT_PRESET_RE.search(name) and isinstance(segs, list):
            return name, [s for s in segs if isinstance(s, dict) and s.get("stop", 0) > s.get("start", 0)]
    return None, []


def clean_host(host: str) -> str:
    """Adresse wie eingetippt bereinigen: „http://192.168.1.50/“ → „192.168.1.50“."""
    h = (host or "").strip()
    h = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", h)
    return h.split("/", 1)[0].strip()


class WledClient:
    """JSON-API von WLED über eine aiohttp-Sitzung (in HA: async_get_clientsession)."""

    def __init__(self, session, host: str):
        self._session = session
        self.host = clean_host(host)

    @property
    def base(self) -> str:
        return f"http://{self.host}"

    async def board(self, angle_offset: float = 0.0) -> BoardMap:
        """Belegung lesen: zuerst aus dem Preset „Dartfelder“ (dann darf das Band im Alltag ein
        einziges Segment mit Effekt über alles haben), sonst aus dem aktuellen Zustand."""
        async with self._session.get(f"{self.base}/json", timeout=_timeout()) as resp:
            data = await resp.json(content_type=None)
        count = int(data.get("info", {}).get("leds", {}).get("count", 0))
        try:
            async with self._session.get(f"{self.base}/presets.json", timeout=_timeout()) as resp:
                presets = await resp.json(content_type=None)
        except Exception as err:
            _LOGGER.debug("DDC Darts: Presets nicht lesbar: %s", err)
            presets = {}
        name, segs = layout_preset(presets)
        if segs:
            board = BoardMap(count, segs, angle_offset)
            if board.complete:
                board.source = f"Preset „{name}“"
                return board
        board = BoardMap(count, data.get("state", {}).get("seg", []), angle_offset)
        board.source = "aktueller Zustand"
        return board

    async def get_state(self) -> dict:
        async with self._session.get(f"{self.base}/json/state", timeout=_timeout()) as resp:
            return await resp.json(content_type=None)

    async def post_state(self, body: dict) -> None:
        async with self._session.post(f"{self.base}/json/state", json=body, timeout=_timeout()) as resp:
            await resp.read()

    async def idle(self, preset: int) -> None:
        """Echtzeit beenden; mit Preset > 0 dieses laden."""
        body: dict = {"live": False}
        if preset and preset > 0:
            body["ps"] = int(preset)
        async with self._session.post(f"{self.base}/json/state", json=body, timeout=_timeout()) as resp:
            await resp.read()


def _timeout():
    import aiohttp

    return aiohttp.ClientTimeout(total=5)
