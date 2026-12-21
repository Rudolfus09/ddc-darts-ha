"""Belegung des LED-Bands an der Dartscheibe (ohne Home-Assistant-Abhängigkeiten).

Die Felder kommen aus den Segmentnamen im WLED: Ein Segment, dessen Name mit einer Zahl
1–20 beginnt, gehört zu diesem Feld ("20", "3-Anfang", "3-Ende"). Ein Feld darf aus mehreren
Segmenten bestehen (die 3 am Anfang und am Ende des Bands). Alle Segmente zusammen bilden den
Ring; LEDs davor oder dahinter (z. B. überlappende LEDs am Bandanfang) bleiben dunkel.

Winkel: Grad im Uhrzeigersinn, 0 = Mitte der 20 (wie auf der Scheibe). Innerhalb eines Felds
wird linear verteilt, sodass auch ungleich lange Felder genau passen.
"""

from __future__ import annotations

import math
import re

# Felder im Uhrzeigersinn, beginnend oben mit der 20.
ORDER = [20, 1, 18, 4, 13, 6, 10, 15, 2, 17, 3, 19, 7, 16, 8, 11, 14, 9, 12, 5]
NAME_RE = re.compile(r"^\s*(\d{1,2})(?!\d)")


class BoardMap:
    def __init__(self, led_count: int, segments: list[dict], angle_offset: float = 0.0):
        self.led_count = int(led_count)
        self.angle_offset = float(angle_offset or 0.0)
        self.source = "aktueller Zustand"
        self.fields: dict[int, list[tuple[int, int]]] = {}
        for seg in segments:
            m = NAME_RE.match(str(seg.get("n") or ""))
            if not m:
                continue
            f = int(m.group(1))
            start, stop = int(seg.get("start", 0)), int(seg.get("stop", 0))
            if not 1 <= f <= 20 or stop <= start:
                continue
            self.fields.setdefault(f, []).append((start, min(stop, self.led_count)))

        ranges = [r for rs in self.fields.values() for r in rs]
        self.ring_start = min((r[0] for r in ranges), default=0)
        self.ring_end = max((r[1] for r in ranges), default=self.led_count)
        self.ring_len = max(1, self.ring_end - self.ring_start)

        # Feld → (Start im Ring, Länge); ein über das Bandende laufendes Feld ist zusammenhängend.
        self.spans: dict[int, tuple[int, int]] = {}
        for f, rs in self.fields.items():
            rs = sorted(rs)
            total = sum(b - a for a, b in rs)
            if len(rs) > 1 and rs[0][0] == self.ring_start and rs[-1][1] == self.ring_end:
                self.spans[f] = (rs[-1][0] - self.ring_start, total)
            else:
                big = max(rs, key=lambda r: r[1] - r[0])
                self.spans[f] = (big[0] - self.ring_start, big[1] - big[0])

        # Richtung: läuft der Index im Uhrzeigersinn (20 → 1) aufwärts?
        self.direction = 1
        if 20 in self.spans and 1 in self.spans:
            d = self._center(1) - self._center(20)
            d = (d + self.ring_len / 2) % self.ring_len - self.ring_len / 2
            self.direction = 1 if d >= 0 else -1

    @property
    def complete(self) -> bool:
        return len(self.spans) == 20

    def _center(self, f: int) -> float:
        s, n = self.spans[f]
        return (s + n / 2) % self.ring_len

    def _led(self, ring_pos: float) -> int:
        return self.ring_start + int(math.floor(ring_pos)) % self.ring_len

    # ── Ziele → LED-Indizes (jeweils im Uhrzeigersinn) ─────────────────────────────

    def field_leds(self, f: int) -> list[int]:
        if f not in self.spans:
            return []
        s, n = self.spans[f]
        leds = [self._led(s + i) for i in range(n)]
        return leds if self.direction == 1 else leds[::-1]

    def all_leds(self) -> list[int]:
        """Ganzer Ring im Uhrzeigersinn, beginnend am Anfang der 20."""
        out: list[int] = []
        for f in ORDER:
            out.extend(self.field_leds(f))
        if not out:
            out = list(range(self.led_count))
        return out

    def angle_pos(self, angle: float) -> float | None:
        """Ringposition (Kommazahl) zum Winkel."""
        a = (angle + self.angle_offset) % 360.0
        k = int(math.floor(a / 18.0 + 0.5)) % 20
        off = (a + 9.0) % 18.0 - 9.0  # −9 … +9 Grad um die Feldmitte
        f = ORDER[k]
        if f not in self.spans:
            return None
        s, n = self.spans[f]
        frac = 0.5 + off / 18.0
        if self.direction == -1:
            frac = 1.0 - frac
        return s + frac * n

    def angle_leds(self, angle: float, width: int = 3) -> list[int]:
        pos = self.angle_pos(angle)
        if pos is None:
            return []
        width = max(1, int(width))
        first = pos - width / 2
        leds = [self._led(math.floor(first + i + 0.5)) for i in range(width)]
        return leds if self.direction == 1 else leds[::-1]

    def range_leds(self, a: int, b: int) -> list[int]:
        lo, hi = sorted((int(a), int(b)))
        return [i for i in range(lo, hi + 1) if 0 <= i < self.led_count]

    def resolve(self, target: dict | None) -> list[int]:
        t = target or {}
        if t.get("all"):
            return self.all_leds()
        if "field" in t:
            return self.field_leds(int(t["field"]))
        if "fields" in t:
            out: list[int] = []
            for f in t["fields"]:
                out.extend(self.field_leds(int(f)))
            return out
        if "angle" in t:
            return self.angle_leds(float(t["angle"]), int(t.get("width", 3)))
        if "range" in t:
            a, b = t["range"]
            return self.range_leds(a, b)
        return []

    def resolve_runs(self, target: dict | None) -> list[tuple[int, int, bool]]:
        """Ziel als zusammenhängende LED-Bereiche (Start, Ende, rückwärts) im Uhrzeigersinn —
        so lassen sie sich als WLED-Segmente anlegen. Das ganze Band ist ein Bereich."""
        if (target or {}).get("all"):
            return [(self.ring_start, self.ring_end, self.direction == -1)]
        return runs(self.resolve(target))

    def calibration(self) -> list[tuple[int, tuple[int, int, int]]]:
        """Felder abwechselnd rot/grün, die 20 blau, ihre Mitte weiß."""
        out: list[tuple[int, tuple[int, int, int]]] = []
        for i, f in enumerate(ORDER):
            color = (0, 0, 255) if f == 20 else ((255, 0, 0) if i % 2 else (0, 255, 0))
            out.extend((led, color) for led in self.field_leds(f))
        mid = self.angle_leds(0.0, 1)
        out.extend((led, (255, 255, 255)) for led in mid)
        return out

    def info(self) -> dict:
        return {
            "leds": self.led_count,
            "ring": [self.ring_start, self.ring_end],
            "direction": "uhrzeigersinn" if self.direction == 1 else "gegen",
            "complete": self.complete,
            "fields": {str(f): [list(r) for r in sorted(self.fields[f])] for f in sorted(self.fields)},
            "angle_offset": self.angle_offset,
            "source": self.source,
        }


def runs(leds: list[int]) -> list[tuple[int, int, bool]]:
    """LED-Liste in zusammenhängende Bereiche teilen: (Start, Ende exklusiv, rückwärts)."""
    out: list[tuple[int, int, bool]] = []
    i = 0
    while i < len(leds):
        j, step = i, 0
        while j + 1 < len(leds):
            d = leds[j + 1] - leds[j]
            if d in (1, -1) and (step == 0 or d == step):
                step, j = d, j + 1
            else:
                break
        a, b = leds[i], leds[j]
        out.append((min(a, b), max(a, b) + 1, step == -1))
        i = j + 1
    return out
