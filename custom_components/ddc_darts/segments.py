"""Lichtbefehle → WLED-Segmente mit WLED-eigenen Effekten (ohne Home-Assistant-Abhängigkeiten).

Bewegung und Blinken rechnet WLED selbst (läuft flüssig, auch bei schwachem WLAN); die
Integration legt nur pixelgenaue Bereiche als Segmente an:
  Segment 0     = Hintergrund über das ganze Band (dunkel, solange DDC das Band führt),
  Segment 1 …   = je Ebene ein oder mehrere Bereiche (höhere Nummer liegt oben).
fill → „Solid“, flash → „Blink“, sweep → „Lighthouse“ (eine Richtung, im Kreis) bzw. „Scan“
(bounce: hin und her), pulse → „Breathe“, fill mit `shimmer` → „Running“, pixels/calibrate → gleichfarbige Bereiche.
`delay` lässt eine Ebene später angehen, `fade` blendet sie am Ende aus (WLED-Übergang).
Zeitlich begrenzte Ebenen entfernt ein Zeitgeber wieder.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from .board_map import ORDER, BoardMap

_LOGGER = logging.getLogger(__name__)

MAX_COUNTED_FLASHES = 6
FX_SOLID, FX_BLINK, FX_BREATHE, FX_WIPE, FX_RAINBOW, FX_SCAN, FX_RUNNING, FX_LIGHTHOUSE = 0, 1, 2, 3, 9, 10, 15, 41
PAL_RAINBOW = 11
FLICKER_ON, FLICKER_OFF = 0.1, 0.08  # Aufflackern: Sekunden an/aus
BREATHE_SPEED = 200  # ein Puls ≈ 1,9 s (gemessen, von Phil abgenommen 2026-12-22)
SHIMMER_SPEED, SHIMMER_WIDTH = 70, 34  # ein Glanz je Feld, wandert in knapp 2 s durch (von Phil abgenommen 2026-12-28)
PAL_COLOR1 = 2  # Palette „* Color 1“: Effekte nehmen genau die Segmentfarbe
MAX_SEGMENTS = 32
AUTO_IDLE_S = 15 * 60
_COPY_KEYS = ("id", "start", "stop", "grp", "spc", "of", "on", "frz", "bri", "cct", "col", "fx", "sx", "ix", "pal", "c1", "c2", "c3", "sel", "rev", "mi", "o1", "o2", "o3", "si", "m12", "n")

RGB = tuple[int, int, int]


def to_rgb(c) -> RGB:
    if isinstance(c, str):
        c = c.lstrip("#")
        return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))
    r, g, b = c
    return (int(r), int(g), int(b))


def _hex(c: RGB) -> str:
    return "%02X%02X%02X" % c


def _clamp(v: float, lo: int = 0, hi: int = 255) -> int:
    return max(lo, min(hi, int(round(v))))


def blink_params(on_ms: int, off_ms: int) -> tuple[int, int]:
    """WLED „Blink“: Zyklus ≈ (255 − Tempo) · 20 ms (+ 2 Bilder), Anteil an = Intensität/256."""
    period = max(60, on_ms + off_ms)
    return _clamp(255 - (period - 50) / 20), _clamp(256 * on_ms / period, 1, 255)


def lighthouse_speed(round_ms: int) -> int:
    """WLED „Lighthouse“: eine Runde dauert 65536 / ((Tempo >> 2) + 1) ms."""
    return _clamp(4 * (65536 / max(1, round_ms) - 1))


def scan_params(pass_ms: int, width: int, length: int) -> tuple[int, int]:
    """WLED „Scan“: Hin und zurück dauert 750 + (255 − Tempo) · 150 ms; Breite = 1 + Intensität·Länge/512."""
    sx = _clamp(255 - (2 * pass_ms - 750) / 150)
    ix = _clamp((max(1, width) - 1) * 512 / max(1, length))
    return sx, ix


def lighthouse_round(sx: int) -> float:
    """Tatsächliche Dauer einer Runde in ms (das Tempo hat nur 64 Stufen)."""
    return 65536 / ((sx >> 2) + 1)


def wipe_speed(ms: int) -> int:
    """WLED „Wipe“: füllt in der ersten Hälfte eines Takts von 750 + (255 − Tempo) · 150 ms."""
    return _clamp(255 - (2 * ms - 750) / 150)


def wipe_fill(sx: int) -> float:
    """Tatsächliche Dauer des Füllens in ms."""
    return (750 + (255 - sx) * 150) / 2


def breathe_speed(period_ms: int) -> int:
    """WLED „Breathe“: ein Atemzug dauert 65536 / ((Tempo >> 3) + 10) ms, höchstens gut 6,5 s."""
    return _clamp(8 * round(65536 / max(1, period_ms) - 10))


BREATHE_MS = 65536 / ((BREATHE_SPEED >> 3) + 10)
# Am hellsten ist WLEDs „Breathe“ bei 40 % des Takts (dunkel ab 80 %) — kurz davor einsteigen.
BREATHE_START = round(BREATHE_MS * 0.4 - 120)


def _rainbow(s: dict) -> dict:
    """Segment in Regenbogenfarben: einfarbig → „Rainbow“ (ein Regenbogen übers Ziel, wandert langsam), sonst Palette."""
    solid = {"fx": FX_RAINBOW, "sx": 60, "ix": 128} if s["fx"] == FX_SOLID else {}
    return {**s, **solid, "pal": PAL_RAINBOW}


def _shimmer(s: dict) -> dict:
    """Heller Glanz wandert durchs Segment („Running“), dazwischen ein dunklerer, satterer Ton der Farbe."""
    color = s["col"][0]
    dark = [round(c * (0.59 if c == max(color) else 0.45)) for c in color]
    return {**s, "fx": FX_RUNNING, "sx": SHIMMER_SPEED, "ix": SHIMMER_WIDTH, "col": [color, dark, [0, 0, 0]]}


def _what(cmd: dict) -> dict:
    """Befehl ohne seinen Startzeitpunkt."""
    return {k: v for k, v in cmd.items() if k not in ("delay", "after")}


class _Layer:
    def __init__(self, cmd: dict, t: float, end: float | None, segs: list[dict], toggles: list[float] | None = None):
        self.id = cmd.get("layer")
        self.cmd = cmd
        self.rise = cmd.get("rise", 0) / 1000.0  # langsam angehen (WLED-Übergang)
        self.end = end
        self.segs = segs
        # Zeitpunkte, an denen die Ebene aus-/wieder angeht (abgezähltes Blinken); anfangs an.
        self.toggles = toggles or []
        self.start = t
        # Ab hier blendet WLED die Ebene nach Schwarz aus (`fade` Sekunden bis `end`).
        self.fade_at: float | None = None
        self.fade = 0.0
        self.fading = False
        # Stand der WLED-Effektuhr (ms) beim Start — ohne ihn beginnt der Effekt irgendwo.
        self.phase: int | None = None
        self.started = False
        # Zweiter Abschnitt derselben Ebene (Einhüllen: nach der Runde einfarbig), weich übergeblendet.
        self.then_at: float | None = None
        self.then_segs: list[dict] = []
        self.then_phase: int | None = None
        self.turned = False

    def visible(self, now: float) -> bool:
        return now >= self.start and sum(1 for x in self.toggles if x <= now) % 2 == 0

    def shift(self, seconds: float) -> None:
        """Alles nach dem Start um die Sendezeit nach hinten schieben."""
        for name in ("then_at", "fade_at", "end"):
            if getattr(self, name) is not None:
                setattr(self, name, getattr(self, name) + seconds)

    def times(self) -> list[float]:
        """Alle Zeitpunkte, an denen sich an der Ebene etwas ändert."""
        return [x for x in (self.start, self.then_at, self.fade_at, self.end, *self.toggles) if x is not None]


class SegmentRenderer:
    """`post(body)` schickt JSON an /json/state, `get_state()` liest es (beides async)."""

    def __init__(self, board: BoardMap, post, get_state, idle_preset: int = 0, clock: Callable[[], float] = time.monotonic):
        self.board = board
        self._post = post
        self._get_state = get_state
        self.idle_preset = int(idle_preset or 0)
        self._clock = clock
        self.layers: list[_Layer] = []
        self.active = False
        self.brightness: int | None = None
        self._saved: dict | None = None
        self._sent_segments = 0
        self._sent: tuple | None = None  # zuletzt gesendeter Stand (Segmente, Helligkeit)
        self._lock = asyncio.Lock()
        self._timer: asyncio.Task | None = None
        self._last_cmd = 0.0
        self._idle_at: float | None = None
        self._shown = 0.0  # Zeitpunkt des zuletzt gesendeten Stands

    def set_board(self, board: BoardMap) -> None:
        self.board = board

    # ── Befehle ──────────────────────────────────────────────────────────────────────

    async def apply(self, cmds: list[dict]) -> None:
        t = self._clock()
        self._last_cmd = t
        go_idle = changed = False
        for cmd in cmds:
            op = cmd.get("op")
            try:
                if op == "idle":
                    at = self._begin(cmd, t)
                    if at > t:
                        # Freigeben vormerken; ein schon vorgemerkter früherer Zeitpunkt gilt weiter.
                        self._idle_at = min(self._idle_at, at) if self._idle_at is not None else at
                    else:
                        go_idle = True
                    continue
                if op != "brightness":
                    # Neues Licht (z. B. Rematch) hebt ein vorgemerktes Freigeben auf.
                    go_idle, changed, self._idle_at = False, True, None
                if op == "clear":
                    self.layers.clear()
                elif op == "remove":
                    self.layers = [l for l in self.layers if l.id != cmd.get("layer")]
                elif op == "brightness":
                    self.brightness = _clamp(cmd.get("value", 255), 1, 255)
                elif op in ("fill", "flash", "sweep", "wrap", "spread", "pulse", "pixels", "calibrate"):
                    # Dauerlicht, das schon genau so leuchtet, nicht neu beginnen (sonst blendet es wieder ein).
                    if op == "fill" and cmd.get("layer") and any(l.end is None and _what(l.cmd) == _what(cmd) for l in self.layers):
                        continue
                    layer = self._timed(op, cmd, t)
                    if layer:
                        if layer.id:
                            self.layers = [l for l in self.layers if l.id != layer.id]
                        self.layers.append(layer)
                else:
                    _LOGGER.debug("DDC Darts: unbekannter Lichtbefehl %s", op)
            except Exception as err:  # ein kaputter Befehl stoppt die anderen nicht
                _LOGGER.warning("DDC Darts: Lichtbefehl %s fehlerhaft: %s", op, err)
        if go_idle:
            await self.release()
        elif not changed:
            # Nur Helligkeit: direkt setzen, ohne das Band zu übernehmen (Ruhelicht bleibt stehen).
            if self.brightness is not None and any(c.get("op") == "brightness" for c in cmds):
                await self._post({"on": True, "bri": self.brightness})
            if self.active:
                self._schedule()
            else:
                self._idle_at = None  # Band gehört schon nicht mehr DDC
        else:
            await self._push()

    def _seg(self, start: int, stop: int, rev: bool, color: RGB, fx: int = FX_SOLID, sx: int = 128, ix: int = 128) -> dict:
        return {
            "start": start, "stop": stop, "grp": 1, "spc": 0, "of": 0, "on": True, "frz": False, "bri": 255,
            "col": [list(color), [0, 0, 0], [0, 0, 0]], "fx": fx, "sx": sx, "ix": ix, "pal": PAL_COLOR1,
            "rev": rev, "mi": False, "sel": False, "n": "DDC",
        }

    def _begin(self, cmd: dict, t: float) -> float:
        """Startzeit: `after` = wenn die genannte Ebene fertig ist, `delay` = so viel später."""
        if cmd.get("after"):
            t = max([t, *(l.end for l in self.layers if l.id == cmd["after"] and l.end is not None)])
        return t + cmd.get("delay", 0) / 1000.0

    def _timed(self, op: str, cmd: dict, t: float) -> _Layer | None:
        """Ebene mit `delay` (späterer Start) und `fade` (Ausblenden hinter dem Ende)."""
        t = self._begin(cmd, t)
        layer = self._layer(op, cmd, t)
        if layer is None:
            return None
        if cmd.get("rainbow"):
            layer.segs = [_rainbow(s) for s in layer.segs]
            layer.then_segs = [_rainbow(s) for s in layer.then_segs]
        layer.start = t
        if cmd.get("fade") and layer.end is not None:
            layer.fade = cmd["fade"] / 1000.0
            layer.fade_at = layer.end
            layer.end += layer.fade
        return layer

    def _layer(self, op: str, cmd: dict, t: float) -> _Layer | None:
        if op == "calibrate":
            segs = self._pixels_segs(self.board.calibration())
            return _Layer({"layer": "calibrate"}, t, t + 60.0, segs)
        if op == "pixels":
            start = int(cmd.get("start", 0))
            pix = [(start + i, to_rgb(c)) for i, c in enumerate(cmd.get("colors", []))]
            ms = cmd.get("ms")
            return _Layer(cmd, t, t + ms / 1000.0 if ms else None, self._pixels_segs(pix)) if pix else None

        color = to_rgb(cmd["color"])
        runs = self.board.resolve_runs(cmd.get("target"))
        if not runs:
            return None
        # `level` (Prozent) über die Segment-Helligkeit: unabhängig von WLEDs Farb-Gamma, das dunkle Farbwerte fast
        # auf 0 drückt. Nur beim Einhüllen über die Farbe — Lighthouse liest seine Pixel gedimmt zurück.
        level = cmd.get("level", 100)
        bri = _clamp(level * 2.55, 1, 255)
        if op == "wrap" and level < 100:
            color = tuple(round(c * level / 100) for c in color)
        segs: list[dict] = []
        end: float | None = None
        phase: int | None = None
        if op == "fill":
            segs = [{**self._seg(a, b, rev, color), "bri": bri} for a, b, rev in runs]
            if cmd.get("shimmer") and not cmd.get("rainbow"):
                segs = [_shimmer(s) for s in segs]
            if cmd.get("ms"):
                end = t + cmd["ms"] / 1000.0
            layer = _Layer(cmd, t, end, segs)
            for i in range(cmd.get("flicker", 0)):
                off_at = t + FLICKER_ON + i * (FLICKER_ON + FLICKER_OFF)
                layer.toggles += [off_at, off_at + FLICKER_OFF]
            return layer
        elif op == "pulse":
            speed = breathe_speed(cmd["period"]) if cmd.get("period") else BREATHE_SPEED
            segs = [{**self._seg(a, b, rev, color, FX_BREATHE, speed), "bri": bri} for a, b, rev in runs]
            if cmd.get("ms"):
                end = t + cmd["ms"] / 1000.0
            # Blendet es ein (`rise`), braucht es keinen festen Anfang — die Effektuhr zu stellen brächte andere Effekte zum Springen.
            phase = None if cmd.get("rise") else BREATHE_START
        elif op == "flash":
            on, off, times = cmd.get("on", 150), cmd.get("off", 150), cmd.get("times", 2)
            if times <= MAX_COUNTED_FLASHES:
                # Abgezählt selbst schalten: WLEDs „Blink“ hat keinen festen Startpunkt, dann blinkte
                # es mal 2-, mal 3-mal (Test 2026-12-21). Ein POST dauert 30–100 ms — reicht dafür.
                segs = [{**self._seg(a, b, rev, color), "bri": bri} for a, b, rev in runs]
                toggles: list[float] = []
                for i in range(times):
                    on_at = t + i * (on + off) / 1000.0
                    toggles.append(on_at + on / 1000.0)
                    if i < times - 1:
                        toggles.append(on_at + (on + off) / 1000.0)
                end = toggles[-1]
                return _Layer(cmd, t, end, segs, toggles[:-1])
            sx, ix = blink_params(on, off)
            segs = [self._seg(a, b, rev, color, FX_BLINK, sx, ix) for a, b, rev in runs]
            end = t + times * (on + off) / 1000.0
        elif op == "sweep":
            ms, width = cmd.get("ms", 1000), cmd.get("width", 3)
            passes = cmd.get("repeat", 1) * (2 if cmd.get("bounce") else 1)
            end = t + passes * ms / 1000.0
            arc = 1.0
            if cmd.get("from") and cmd.get("to"):
                # Von Feld zu Feld auf dem kürzeren Weg: ein Stück einer ganzen Runde — so läuft der Punkt auch über
                # die Stelle, an der das Band anfängt und aufhört.
                steps = (ORDER.index(cmd["to"]) - ORDER.index(cmd["from"])) % 20
                if steps > 10:
                    steps, runs = 20 - steps, [(a, b, not rev) for a, b, rev in runs]
                arc = max(steps, 1) / 20
                ms, passes = ms / arc, 1
            for a, b, rev in runs:
                if cmd.get("bounce"):
                    sx, ix = scan_params(ms, width, b - a)
                    segs.append(self._seg(a, b, rev, color, FX_SCAN, sx, ix))
                else:
                    # Nur der Punkt (Phil, 2026-12-21); Schweif erst ab width > 3: breiter = langsamer ausblenden
                    segs.append(self._seg(a, b, rev, color, FX_LIGHTHOUSE, lighthouse_speed(ms), 255 if width <= 3 else _clamp(255 - 12 * (width - 3), 30, 254)))
            if not cmd.get("bounce"):
                # Eine volle Runde genau so lang, wie WLED sie wirklich braucht.
                one = lighthouse_round(segs[0]["sx"])
                end = t + passes * one * arc / 1000.0
                phase = self._sweep_phase(cmd.get("target"), runs, one, cmd.get("from", 20))
        elif op == "wrap":
            # Punkt mit langem Schweif einmal durchs Ziel; der Schweif ist am Ende der Runde noch hell,
            # dann alles einfarbig, `hold` ms halten (`fade` blendet danach aus).
            segs = [self._seg(a, b, rev, color, FX_LIGHTHOUSE, lighthouse_speed(cmd.get("ms", 1500)), 0) for a, b, rev in runs]
            one = lighthouse_round(segs[0]["sx"])
            one *= cmd.get("repeat", 1)
            layer = _Layer(cmd, t, t + (one + cmd.get("hold", 600)) / 1000.0, segs)
            # Nullpunkt per WLED-Versatz an die Mitte der 20 — über das Segmentende hinweg ließe Lighthouse
            # ein paar LEDs aus.
            led = self._sweep_start(cmd.get("target"))
            if led is not None:
                a, b, rev = runs[0]
                segs[0]["of"] = (led - (b - 1 if rev else a)) % (b - a)
            layer.phase = 0
            layer.then_at = t + one / 1000.0
            if cmd.get("pulse"):
                # Statt einfarbig: `hold` ms pulsieren, aus dem vollen Licht heraus.
                layer.then_segs = [self._seg(a, b, rev, color, FX_BREATHE, BREATHE_SPEED) for a, b, rev in runs]
                layer.then_phase = BREATHE_START
            else:
                layer.then_segs = [self._seg(a, b, rev, color) for a, b, rev in runs]
            return layer
        elif op == "spread":
            # Einschlag: von `from` (Feld, Mitte) nach beiden Seiten in `ms` über das ganze Band, dann einfarbig.
            # Gespiegeltes „Wipe“, dessen Enden per Versatz an der Startstelle zusammenstoßen.
            a, b, rev = runs[0]
            sx = wipe_speed(cmd.get("ms", 900))
            segs = [{**self._seg(a, b, False, color, FX_WIPE, sx), "mi": True, "bri": bri}]
            origin = self.board.field_leds(int(cmd.get("from", 20)))
            if origin:
                segs[0]["of"] = (origin[len(origin) // 2] - a) % (b - a)
            # Etwas früher umschalten: Verspätet sich die Nachricht, wischt WLED sonst schon wieder weg.
            fill = wipe_fill(sx) - 50
            layer = _Layer(cmd, t, t + (fill + cmd.get("hold", 600)) / 1000.0, segs)
            layer.phase = 0
            layer.then_at = t + fill / 1000.0
            layer.then_segs = [{**self._seg(a, b, False, color), "bri": bri}]
            return layer
        layer = _Layer(cmd, t, end, segs)
        layer.phase = phase
        return layer

    def _sweep_start(self, target, field: int = 20) -> int | None:
        """Mitte des Startfelds (20), wenn das Ziel das ganze Band ist."""
        if not (isinstance(target, dict) and target.get("all")) or field not in self.board.spans:
            return None
        leds = self.board.field_leds(field)
        return leds[len(leds) // 2]

    def _sweep_phase(self, target, runs: list[tuple[int, int, bool]], one: float, field: int = 20) -> int:
        """Rundum immer an der Mitte der 20 (bzw. des Startfelds) anfangen (Phil, 2026-12-22), sonst am Anfang des Ziels."""
        led = self._sweep_start(target, field)
        if led is None:
            return 0
        a, b, rev = runs[0]
        i = b - 1 - led if rev else led - a
        return round((i + 0.5) / (b - a) * one)

    def _pixels_segs(self, pix: list[tuple[int, RGB]]) -> list[dict]:
        """Einzelne LEDs als Segmente je gleichfarbigem Bereich (WLEDs „i“ fror schwarz ein, Test
        2026-12-21). Später gesetzte LEDs überschreiben frühere; mehr als 31 Bereiche fallen weg."""
        colors: dict[int, RGB] = {}
        for led, c in pix:
            colors[led] = c
        segs: list[dict] = []
        start = prev = None
        cur: RGB | None = None
        for led in sorted(colors):
            c = colors[led]
            if start is not None and led == prev + 1 and c == cur:
                prev = led
                continue
            if start is not None:
                segs.append(self._seg(start, prev + 1, False, cur))
            start = prev = led
            cur = c
        if start is not None:
            segs.append(self._seg(start, prev + 1, False, cur))
        return segs[: MAX_SEGMENTS - 1]

    # ── an WLED ──────────────────────────────────────────────────────────────────────

    async def _push(self) -> None:
        async with self._lock:
            now = self._shown = self._clock()
            self.layers = [l for l in self.layers if l.end is None or l.end > now]
            if not self.active:
                try:
                    self._saved = await self._get_state()
                except Exception as err:
                    _LOGGER.warning("DDC Darts: Zustand des Bands nicht lesbar: %s", err)
                    self._saved = None
                # Steht noch ein DDC-Zustand (z. B. nach Neustart von HA mitten im Spiel), ist das
                # nicht der Zustand „vorher“ — dann beim Freigeben nur die DDC-Segmente entfernen.
                if self._saved and any(str(s.get("n") or "").startswith("DDC") for s in self._saved.get("seg") or []):
                    self._saved = None
                self.active = True
            segs = [{"id": 0, **self._seg(0, self.board.led_count, False, (0, 0, 0)), "n": "DDC Hintergrund"}]
            tt = 0
            phase: int | None = None
            turn_phase: int | None = None
            fresh: list[int] = []
            begun: list[_Layer] = []
            rising: dict[int, list] = {}
            rise = 0.0
            for layer in self.layers:
                if not layer.visible(now):
                    continue
                if layer.fade_at is not None and now >= layer.fade_at:
                    if not layer.fading:
                        layer.fading = True
                        tt = max(tt, round(layer.fade * 10))
                    # Regenbogen kennt kein Schwarz: über die Helligkeit ausblenden.
                    dark = {"bri": 1} if layer.cmd.get("rainbow") else {"col": [[0, 0, 0]] * 3}
                    segs.extend({**s, **dark} for s in layer.then_segs or layer.segs)
                elif layer.then_at is not None and now >= layer.then_at:
                    if not layer.turned:
                        layer.turned = True
                        tt = max(tt, 3)
                        turn_phase = layer.then_phase
                    segs.extend(layer.then_segs)
                else:
                    if layer.phase is not None and not layer.started:
                        begun.append(layer)
                    if layer.then_at is not None and layer.segs[0]["fx"] == FX_LIGHTHOUSE:
                        # Einhüllen: Alles darunter weglassen. Einfarbige Segmente zeichnen sich in WLED alle
                        # 350 ms neu und löschten sonst den Schweif, der aus den Pixeln selbst entsteht.
                        first = min(x["start"] for x in layer.segs)
                        segs = [{**segs[0], "stop": first}] if first > 0 else []
                    elif layer.rise and not layer.started:
                        rise = max(rise, layer.rise)
                        rising.update({len(segs) + i: s["col"] for i, s in enumerate(layer.segs)})
                    if layer in begun:
                        phase = layer.phase
                        fresh += range(len(segs), len(segs) + len(layer.segs))
                    layer.started = True
                    segs.extend(layer.segs)
            if len(segs) > MAX_SEGMENTS:
                # Zu viele Bereiche: die ältesten Ebenen fallen weg (Hintergrund bleibt).
                segs = segs[:1] + segs[-(MAX_SEGMENTS - 1):]
            # Schon genau so am Band (z. B. nur etwas für später vorgemerkt): nicht noch einmal senden — WLED setzte
            # laufende Effekte dabei zurück, ein halb eingehülltes Band wurde schwarz (Phil, 2026-12-22).
            want = (segs, self.brightness)
            if want == self._sent and not begun and not rising:
                self._schedule()
                return
            self._sent = None
            body_segs = [{**s, "id": i} for i, s in enumerate(segs)]
            for i in rising:
                if i < len(body_segs):
                    body_segs[i]["col"] = [[0, 0, 0]] * 3
            body_segs += [{"id": i, "stop": 0} for i in range(len(segs), max(self._sent_segments, len(segs)))]
            self._sent_segments = len(segs)
            body: dict = {"on": True, "tt": tt, "seg": body_segs}
            # Spiellicht mit voller Helligkeit (Phil, 2026-12-22), sofern nichts anderes eingestellt ist; das Ruhe-Preset
            # bringt beim Freigeben seine eigene wieder mit.
            body["bri"] = 255 if self.brightness is None else self.brightness
            if phase is not None:
                # WLED merkt sich den Effektzustand einer Segmentnummer auch über das Löschen hinaus:
                # erst schwarz und ohne Effekt, dann mit gestellter Effektuhr („tb“) starten.
                blank = [{**s, "fx": FX_SOLID, "col": [[0, 0, 0]] * 3} if s["id"] in fresh and "fx" in s else s for s in body_segs]
                await self._post({**body, "seg": blank})
                body["tb"] = phase
            elif turn_phase is not None:
                body["tb"] = turn_phase
            await self._post(body)
            if rising:
                # Eigene Nachricht: Der Übergang gilt für alles, was sich in ihr ändert.
                await self._post({"tt": round(rise * 10), "seg": [{"id": i, "col": c} for i, c in rising.items() if i < len(segs)]})
            self._sent = want
            # Ab jetzt läuft der Effekt wirklich — die Zeit fürs Senden hinten anhängen, sonst fehlt das Rundenende.
            for layer in begun:
                layer.shift(self._clock() - layer.start)
        self._schedule()

    def _schedule(self) -> None:
        if self._timer and not self._timer.done() and self._timer is not asyncio.current_task():
            self._timer.cancel()
        # Verpasste Zeitpunkte (langsames WLAN) sofort nachholen, nur schon gezeigte auslassen.
        ends = [x for l in self.layers for x in l.times() if x > self._shown]
        if self._idle_at is not None:
            ends.append(self._idle_at)
        nxt = min(ends + [self._last_cmd + AUTO_IDLE_S])
        self._timer = asyncio.get_running_loop().create_task(self._wake(nxt))

    async def _wake(self, at: float) -> None:
        try:
            await asyncio.sleep(max(0.0, at - self._clock()))
            if not self.active:
                return
            if self._idle_at is not None and self._clock() >= self._idle_at:
                await self.release()
            elif self._clock() - self._last_cmd >= AUTO_IDLE_S:
                _LOGGER.info("DDC Darts: lange kein Lichtbefehl — Ruhezustand")
                await self.release()
            else:
                await self._push()
        except asyncio.CancelledError:
            pass
        except Exception as err:
            _LOGGER.warning("DDC Darts: Band-Aktualisierung fehlgeschlagen: %s", err)

    async def release(self) -> None:
        """DDC gibt das Band frei: Ruhe-Preset laden, sonst den Zustand von vorher wiederherstellen."""
        if self._timer and not self._timer.done() and self._timer is not asyncio.current_task():
            self._timer.cancel()
        self._timer = None
        self._idle_at = None
        self._sent = None
        self.layers.clear()
        if not self.active:
            if self.idle_preset > 0:
                await self._post({"ps": self.idle_preset})
                if self.brightness is not None:
                    await self._post({"bri": self.brightness})
            return
        self.active = False
        async with self._lock:
            if self.idle_preset > 0:
                body: dict = {"ps": self.idle_preset}
            elif self._saved and isinstance(self._saved.get("seg"), list):
                old = [{k: s[k] for k in _COPY_KEYS if k in s} for s in self._saved["seg"]]
                old += [{"id": i, "stop": 0} for i in range(len(old), self._sent_segments)]
                body = {"on": self._saved.get("on", True), "bri": self._saved.get("bri", 128), "tt": 0, "seg": old}
            else:
                # Kein Preset und kein Zustand von vorher: ein Segment übers Band, Band aus.
                seg0 = {"id": 0, "start": 0, "stop": self.board.led_count, "n": "Band", "fx": 0, "frz": False}
                body = {"on": False, "seg": [seg0] + [{"id": i, "stop": 0} for i in range(1, self._sent_segments)]}
            self._sent_segments = 0
            await self._post(body)
            if self.brightness is not None:
                # Das Ruhe-Preset bringt seine eigene Helligkeit mit — die eingestellte gilt weiter.
                await self._post({"bri": self.brightness})

    async def stop(self) -> None:
        if self._timer and not self._timer.done():
            self._timer.cancel()
        self._timer = None
