"""Lichtbefehle → Pixelbilder (ohne Home-Assistant-Abhängigkeiten).

Der DDC-Server schickt kurze Befehle (fill, flash, sweep, pixels, …); hier entstehen daraus
Ebenen, die je Bild übereinandergelegt werden. Gesendet wird über einen Rückruf `send(frame)`
(DDP an WLED), solange DDC das Band führt; danach `idle()` → Ruhe-Preset.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

from .board_map import BoardMap

_LOGGER = logging.getLogger(__name__)

FPS = 40
KEEPALIVE_S = 0.5  # WLED verlässt den Echtzeitmodus nach 2,5 s ohne Bild (WLAN verliert mal ein Paket)
AUTO_IDLE_S = 15 * 60  # ohne Befehl so lange → Ruhe-Preset (Spiel abgebrochen, Verbindung weg)

RGB = tuple[int, int, int]


def to_rgb(c) -> RGB:
    if isinstance(c, str):
        c = c.lstrip("#")
        return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))
    r, g, b = c
    return (int(r), int(g), int(b))


class Layer:
    def __init__(self, kind: str, leds: list[int], t0: float, cmd: dict, colors: list[RGB] | None = None):
        self.kind = kind
        self.id = cmd.get("layer")
        self.leds = leds
        self.t0 = t0
        self.cmd = cmd
        self.color = to_rgb(cmd["color"]) if "color" in cmd else (0, 0, 0)
        self.colors = colors
        ms = cmd.get("ms")
        self.end: float | None = t0 + ms / 1000.0 if kind in ("fill", "pixels") and ms else None
        if kind == "flash":
            on, off, times = cmd.get("on", 150), cmd.get("off", 150), cmd.get("times", 2)
            self.end = t0 + times * (on + off) / 1000.0
        if kind == "sweep":
            passes = cmd.get("repeat", 1) * (2 if cmd.get("bounce") else 1)
            self.end = t0 + passes * cmd.get("ms", 1000) / 1000.0
        if kind == "calibrate":
            self.end = t0 + 60.0

    def done(self, t: float) -> bool:
        return self.end is not None and t >= self.end

    @property
    def animated(self) -> bool:
        return self.kind in ("flash", "sweep") or self.end is not None

    def paint(self, frame: bytearray, t: float) -> None:
        dt = (t - self.t0) * 1000.0
        if self.kind in ("fill",):
            _paint(frame, self.leds, self.color)
        elif self.kind in ("pixels", "calibrate"):
            for led, c in zip(self.leds, self.colors or []):
                _set(frame, led, c)
        elif self.kind == "flash":
            on, off = self.cmd.get("on", 150), self.cmd.get("off", 150)
            period = max(1, on + off)
            _paint(frame, self.leds, self.color if dt % period < on else (0, 0, 0))
        elif self.kind == "sweep":
            n = len(self.leds)
            if n == 0:
                return
            dur = max(1, self.cmd.get("ms", 1000))
            width = min(n, self.cmd.get("width", 3))
            k = int(dt // dur)
            p = (dt % dur) / dur
            if self.cmd.get("bounce") and k % 2 == 1:
                p = 1.0 - p
            # Geglättet: Der Block steht auch zwischen zwei LEDs, die Ränder leuchten anteilig —
            # so wirkt die Bewegung weich, auch wenn nicht jedes Bild am Band ankommt.
            head = p * (n - width)
            first = int(head)
            for j in range(first, min(n, first + width + 1)):
                cover = min(j + 1, head + width) - max(j, head)
                if cover > 0:
                    r, g, b = self.color
                    _set(frame, self.leds[j], (int(r * cover), int(g * cover), int(b * cover)))


def _set(frame: bytearray, led: int, c: RGB) -> None:
    i = led * 3
    if 0 <= i < len(frame) - 2:
        frame[i], frame[i + 1], frame[i + 2] = c


def _paint(frame: bytearray, leds: list[int], c: RGB) -> None:
    for led in leds:
        _set(frame, led, c)


class Renderer:
    def __init__(
        self,
        board: BoardMap,
        send: Callable[[bytes], Awaitable[None] | None],
        idle: Callable[[], Awaitable[None]],
        clock: Callable[[], float] = time.monotonic,
    ):
        self.board = board
        self._send = send
        self._idle = idle
        self._clock = clock
        self.layers: list[Layer] = []
        self.brightness = 255
        self.active = False
        self._task: asyncio.Task | None = None
        self._last_cmd = 0.0

    def set_board(self, board: BoardMap) -> None:
        self.board = board

    # ── Befehle ──────────────────────────────────────────────────────────────────────

    async def apply(self, cmds: list[dict]) -> None:
        t = self._clock()
        self._last_cmd = t
        go_idle = False
        for cmd in cmds:
            op = cmd.get("op")
            try:
                if op == "idle":
                    go_idle = True
                    continue
                go_idle = False
                if op == "clear":
                    self.layers.clear()
                elif op == "remove":
                    self.layers = [l for l in self.layers if l.id != cmd.get("layer")]
                elif op == "brightness":
                    self.brightness = max(0, min(255, int(cmd.get("value", 255))))
                elif op in ("fill", "flash", "sweep"):
                    self._add(Layer(op, self.board.resolve(cmd.get("target")), t, cmd))
                elif op == "pixels":
                    colors = [to_rgb(c) for c in cmd.get("colors", [])]
                    start = int(cmd.get("start", 0))
                    self._add(Layer("pixels", list(range(start, start + len(colors))), t, cmd, colors))
                elif op == "calibrate":
                    cal = self.board.calibration()
                    self._add(Layer("calibrate", [l for l, _ in cal], t, {"layer": "calibrate"}, [c for _, c in cal]))
                else:
                    _LOGGER.debug("DDC Darts: unbekannter Lichtbefehl %s", op)
            except Exception as err:  # ein kaputter Befehl stoppt die anderen nicht
                _LOGGER.warning("DDC Darts: Lichtbefehl %s fehlerhaft: %s", op, err)
        if go_idle:
            await self.release()
        else:
            self._ensure_running()

    def _add(self, layer: Layer) -> None:
        if layer.id:
            self.layers = [l for l in self.layers if l.id != layer.id]
        self.layers.append(layer)

    # ── Bilder ───────────────────────────────────────────────────────────────────────

    def frame(self, t: float) -> bytes:
        frame = bytearray(self.board.led_count * 3)
        self.layers = [l for l in self.layers if not l.done(t)]
        for layer in self.layers:
            layer.paint(frame, t)
        if self.brightness < 255:
            s = self.brightness / 255.0
            frame = bytearray(int(v * s) for v in frame)
        return bytes(frame)

    def _ensure_running(self) -> None:
        self.active = True
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        last: bytes | None = None
        last_sent = 0.0
        try:
            while self.active:
                t = self._clock()
                if t - self._last_cmd > AUTO_IDLE_S:
                    _LOGGER.info("DDC Darts: lange kein Lichtbefehl — Ruhe-Preset")
                    await self.release()
                    return
                f = self.frame(t)
                if f != last or t - last_sent >= KEEPALIVE_S:
                    res = self._send(f)
                    if asyncio.iscoroutine(res):
                        await res
                    last, last_sent = f, t
                animated = any(l.animated for l in self.layers)
                await asyncio.sleep(1.0 / FPS if animated else 0.25)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning("DDC Darts: Band-Ausgabe gestoppt: %s", err)
            self.active = False

    async def release(self) -> None:
        """DDC gibt das Band frei: Ebenen weg, Ruhe-Preset laden."""
        self.active = False
        self.layers.clear()
        if self._task and not self._task.done() and self._task is not asyncio.current_task():
            self._task.cancel()
        self._task = None
        try:
            await self._idle()
        except Exception as err:
            _LOGGER.warning("DDC Darts: Ruhe-Preset fehlgeschlagen: %s", err)

    async def stop(self) -> None:
        self.active = False
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None
