"""The sweep screen: every check in one go, with a live radar (cartographer sweep)."""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
import zlib
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Static

from . import homing, scan, stamp, sweep
from .link_app import LinkScreen, PhoneLink
from .sweep import CAMERA, FINE, HOUSE, LEVELS, LOOK, MAC_OS, SELF, SOUND, UNKNOWN

ORDER = list(LEVELS)
VOLT, INK, BONE, ASH, SMOKE, ALERT, PINK, BLUE, AMBER = (
    "#c8ff00", "#0a0a0a", "#eceae0", "#7d7b74", "#1b1b1a", "#ff4a1c", "#ff5fd2", "#5b8cff", "#ffd21f")
STYLE = {CAMERA: ALERT, SOUND: PINK, HOUSE: BLUE, LOOK: AMBER, UNKNOWN: ASH, FINE: "#55544f"}
SHORT = {CAMERA: "CAMERA", SOUND: "SOUND/MIC", HOUSE: "LOCK/MOTION", LOOK: "CHECK", UNKNOWN: "UNKNOWN", FINE: "OK"}
ICON = {CAMERA: "■", SOUND: "◆", HOUSE: "▲", LOOK: "●", UNKNOWN: "·", FINE: "·"}
WAIT, RUN, DONE, SKIP = "wait", "run", "done", "skip"
SPIN = "▖▘▝▗"
FLAGGED = (CAMERA, SOUND, HOUSE, LOOK)

# Pixel letters, five rows each: (width, bits row by row)
FONT = {
    "A": (3, 0b010_101_111_101_101), "B": (3, 0b110_101_110_101_110), "C": (3, 0b111_100_100_100_111),
    "D": (3, 0b110_101_101_101_110), "E": (3, 0b111_100_110_100_111), "F": (3, 0b111_100_110_100_100),
    "G": (3, 0b111_100_101_101_111), "H": (3, 0b101_101_111_101_101), "I": (1, 0b1_1_1_1_1),
    "K": (3, 0b101_101_110_101_101), "L": (3, 0b100_100_100_100_111), "M": (5, 0b11011_10101_10101_10001_10001),
    "N": (4, 0b1001_1101_1011_1001_1001), "O": (3, 0b111_101_101_101_111), "P": (3, 0b111_101_111_100_100),
    "R": (3, 0b110_101_110_101_101), "S": (3, 0b111_100_111_001_111), "T": (3, 0b111_010_010_010_010),
    "U": (3, 0b101_101_101_101_111), "W": (5, 0b10001_10001_10101_10101_11011), "-": (2, 0b00_00_11_00_00), " ": (1, 0),
    "J": (3, 0b001_001_001_101_111), "Q": (4, 0b1110_1010_1010_1110_0011), "V": (3, 0b101_101_101_101_010),
    "X": (3, 0b101_101_010_101_101), "Y": (3, 0b101_101_111_010_010), "Z": (3, 0b111_001_010_100_111),
    "0": (3, 0b111_101_101_101_111), "1": (2, 0b11_01_01_01_01), "2": (3, 0b111_001_111_100_111),
    "3": (3, 0b111_001_111_001_111), "4": (3, 0b101_101_111_001_001), "5": (3, 0b111_100_111_001_111),
    "6": (3, 0b111_100_111_101_111), "7": (3, 0b111_001_001_001_001), "8": (3, 0b111_101_111_101_111),
    "9": (3, 0b111_101_111_001_111),
}


HOT = "#ff2e6c"


def big(text: str) -> list[str]:
    """Three terminal rows of block letters."""
    rows = [""] * 6
    for c in text.upper():
        w, bits = FONT.get(c, FONT[" "])
        for y in range(5):
            rows[y] += "".join("#" if bits >> ((4 - y) * w + w - 1 - x) & 1 else " " for x in range(w)) + " "
        rows[5] += " " * (w + 1)
    pair = {("#", "#"): "█", ("#", " "): "▀", (" ", "#"): "▄", (" ", " "): " "}
    return ["".join(pair[q] for q in zip(rows[y], rows[y + 1])) for y in (0, 2, 4)]


def fit(note: str, width: int, rows: int) -> str:
    """The whole note if it fits, else what comes before the first comma or full stop, else an ellipsis."""
    note = clean(note)
    for text in (note, re.split(r"[,.] ", note)[0]):
        lines = textwrap.wrap(text, width)
        if len(lines) <= rows:
            return "\n".join(lines)
    return "\n".join(textwrap.wrap(text, width, max_lines=rows, placeholder="…"))


def barcode(seed: str, width: int) -> str:
    h = zlib.crc32(seed.encode())
    return "".join("█▌▐│ ▌║▐"[(h >> i % 29) + i * 5 & 7] for i in range(width))


def clean(s: str) -> str:
    """Names come from other people's devices: no control characters."""
    return "".join(c if c.isprintable() else "?" for c in str(s))


@dataclass
class Contact:
    key: str
    level: str
    name: str
    address: str
    where: str
    signal: int | None = None                      # dBm
    why: list[str] = field(default_factory=list)
    listed: float = 0.0
    on_air: bool = False                           # has a radio address the signal meter can follow
    channel: int = 0
    heard: float = 0.0                             # clock time of that signal
    logged: str = ""                               # when it was last written to the signal log


@dataclass
class Stage:
    title: str
    state: str = WAIT
    note: str = ""
    part: float | None = None                      # 0..1


def title_bar(what: str, taken: stamp.Stamp | None, secs: float, width: int, tall: bool) -> Text:
    """The top strip. Three rows hold a barcode and a dot code with who took this scan and when.
    With one row there is no space for dots, so it says the same in words."""
    bar = Text(no_wrap=True, style=f"{INK} on {VOLT}")
    gone, clock = f"T+{int(secs):03d}S", time.strftime("%H:%M:%S")
    if not tall:
        bar.append(" CARTOGRAPHER ", f"bold {VOLT} on {INK}")
        bar.append(f"  {what}  ", "bold")
        room = max(0, width - bar.cell_len - len(gone) - len(clock) - 5)
        bar.append((taken.text(room) if taken else "").ljust(room))
        bar.append(f"  {gone}  {clock} ", "bold")
        return bar
    dots = taken.dots() if taken else [""] * 3
    room = max(0, width - 21 - len(dots[0]))
    lines = barcode("|".join(taken.row()) if taken else "", room)
    for i, (words, look) in enumerate(((" CARTOGRAPHER ", f"bold {VOLT} on {INK}"), (f" {what}", "bold"), (f" {gone} {clock}", "bold"))):
        bar.append("\n" if i else "")
        bar.append(words, look)
        bar.append(" " * (18 - len(words)) + lines + "  " + dots[i] + " ")
    return bar


def bars(dbm: int | None) -> str:
    if dbm is None:
        return ""
    n = max(1, min(5, (dbm + 100) // 11))
    return "▂▃▅▆█"[:n].ljust(5) + f" {dbm}"


def count(n: int, thing: str) -> str:
    return f"{n} {thing}" + "s" * (n != 1)


class Canvas:
    """Line drawing with braille dots: every character cell is 2 x 4 pixels."""

    def __init__(self, cols: int, rows: int):
        self.cols, self.rows = cols, rows
        self.bits = [[0] * cols for _ in range(rows)]
        self.ink = [[""] * cols for _ in range(rows)]

    def dot(self, x: float, y: float, style: str) -> None:
        x, y = round(x), round(y)
        if 0 <= x < self.cols * 2 and 0 <= y < self.rows * 4:
            self.bits[y // 4][x // 2] |= ((1, 8), (2, 16), (4, 32), (64, 128))[y % 4][x % 2]
            self.ink[y // 4][x // 2] = style

    def line(self, x0: float, y0: float, x1: float, y1: float, style: str) -> None:
        n = max(1, round(max(abs(x1 - x0), abs(y1 - y0))))
        for i in range(n + 1):
            self.dot(x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n, style)

    def wipe(self, x0: float, x1: float, y: float) -> None:
        """Empty the cells a level line runs through."""
        for x in range(max(0, round(x0) // 2), min(self.cols - 1, round(x1) // 2) + 1):
            self.bits[round(y) // 4][x] = 0

    def picture(self, rows, style: str) -> int:
        """One dot per "#", at the left edge. Returns the width in dots."""
        top = max(0, self.rows * 4 - len(rows)) // 2
        for y, row in enumerate(rows):
            for x, ch in enumerate(row):
                if ch == "#":
                    self.dot(x, top + y, style)
        return max(map(len, rows))

    def write(self, out: Text) -> None:
        for bits, ink in zip(self.bits, self.ink):
            for b, st in zip(bits, ink):
                out.append(chr(0x2800 + b) if b else " ", st)
            out.append("\n")


def mix(a: str, b: str, part: float) -> str:
    """A colour part of the way from a to b."""
    return "#" + "".join(f"{round(int(a[i:i + 2], 16) * (1 - part) + int(b[i:i + 2], 16) * part):02x}" for i in (1, 3, 5))


def _face(eyes: str, mouth: str, glance: bool = False) -> tuple:
    """The wolf, one dot per "#". Eyes and mouth are the left half, mirrored."""
    ears = "..#........ ..##....... ..#.#...... ..#..#..... ..#...##### .#......... .#......... "
    rows = [row + row[-2::-1] for row in f"{ears} {eyes} ..###...... .....#..... {mouth}".split()]
    if glance:                                     # both pupils to the right, toward the sound
        for y, eye in enumerate((".###.", "#..##", "#..##", ".###."), 7):
            rows[y] = rows[y][:4] + eye + rows[y][9:12] + eye + rows[y][17:]
    return tuple(rows)


_CALM, _CROSS, _SHUT = (".#...##.... ##..####... ..#.####... ..#..##....", ".#..#...... ##..###.... ..#..###... ..#........",
                        ".#......... ##...##.... ..#.#..#... ..#........")
_CLOSED = "......#..## .......#.## .......#..# ........### ........... ........... ..........."
_OPEN = "......#..## ......#..## ......##### ......#.#.. ......#.... .......#.#. ........###"
CALM, BARK, BLINK, LISTEN = _face(_CALM, _CLOSED), _face(_CALM, _OPEN), _face(_SHUT, _CLOSED), _face(_CALM, _CLOSED, True)
ANGRY, SNAP = _face(_CROSS, _CLOSED), _face(_CROSS, _OPEN)


class Pulse(Static):
    """The panel in the top left corner: boots up, then sends pulses for as long as the sweep runs."""

    SPEED, APART, LAST = 42, 0.17, 1.3             # triangles: dots a second, seconds between, box lengths until gone
    FRESH = 10                                     # dots a triangle travels before the ruler covers its sides
    BOOT = 2.1                                     # seconds
    GAP, REST = 2.2, 4.0                           # least and most time between pulses

    def __init__(self, **kw):
        super().__init__(**kw)
        self.began = 0.0
        self.running = False
        self.label, self.part, self.count, self.note = "", 0.0, 0, ""
        self.fired = -99.0
        self.seen: object = None
        self.listening, self.channel = False, 0
        self.traffic: dict[int, float] = {}        # channel -> frames a second
        self.hot: set[int] = set()                 # channels a camera was heard on

    def notice(self, news: object, count: int) -> None:
        """Fire a pulse when the scan has done something, and right away when it turned up a camera."""
        now = time.monotonic()
        if count > self.count:
            self.fired = now
        elif self.running and now - self.began > self.BOOT and (
                now - self.fired > self.REST or news != self.seen and now - self.fired > self.GAP):
            self.fired, self.seen = now, news
        self.count = count

    def render(self) -> Text:
        w, h = self.size.width, self.size.height
        if w < 20 or h < 6:
            return Text("")
        t = time.monotonic() - self.began
        return self.boot(w, h, t) if self.running and t < self.BOOT else self.live(w, h, t)

    def boot(self, w: int, h: int, t: float) -> Text:
        out = Text(no_wrap=True)
        for at, words in ((0.0, "> LOADING SWEEP.APP_"), (0.35, "> LOADED_"), (0.5, "> OPENING RADIOS_")):
            if t > at + 0.18:
                out.append(words[:w], VOLT)
            elif t > at:                           # a solid block wipes the words in
                out.append("█" * round(len(words) * min(1, (t - at) / 0.12)), VOLT)
            out.append("\n")
        rows = max(3, min(5, h - 4))
        box = (w - 1) // 4
        full, gone = 1.05, (t - 1.15) / 0.75       # flash solid at 1.05, then fall apart left to right
        grid = []
        for y in range(rows):
            for x in range(box * 4 + 1):
                bx, inside = x % box, x < box * 4
                edge = "┼" if bx == 0 and y in (0, rows - 1) else "│" if bx == 0 else "─" if y in (0, rows - 1) else \
                    "╲" if inside and round(bx * (rows - 1) / box) == y else " "
                noise = (zlib.crc32(f"{x // 2}.{y}".encode()) % 100) / 100
                if t > full and noise * 0.6 + x / (box * 4) * 0.5 > gone:
                    grid.append(("█" if noise > .25 or gone < 0 else "▒", VOLT))
                elif t > 0.6 + (x // box) * 0.1:
                    grid.append((edge, "#8aa81a"))
                else:
                    grid.append((" ", ""))
            grid.append(("\n", ""))
        for ch, st in grid:
            out.append(ch, st)
        if t > 1.7 and h > rows + 3:
            out.append("> STAND BY_", VOLT)
        return out

    def live(self, w: int, h: int, t: float) -> Text:
        out = Text(no_wrap=True)
        ink = VOLT if self.running else ASH
        head = f"> {self.label}" + ("…" if self.running else "_")
        head = head[:w]
        out.append(head, ink)
        out.append("." * max(0, w - len(head) - 1 - len(self.note)), "#3b3b36")
        out.append(f" {self.note}"[:max(0, w - len(head))] + "\n", ink)
        # seven segments: spent ones textured, the current one solid, the rest outlined
        n = 7
        size = (w - n + 1) // n
        now = n if not self.running else min(n - 1, int(self.part * n))
        hollow = "⣏" + "⣉" * (size - 2) + "⣹"
        for i in range(n):
            out.append("▓" * size if i < now else "█" * size if i == now else hollow,
                       ASH if not self.running else "#a4d010" if i < now else "#5f7412" if i > now else
                       VOLT if t * 3 % 1 < 0.75 else BONE)
            out.append(" " if i < n - 1 else "\n")
        tall = h >= 11
        if tall:
            out.append("\n")
        c = Canvas(w, min(5, h - 4 - 2 * tall) if tall else h - 3)
        px, py = w * 2, c.rows * 4
        mid = py / 2 - 0.5
        fired = time.monotonic() - self.fired
        bark, found = fired < 0.4, self.count > 0
        look = (SNAP if bark else ANGRY) if found else BARK if bark and not self.listening else \
            BLINK if self.running and t % 5 > 4.8 else LISTEN if self.listening else CALM
        x = c.picture(look, HOT if found else ink)
        if self.listening:
            self.draw_channels(c, x + 5, px - 2, t)
        else:
            self.draw_pulse(c, x + 9, px - 2, t, fired, ink)
        c.write(out)
        # the count: lime while empty, hot pink from the first hit, never a reassuring colour at the end
        color = HOT if self.count else VOLT if self.running else ASH
        words = " CAMERAS DETECTED"
        for i in range(3 if tall else 1):
            text = i == 1 or not tall
            out.append((words if text else "").ljust(w - 6)[:w - 6], f"bold {INK} on {color}")
            out.append(f"  {self.count:02d}  " if text else " " * 6, f"bold {color} on #26261f")
            out.append("\n")
        if tall:
            out.append("▔" * 3 + " " * (w - 6) + "▔" * 3, color)
        return out


    def draw_pulse(self, c: Canvas, cx: int, x1: int, t: float, fired: float, ink: str) -> None:
        """A turning crossed circle, and cones that fan out along a ruler with each pulse."""
        bottom = c.rows * 4 - 1
        mid = bottom / 2
        spin = t * 5 if self.running else 0.8
        for i in range(20):
            c.dot(cx + 3.6 * math.cos(i * math.tau / 20), mid + 3.6 * math.sin(i * math.tau / 20), ink)
        c.line(cx - 6 * math.cos(spin), mid - 6 * math.sin(spin), cx + 6 * math.cos(spin), mid + 6 * math.sin(spin), ink)
        x0 = cx + 9
        origin = x0 + 5
        # Four triangles share one corner that never moves, and their fronts run along the ruler and out of
        # the box. Each has a brightness of its own, the same all over, that drops as its front moves on.
        edge = c.cols * 2 - 1 - origin
        fronts = [(fired - 0.12 - i * self.APART) * self.SPEED for i in range(4)]
        fronts = [f for f in fronts if 0 < f < edge * self.LAST]

        def wave(front: float) -> None:
            style = mix(HOT if self.count else VOLT, INK, front / (edge * self.LAST))
            for d in range(min(edge, round(front)) + 1):
                for y in (-mid, mid):
                    c.dot(origin + d, mid + y * min(1, d / front), style)
            c.line(origin + front, 0, origin + front, bottom, style)

        # Oldest first, so where two share a cell the brighter one shows. A cell has one colour, so a dim wave
        # lights up in the ruler's cells. That suits a front crossing the ruler, but the long flat sides would
        # turn the corner into a bright blob, so there they pass behind it.
        for f in (f for f in fronts if f >= self.FRESH):
            wave(f)
        if fronts:
            c.wipe(x0, x1, mid)
            c.wipe(x1, x1, mid + 2)                # the foot of the end cap
            for f in (f for f in fronts if f < self.FRESH):
                wave(f)
            top = round(mid) // 4 * 4
            for f in (f for f in fronts if self.FRESH <= f <= edge):
                c.line(origin + f, top, origin + f, top + 3, ink)
            if self.FRESH <= fronts[-1] < edge:    # the corner they all share
                for d in (1, 2):
                    for y in (-0.7, 0.7):
                        c.dot(origin + d, mid + y * d, ink)
        else:
            c.line(origin, 0, origin, bottom, ink)
        c.line(x0, mid, x1, mid, ink)
        for x in (x0, x1):
            c.line(x, mid - 2, x, mid + 2, ink)

    def draw_channels(self, c: Canvas, x0: int, x1: int, t: float) -> None:
        """How much is heard on each channel, with sound rolling from the bars to the wolf's ear."""
        base, ear = c.rows * 4 - 3, 5
        busy = sorted(sorted(self.traffic, key=self.traffic.get)[-16:])
        if self.channel and self.channel not in busy:
            busy = sorted(busy + [self.channel])
        step = (x1 - x0 - 4) / max(8, len(busy))
        top = math.log1p(max(self.traffic.values(), default=1) or 1)
        bars = [(x0 + 4 + step * (i + 0.5), ch, round(1 + (base - 5) * math.log1p(self.traffic.get(ch, 0)) / top)
                 if self.traffic.get(ch) else 0) for i, ch in enumerate(busy)]
        for i, (x, ch, tall) in enumerate(bars):   # waves first, so the bars stay on top
            if tall:
                go = (t * 0.45 + i * 0.381966) % 1
                wx, wy = x + (x0 - x) * go, (base - tall - 1) + (ear - (base - tall - 1)) * go
                size = 1.5 + 2.5 * go
                st = HOT if ch in self.hot else VOLT if ch == self.channel else "#76921a" if go > 0.5 else "#4c5c14"
                for k in range(-4, 5):
                    c.dot(wx + (k / 4) ** 2 * size * 0.6, wy + k / 4 * size, st)
        c.line(x0, base, x1, base, VOLT)
        for x in (x0, x1):
            c.line(x, base - 2, x, base + 2, VOLT)
        for x, ch, tall in bars:
            if tall:
                for d in (0, 1):
                    c.line(x + d, base - 1, x + d, base - tall, HOT if ch in self.hot else VOLT if ch == self.channel else "#76921a")
            if ch == self.channel:
                c.line(x + 3, 0, x + 3, base + 2, BONE)


class Radar(Static):
    """A turning wedge that lights up contacts. Loud ones sit near the middle; the direction is
    only for looks, one antenna cannot tell where a signal comes from."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.contacts: dict[str, Contact] = {}
        self.dim: set[str] = set()                 # seen, not examined yet
        self.active = True
        self.cells: list[tuple[float, str, bool]] = []   # (angle, resting character, inside)
        self.shape = (0, 0)

    def spot(self, key: str, signal: int | None) -> tuple[float, float]:
        h = zlib.crc32(key.encode())
        far = (0.45 + (h >> 16) % 45 / 100) if signal is None else max(0.15, min(0.92, (-signal - 25) / 65))
        return h % 3600 / 3600 * math.tau, far

    def layout_cells(self, w: int, h: int) -> None:
        """Everything that does not move, worked out once per size."""
        self.shape, self.cells = (w, h), []
        self.cx, self.cy = (w - 1) / 2, (h - 1) / 2
        self.ry = min(self.cy, self.cx / 2)
        for y in range(h):
            for x in range(w):
                dx, dy = (x - self.cx) / 2 / self.ry, (y - self.cy) / self.ry
                d, ch = math.hypot(dx, dy), " "
                if d <= 1.02:
                    if min(abs(d - q) for q in (0.98, 0.64, 0.31)) < 0.36 / self.ry:
                        ch = "•" if d > 0.9 else "·"
                    elif abs(dx) < 0.25 / self.ry or abs(dy) < 0.5 / self.ry:
                        ch = "+" if abs(dx) < 0.25 / self.ry and abs(dy) < 0.5 / self.ry else "·"
                elif (x in (0, w - 1)) and (y in (0, h - 1)):
                    ch = "+"                        # registration marks in the corners
                self.cells.append((math.atan2(dy, dx), ch, d <= 1.02))

    def render(self) -> Text:
        w, h = self.size.width, self.size.height
        if w < 10 or h < 5:
            return Text("")
        if self.shape != (w, h):
            self.layout_cells(w, h)
        beam = time.monotonic() * 1.8 % math.tau
        blips = {}
        rank = sorted(self.contacts.values(), key=lambda c: -ORDER.index(c.level))
        for key, sig, level in [(k, None, UNKNOWN) for k in self.dim if k not in self.contacts] + [(c.key, c.signal, c.level) for c in rank]:
            a, far = self.spot(key, sig)
            at = round(self.cy + math.sin(a) * far * self.ry) * w + round(self.cx + math.cos(a) * far * self.ry * 2)
            blips[at] = (level, (beam - a) % math.tau < 0.6 and self.active)
        out, run, style = Text(no_wrap=True), "", ""
        for i, (angle, ch, inside) in enumerate(self.cells):
            st = ASH if inside or ch == "+" else ""
            behind = (beam - angle) % math.tau if inside and self.active else 9
            if behind < 0.55:                       # flat wedge, then it breaks up into dither
                ch, st = "█", VOLT
            elif behind < 1.5:
                ch, st = ("▓" if behind < 0.8 else "▒" if behind < 1.1 else "░"), "#7f9f10" if behind < 1.1 else "#4c5c14"
            if i in blips:
                level, lit = blips[i]
                on = f" on {VOLT}" if behind < 0.55 else ""
                ch, st = ICON[level], f"bold {INK if on else BONE if lit and level in FLAGGED else STYLE[level]}{on}"
            if i and i % w == 0:
                run += "\n"
            if st != style:
                out.append(run, style)
                run, style = "", st
            run += ch
        out.append(run, style)
        return out


class Meter(ModalScreen):
    """Homing in on one device. A diamond closes in as the signal gets louder; a full turn on the spot
    gives a rough direction, because the body holding the laptop blocks what comes from behind."""

    BINDINGS = [Binding("escape", "back", "Back"), Binding("q,f", "close", "Stop homing in"),
                Binding("t,space", "turn", "Turn on the spot"), Binding("g", "log", "Log this signal")]
    W, H = 74, 20
    READY, TURN, BINS = 3, 24, 24                  # seconds to get ready, seconds for the circle, slices of it
    COOL, WARM = (VOLT, "#93bf0a", "#566f0c", "#2a360c"), (HOT, "#b81f4c", "#701330", "#3d0b1a")
    FAINT = "#3a3a34"

    def __init__(self, contact: Contact):
        super().__init__()
        self.contact, self.history, self.channel, self.heard = contact, deque(maxlen=64), 0, 0.0
        self.last: tuple[int, float] | None = None # newest signal and its clock time
        self.loudest: int | None = None
        self.range, self.turning = 31.0, 0.0       # size of the diamond; when the turn starts, 0 when walking
        self.slices: list[list[int]] = []
        self.circle: homing.Turn | None = None     # a turn measured by the phone, instead of by the clock
        self.shown = 0.0

    def compose(self) -> ComposeResult:
        yield Static(id="meter")

    def on_mount(self) -> None:
        self.set_interval(0.1, self.draw)

    def feed(self, channel: int, signal: int | None) -> None:
        self.channel = channel
        self.history.append(signal)
        if signal is not None:
            self.heard, self.last = time.monotonic(), (signal, time.time())
            self.loudest = signal if self.loudest is None else max(signal, self.loudest)
            gone = self.heard - 0.25 - self.turning    # the middle of the half second it was heard in
            if self.turning and not self.circle and 0 <= gone < self.TURN:
                self.slices[int(gone / self.TURN * self.BINS)].append(signal)

    def heard_at(self, readings) -> None:
        """Every reading with its own moment, for the turn the phone measures."""
        if self.circle:
            for when, dbm in readings:
                self.circle.heard(when, dbm)

    def action_turn(self, by_phone: bool = False) -> None:
        self.turning, self.slices = time.monotonic() + self.READY, [[] for _ in range(self.BINS)]
        self.circle = None
        track = self.app.phone.turned() if by_phone or self.is_attached and self.app.phone.linked else None
        if track and (by_phone or track.times and time.time() - track.times[-1] < 2):
            self.turning, self.circle = time.monotonic(), homing.Turn(time.time())
            self.slices = self.circle.slices

    def end_turn(self) -> None:
        self.turning, self.circle = 0.0, None

    def measure(self) -> tuple[str, float | None] | None:
        """The phone's turn so far. The phone gets the same picture."""
        answer = self.circle.answer(self.app.phone.turned(), time.time())
        if time.monotonic() - self.shown > 0.2:
            self.shown = time.monotonic()
            self.app.phone.show_turn(self.circle, answer)
        return answer

    def action_log(self) -> None:
        signal, heard = self.last or (None, 0.0)
        self.app.log_signal(self.contact, "homing in", signal, heard, self.channel if self.last else 0, self.loudest)

    def action_back(self) -> None:
        if self.turning:
            self.end_turn()
        else:
            self.action_close()

    def action_close(self) -> None:
        self.app.send(do="stop")
        self.dismiss()

    # ---- drawing -------------------------------------------------------------------------
    def draw(self) -> None:
        box = self.query_one("#meter", Static)
        box.update(self.picture() if self.app.size.width >= self.W and self.app.size.height >= self.H else self.plain())

    def reading(self) -> tuple[int | None, float, str]:
        """(dBm now, 0 to 1, word for it)"""
        last = sorted([s for s in self.history if s is not None][-3:])
        if not last:
            return None, 0.0, "SEARCHING"
        now = last[len(last) // 2]
        level = max(0.0, min(1.0, (now + 95) / 65))
        return now, level, "RIGHT HERE" if level > .85 else "CLOSE" if level > .6 else "CLOSER" if level > .35 else "FAR"

    def note(self) -> str:
        if not self.heard:
            return f"{SPIN[int(time.monotonic() * 8) % 4]} trying every channel"
        if (quiet := time.monotonic() - self.heard) > 3:
            return f"quiet {quiet:.0f} s, hang on"
        old = [s for s in list(self.history)[-12:-4] if s is not None]
        new = [s for s in list(self.history)[-4:] if s is not None]
        d = sum(new) / len(new) - sum(old) / len(old) if old and new else 0
        return "▲ warmer" if d > 2 else "▼ colder" if d < -2 else "─ steady"

    def plain(self) -> Text:
        now, _, word = self.reading()
        return Text(f"{word}  {now if now is not None else '--'} dBm  {self.note()}", VOLT)

    def picture(self) -> Text:
        now, level, word = self.reading()
        t = time.monotonic()
        pal = self.WARM if level > .85 else self.COOL
        name, sub, note, keys = clean(self.contact.name)[:20].upper(), f"{now} dBm" if now is not None else "-- dBm", self.note(), "[T] turn  [G] log  [ESC] stop"
        tab, heading, found = "RANGE", 0.0, None
        c = Canvas(32, 16)
        if self.turning:
            pal, gone, keys = self.COOL, t - self.turning, "[T] again  [G] log  [ESC] back"
            tab = "TURN"
            if self.circle:
                answer = self.measure()
                gone = self.circle.done * self.TURN
                if answer:
                    (word, found), gone = answer, self.TURN
                    tab, sub = "LOUDEST" if found is not None else "RESULT", "a rough guess" if found is not None else "try again"
                    note = "from your start" if found is not None else "lost some of the turning" if word == "CAN'T TELL" else "did not hear enough" if word == "TOO QUIET" else "same all round"
                    heading, pal = found or 0.0, self.WARM if found is not None else self.COOL
                else:
                    heading = math.radians(self.circle.furthest)
                    word, sub = "TURN RIGHT SLOWLY", f"{max(0, self.circle.FULL - self.circle.furthest):.0f}° left"
                    note, name = "measured by the phone", f"[ {self.circle.furthest:03.0f}° ]"
            elif gone < 0:
                word, sub, note = "GET READY", f"in {math.ceil(-gone)} s", "laptop at your chest"
            elif gone < self.TURN:
                heading = gone / self.TURN * math.tau
                word, sub = "TURN RIGHT SLOWLY", f"{math.ceil(self.TURN - gone)} s left"
                note, name = "one full circle", f"[ {math.degrees(heading):03.0f}° ]"
            else:
                word, found = homing.bearing(self.slices)
                tab, sub = "LOUDEST" if found is not None else "RESULT", "a rough guess" if found is not None else "try again"
                note = "from your start" if found is not None else "did not hear enough" if word == "TOO QUIET" else "same all round"
                heading, pal = found or 0.0, self.WARM if found is not None else self.COOL
            self.draw_turn(c, pal, max(0.0, min(1.0, gone / self.TURN)), found)
        else:
            goal = 31 - 15 * level if now is not None else 17 + t * 12 % 14
            self.range = goal if now is None else self.range + (goal - self.range) * 0.25
            self.draw_range(c, pal)
        self.diamond(c, 8, BONE)
        self.diamond(c, 3, pal[0])
        for d in (0, 1.3):                         # the chevron is the way you face
            self.turned(c, [(-4, -10 + d), (0, -14 + d), (4, -10 + d)], heading, pal[0])

        grid = [[(" ", "")] * self.W for _ in range(self.H)]

        def put(x: int, y: int, text: str, style: str) -> None:
            for i, ch in enumerate(text):
                if 0 <= x + i < self.W and 0 <= y < self.H:
                    grid[y][x + i] = (ch, style)

        for y in range(self.H):
            put(1, y, "│", BONE)
            put(self.W - 2, y, "│", BONE)
        for y in (0, self.H - 1):
            put(1, y, "─" * (self.W - 2), BONE)
            put(0, y, " ○ ", f"{INK} on {BONE}")
            put(self.W - 3, y, " ○ ", f"{INK} on {BONE}")
        put(self.W // 2 - 1, self.H - 1, "[+]", f"bold {BONE}")
        put(self.W // 2 - 11, 0, f"{name:^22}", f"bold {INK} on {pal[0]}")
        for y, (bits, ink) in enumerate(zip(c.bits, c.ink)):
            for x, (b, st) in enumerate(zip(bits, ink)):
                if b:
                    put(4 + x, 2 + y, chr(0x2800 + b), st)
        x, w = 38, self.W - 41
        put(x, 2, f"{self.contact.address}  /  CH {self.channel:02d}" if self.channel else self.contact.address, ASH)
        put(x, 4, f" {tab} ", f"bold {INK} on {pal[0]}")
        fits = len(big(word)[0]) <= w + 1
        still = tab in ("LOUDEST", "RESULT") and fits   # the answer holds still, the rest scrolls
        for i, row in enumerate(big(word if still else word + " - ")):
            at = int(t * 9) % len(row)
            text = row.rstrip().ljust(len(row) - 1).center(w) if still else (row * (w // len(row) + 2))[at:at + w]
            put(x, 5 + i, text, f"{INK} on {pal[0]}")
        put(x + w - len(sub) - 2, 8, f" {sub} ", f"bold {INK} on {pal[0]}")
        put(x, 8, note[:w - len(sub) - 3], BONE)
        self.draw_history(put, x, 10, pal)
        put(x, 16, "╱" * w, self.FAINT)
        if self.contact.logged:
            put(x, 16, f" LOGGED {self.contact.logged} ", f"bold {INK} on {BONE}")
        put(x, 17, keys, ASH)
        out = Text(no_wrap=True)
        for y, row in enumerate(grid):
            for ch, st in row:
                out.append(ch, st)
            if y < self.H - 1:
                out.append("\n")
        return out

    def draw_history(self, put, x: int, y: int, pal) -> None:
        """The last 16 seconds as stacks of blocks, one a second, newest at the right."""
        past = list(self.history)[-32:]
        pairs = [past[max(0, i - 2):i] for i in range(len(past), 0, -2)][:16]
        for i, pair in enumerate(pairs):
            heard = [s for s in pair if s is not None]
            tall = max(1, min(5, math.ceil((max(heard) + 95) / 13))) if heard else 0
            style = pal[0] if i < 3 else pal[1] if i < 8 else pal[2]
            for k in range(tall):
                put(x + 30 - 2 * i, y + 4 - k, "■", style)
            if not tall:
                put(x + 30 - 2 * i, y + 4, "·", self.FAINT)

    def turned(self, c: Canvas, points, an: float, style: str) -> None:
        at = [(31 + x * math.cos(an) - y * math.sin(an), 31 + x * math.sin(an) + y * math.cos(an)) for x, y in points]
        for (x0, y0), (x1, y1) in zip(at, at[1:]):
            c.line(x0, y0, x1, y1, style)

    def diamond(self, c: Canvas, r: float, style: str, step: float = 1) -> None:
        corners = [(0, -r), (r, 0), (0, r), (-r, 0), (0, -r)]
        n = max(1, int(r / step))
        for (x0, y0), (x1, y1) in zip(corners, corners[1:]):
            for i in range(n + 1):
                c.dot(31 + x0 + (x1 - x0) * i / n, 31 + y0 + (y1 - y0) * i / n, style)

    def draw_range(self, c: Canvas, pal) -> None:
        for r in (17, 24, 31):
            self.diamond(c, r, self.FAINT, 3)
        past = [s for s in list(self.history)[:-3] if s is not None][-9::3]
        for i, s in enumerate(past):               # where it has been
            self.diamond(c, 31 - 15 * max(0.0, min(1.0, (s + 95) / 65)), pal[3 if i < len(past) - 1 else 2], 2)
        for d in (-.8, 0, .8):
            self.diamond(c, self.range + d, pal[0])

    def draw_turn(self, c: Canvas, pal, done: float, found: float | None) -> None:
        """Loudness all the way round, filling a diamond as the turn goes on."""
        self.diamond(c, 31, self.FAINT, 3)
        self.diamond(c, 17, self.FAINT, 3)

        def ray(an: float, r0: float, r1: float, style: str) -> None:
            x, y = math.sin(an), -math.cos(an)
            edge = abs(x) + abs(y)
            c.line(31 + x * r0 / edge, 31 + y * r0 / edge, 31 + x * r1 / edge, 31 + y * r1 / edge, style)

        level = homing.smooth(self.slices)
        known = [v for v in level if v is not None]
        for i, v in enumerate(level):
            if v is None or not self.slices[i]:
                continue
            part = (v - min(known)) / max(6.0, max(known) - min(known))
            for k in range(8):
                an = (i + k / 8) / self.BINS * math.tau
                if an <= done * math.tau:
                    ray(an, 17, 18 + 13 * part, pal[0] if part > .75 else pal[1] if part > .4 else pal[2])
        if 0 < done < 1:
            ray(done * math.tau, 17, 31, BONE)


class SweepApp(App):
    TITLE = "CARTOGRAPHER"
    CSS = """
    Screen { background: #0a0a0a; color: #eceae0; }
    #title { height: 3; background: #c8ff00; color: #0a0a0a; }
    #top { height: 15; margin: 1 1 0 1; }
    #pulse { width: 42; height: 15; }
    #radar { width: 32; height: 15; margin: 0 0 0 1; }
    #side { width: 1fr; margin: 0 0 0 2; }
    #headline { height: 3; }
    #micro { height: 2; color: #7d7b74; }
    #log { height: 1fr; color: #7d7b74; }
    #tiles { height: 4; margin: 1 1 0 1; }
    .tile { width: 1fr; height: 4; margin: 0 1 0 0; padding: 0 1; background: #1b1b1a; color: #7d7b74; }
    .tile.run { background: #c8ff00; color: #0a0a0a; }
    .tile.done { background: #eceae0; color: #0a0a0a; }
    .tile.skip { background: #ff4a1c; color: #0a0a0a; }
    #chips { height: 1; margin: 1 1 0 1; }
    DataTable { overflow-x: hidden; height: 1fr; min-height: 4; margin: 0 1; background: #0a0a0a; }
    DataTable > .datatable--header { background: #0a0a0a; color: #7d7b74; text-style: none; }
    DataTable > .datatable--odd-row { background: #0a0a0a; }
    DataTable > .datatable--even-row { background: #131312; }
    DataTable > .datatable--cursor { background: #35351f; }
    DataTable, #detailbox { scrollbar-color: #7d7b74; scrollbar-background: #1b1b1a; scrollbar-color-hover: #c8ff00; scrollbar-color-active: #c8ff00; scrollbar-size: 1 1; }
    #detailbox { height: 6; margin: 0 1; padding: 0 1; background: #1b1b1a; border-left: thick #c8ff00; }
    #banner { height: auto; max-height: 3; margin: 0 1; color: #ff4a1c; }
    Footer { background: #1b1b1a; }
    FooterKey .footer-key--key { background: #c8ff00; color: #0a0a0a; }
    Meter { align: center middle; background: #000000 75%; }
    #meter { width: 74; height: 20; background: #0a0a0a; }
    #link { width: 100%; height: 100%; background: #0a0a0a; }
    .low #title { height: 1; }
    .small #top { height: 8; margin: 0 1; }
    .small #pulse { height: 8; }
    .small #radar { width: 18; height: 8; }
    .narrow #radar { display: none; }
    .narrow #pulse { width: 36; }
    .small #tiles, .small .tile { height: 3; }
    .small #tiles, .small #chips { margin: 0 1; }
    .small #detailbox { height: 3; }
    .small #banner { max-height: 2; }
    """
    BINDINGS = [
        Binding("s", "sweep", "Sweep again"),
        Binding("l", "listen", "Listen again"),
        Binding("f", "find", "Home in"),
        Binding("g", "log", "Log signal"),
        Binding("p", "phone", "Phone link"),
        Binding("a", "all", "Show all"),
        Binding("e", "export", "Export"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, networks=(), seconds: int = 90, listener: subprocess.Popen | None = None, no_listen: str = ""):
        super().__init__()
        self.networks, self.seconds, self.listener, self.no_listen = list(networks), seconds, listener, no_listen
        self.contacts: dict[str, Contact] = {}
        self.stages: list[Stage] = []
        self.lines: deque[str] = deque(maxlen=40)
        self.warnings: list[str] = []
        self.show_all = self.dirty = self.running = self.listening = False
        self.finished, self.unlinked = asyncio.Event(), asyncio.Event()
        self.meter: Meter | None = None
        self.order: list[str] = []
        self.began = self.ended = time.monotonic()
        self.stamp: stamp.Stamp | None = None
        self.phone = PhoneLink(self)
        self.traffic: list = []                    # [channel, frames a second], for the phone
        self.tuned = 0

    # ---- layout --------------------------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Static(id="title")
        with Horizontal(id="top"):
            yield Pulse(id="pulse")
            with Vertical(id="side"):
                yield Static(id="headline")
                yield Static(id="micro")
                yield Static(id="log")
            yield Radar(id="radar")
        with Horizontal(id="tiles"):
            for i in range(4):
                yield Static(id=f"tile{i}", classes="tile")
        yield Static(id="chips")
        yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
        with VerticalScroll(id="detailbox"):
            yield Static(id="detail")
        yield Static(id="banner")
        yield Footer(show_command_palette=False)

    def on_resize(self, event) -> None:
        self.screen.set_class(event.size.height < 40, "small")
        self.screen.set_class(event.size.height < 28 or event.size.width < 64, "low")
        self.screen.set_class(event.size.width < 118, "narrow")

    def on_mount(self) -> None:
        t = self.query_one(DataTable)
        for key, label, width in (("level", "Verdict", 13), ("name", "What", 27), ("signal", "Signal", 10),
                                  ("where", "Where", 21), ("address", "Address", 17)):
            t.add_column(label, key=key, width=width)
        t.focus()
        sweep.say = self.log_line
        if self.listener:
            self.read_listener()
        self.set_interval(1 / 12, self.animate_all)
        self.set_interval(0.5, self.refresh_table)
        self.set_interval(0.5, self.phone.push)
        self.action_sweep()

    def log_line(self, msg: str) -> None:          # called from threads too, only touches the deque
        if msg.strip():
            self.lines.append(f"{time.strftime('%H:%M:%S')}  {clean(msg.strip())}")

    # ---- drawing -------------------------------------------------------------------------
    def animate_all(self) -> None:
        if len(self.screen_stack) != 1 or not self.query("#banner"):
            return                                 # homing in, or starting up or closing down
        now = time.monotonic()
        radar = self.query_one(Radar)
        if self.running or radar.active:
            radar.active, radar.contacts = self.running, self.contacts
            radar.refresh()
        self.query_one("#title", Static).update(title_bar(
            "SWEEP", self.stamp, (now if self.running else self.ended) - self.began, self.size.width, not self.screen.has_class("low")))

        cameras = sum(c.level == CAMERA for c in self.contacts.values())
        pulse = self.query_one(Pulse)
        verbs = {"NETWORK": "SENDING PULSES", "WI-FI": "SCANNING AIRWAVES", "BLUETOOTH": "CALLING BEACONS", "LISTENING": "LISTENING IN"}
        on = next((st for st in self.stages if st.state == RUN), None)
        if self.running or pulse.running or not pulse.label or time.monotonic() - pulse.fired < 3:
            pulse.running, pulse.began = self.running, self.began
            pulse.label = verbs.get(on.title, on.title) if on else "STAND BY" if self.running else "SWEEP COMPLETE"
            finished = sum(st.state in (DONE, SKIP) for st in self.stages)
            pulse.part = (finished + ((0.5 if on.part is None else on.part) if on else 0)) / max(1, len(self.stages))
            pulse.note = f"{finished + bool(on):02d}/{len(self.stages):02d}"
            pulse.listening = bool(on and on.title == "LISTENING")
            pulse.notice((on.title, on.note) if on else None, cameras)
            pulse.refresh()
        flagged = sum(c.level in FLAGGED for c in self.contacts.values())
        step = next((i for i, st in enumerate(self.stages) if st.state == RUN), None)
        word = self.stages[step].title if step is not None else f"{cameras} CAMERA{'S' * (cameras != 1)}" if not self.running else ""
        rows = big(word)
        shift = int(now * 12) % 23                 # a short sideways glitch now and then
        head = Text(no_wrap=True)
        for i, row in enumerate(rows):
            slip = "  " if self.running and shift == i else ""
            head.append(slip + row + "\n", ALERT if cameras and not self.running else PINK if slip else BONE)
        self.query_one("#headline", Static).update(head)
        micro = Text(no_wrap=True, style=ASH)
        micro.append(f"{'+' * (int(now * 3) % 4 + 1) if self.running else '+':<4} ", VOLT)
        micro.append(f"CONTACTS {len(self.contacts):03d} / FLAGGED {flagged:03d}\n")
        self.query_one("#micro", Static).update(micro)
        room = max(1, self.query_one("#log").size.height)
        log = Text(no_wrap=True)
        for i, line in enumerate(tail := list(self.lines)[-room:]):
            log.append(line + "\n", BONE if i == len(tail) - 1 and self.running else ASH)
        self.query_one("#log", Static).update(log)

        for i, st in enumerate(self.stages):
            tile = self.query_one(f"#tile{i}", Static)
            for c in (RUN, DONE, SKIP):
                tile.set_class(st.state == c, c)
            room = max(8, tile.size.width)
            t = Text(no_wrap=True)
            mark = {WAIT: "○", RUN: SPIN[int(now * 8) % 4], DONE: "■", SKIP: "×"}[st.state]
            t.append(f"0{i + 1}{mark:>{room - 2}}\n")
            t.append(f"{st.title}\n", "bold")
            t.append(fit(st.note, room, 1 if st.state == RUN else max(1, tile.size.height - 2)))
            if st.state == RUN:
                n = round(max(0, min(1, st.part)) * room) if st.part is not None else 0
                t.append("\n" + ("█" * n + "░" * (room - n) if st.part is not None
                                 else "".join("█" if (x - int(now * 14)) % room < 5 else "░" for x in range(room))))
            tile.update(t)

    def refresh_table(self) -> None:
        if not self.dirty or len(self.screen_stack) != 1 or not self.query("#banner"):
            return
        self.dirty = False
        chips = Text(no_wrap=True)
        for lv in ORDER:
            n = sum(c.level == lv for c in self.contacts.values())
            chips.append(f" {ICON[lv]} {SHORT[lv]} {n} ", f"bold {INK} on {STYLE[lv]}" if n and lv in FLAGGED else STYLE[lv])
            chips.append(" ")
        self.query_one("#chips", Static).update(chips)
        t = self.query_one(DataTable)
        at = self.order[t.cursor_row] if t.cursor_row < len(self.order) and t.cursor_row > 0 else None
        shown = [c for c in self.contacts.values() if self.show_all or c.level not in (UNKNOWN, FINE)]
        shown.sort(key=lambda c: (ORDER.index(c.level), -(c.signal if c.signal is not None else -999), c.name.lower()))
        self.order = [c.key for c in shown]
        t.clear()
        now = time.monotonic()
        for c in shown:
            st = STYLE[c.level]
            fresh = now - c.listed < 1.5
            t.add_row(Text(f" {SHORT[c.level]:<12}", (f"bold {INK} on {BONE if fresh else st}") if c.level in FLAGGED else st), Text(clean(c.name)[:27], "bold " + BONE if c.level in FLAGGED else ASH),
                      Text(bars(c.signal), VOLT), Text(clean(c.where)[:21], ASH), Text(c.address, ASH), key=c.key)
            if now - c.listed < 1.5:
                self.dirty = True                  # once more, to end the flash
        if at in self.order:
            t.move_cursor(row=self.order.index(at), animate=False)
        self.show_detail()

    def selected(self) -> Contact | None:
        row = self.query_one(DataTable).cursor_row
        return self.contacts.get(self.order[row]) if 0 <= row < len(self.order) else None

    def show_detail(self) -> None:
        if not self.query("#detail"):
            return
        c, t = self.selected(), Text()
        if c:
            t.append(f"{clean(c.name)}  ", "bold " + STYLE[c.level])
            t.append(LEVELS[c.level], STYLE[c.level])
            if c.logged:
                t.append("  ")
                t.append(f" LOGGED {c.logged} ", f"bold {INK} on {VOLT}")
            for w in c.why:
                t.append(f"\n/ {clean(w)}")
        else:
            t.append("Nothing flagged so far." if self.running else "Nothing flagged. That is not an all-clear.", ASH)
        self.query_one("#detail", Static).update(t)

    def on_data_table_row_highlighted(self, _) -> None:
        self.show_detail()

    # ---- contacts ------------------------------------------------------------------------
    def put(self, key: str, level: str, name: str, address: str, where: str, why, signal=None, on_air=False) -> None:
        """Add a contact, or merge what another check says about the same device."""
        old = self.contacts.get(key)
        c = old or Contact(key, level, name, address, where, listed=time.monotonic())
        if old:
            if ORDER.index(level) < ORDER.index(c.level):
                c.level, c.listed = level, time.monotonic()
            c.where = c.where or where
        # a new figure for "sends a steady stream (about N kbit/s)" replaces the old one
        same = lambda w: re.sub(r"\d+", "#", w)
        fresh = {same(w) for w in why}
        c.why = [w for w in c.why if same(w) not in fresh] + list(dict.fromkeys(why))
        if signal is not None:
            c.signal, c.heard = signal, time.time()
        c.on_air |= on_air
        self.contacts[key] = c
        self.dirty = True

    def add_host(self, e: sweep.Evidence) -> None:
        level, why = sweep.judge(e)
        h = e.host
        name = h.hostname or next(iter(e.names), "") or h.vendor or "no name"
        self.put(h.mac or h.ip, level, name, h.mac or h.ip, h.ip, why, on_air=bool(h.mac))

    # ---- the sweep -----------------------------------------------------------------------
    def action_sweep(self) -> None:
        if self.running:
            self.notify("Already sweeping.")
            return
        self.contacts.clear()
        self.warnings.clear()
        self.dirty = self.running = True
        self.stamp = stamp.take(scan.parse_networks(" ".join(self.networks)) if self.networks else [])
        self.began = time.monotonic()
        self.query_one("#banner", Static).update("")
        self.stages = [Stage(t) for t in ("NETWORK", "WI-FI", "BLUETOOTH", "LISTENING")]
        self.run_sweep()

    @work(group="sweep", exclusive=True)
    async def run_sweep(self) -> None:
        net, wifi, blue, _ = self.stages
        radar = self.query_one(Radar)
        if hosting := self.phone.by == "wifi":     # the card can not host a network and look around at once
            await self.pause_phone()
        for stage, step in ((net, self.do_network), (wifi, self.do_wifi), (blue, self.do_bluetooth)):
            stage.state = RUN
            try:
                await step(stage)
            except Exception as err:               # one broken check must not hide the others
                stage.state, stage.note = SKIP, f"failed: {err}"
                self.log_line(f"{stage.title}: {err}")
            if stage.state == RUN:
                stage.state = DONE
        radar.dim = set()
        await self.do_listen()
        if hosting:
            self.phone.start("wifi")
        self.finish()

    async def pause_phone(self) -> None:
        self.phone.away = time.time() + self.seconds + 60
        self.phone.push()
        await asyncio.sleep(0.6)                   # so that the phone hears it
        self.unlinked.clear()
        self.phone.stop()
        try:
            await asyncio.wait_for(self.unlinked.wait(), 60)
        except asyncio.TimeoutError:
            self.warnings.append("Wi-Fi was slow to come back after hosting the phone.")

    def action_halt(self) -> None:
        """Stop the sweep where it is and keep what it found."""
        if self.running:
            self.workers.cancel_group(self, "sweep")
            if self.listening:
                self.send(do="stop")
                self.listening = False
            for st in self.stages:
                if st.state in (WAIT, RUN):
                    st.state, st.note = SKIP, "stopped"
            self.warnings.append("The sweep was stopped early.")
            self.finish()

    async def do_network(self, st: Stage) -> None:
        st.note, st.part = "finding devices", 0
        jobs = await asyncio.to_thread(sweep.plan, self.networks)
        if not jobs:
            st.state, st.note = SKIP, "not connected, listening will cover more"
            self.warnings.append("Not connected to a network, so only what is in radio range was checked.")
            return
        everything = []
        radar = self.query_one(Radar)
        for i, job in enumerate(jobs):
            def seen(found):
                radar.dim = set(found.values())
                st.note = f"{len(found)} devices on {job[0]}"
                st.part = min(0.4, (st.part or 0) + 0.12)

            def checked(e, done, total):
                st.part, st.note = 0.4 + 0.6 * done / total, f"checking {done} of {total}"
                self.add_host(e)

            ev = await sweep.sweep_network(*job, seen=seen, checked=checked)
            for e in ev:
                if e.role == SELF:
                    self.add_host(e)
            if warn := sweep.isolation_warning(ev):
                self.warnings.append(warn)
            everything += ev
        st.note = count(len(everything), "device")

    async def do_wifi(self, st: Stage) -> None:
        st.note = "scanning the airwaves"
        aps, note = await asyncio.to_thread(sweep.airspace)
        for a in aps:
            if why := sweep.judge_ap(a):
                self.add_ap(a.bssid, a.ssid, round(a.signal / 2 - 100), why)
        st.note = f"{count(len(aps), 'network')}, {sum(not a.ssid for a in aps)} hidden" + (f". {note}" if note else "")
        if note:
            st.state = SKIP
            self.warnings.append(f"Wi-Fi names not fully checked: {note}.")

    def add_ap(self, mac: str, name: str, dbm: int, why: str) -> None:
        self.put(mac or name, LOOK if "gadget chip" in why else CAMERA, name or "(hidden network)", mac, "its own Wi-Fi network",
                 [why], dbm, on_air=bool(mac))

    async def do_bluetooth(self, st: Stage) -> None:
        if self.phone.linked:                      # it hears more, and the link needs this radio
            st.note = "the phone listens for these"
            return
        st.note = "listening for beacons"
        beacons, note = await asyncio.to_thread(sweep.bluetooth)
        for b in beacons:
            if hit := sweep.judge_beacon(b):
                self.put("bt " + b.mac, hit[0], b.name or hit[1], b.mac, "Bluetooth", [hit[1]], b.rssi)
        st.note = note or count(len(beacons), "device")
        if note:
            st.state = SKIP
            self.warnings.append(f"Bluetooth not checked: {note}.")

    async def do_listen(self) -> None:
        st = self.stages[3]
        if self.no_listen or not self.listener or self.listener.poll() is not None:
            st.state, st.note = SKIP, self.no_listen or "the listener is not running"
            self.warnings.append(f"Other Wi-Fi networks not listened to: {st.note}.")
            return
        st.state, st.note, st.part = RUN, "starting, Wi-Fi drops meanwhile", 0
        self.listening = True
        self.finished.clear()
        self.send(do="listen", seconds=self.seconds)
        try:
            await asyncio.wait_for(self.finished.wait(), self.seconds + 90)
        except asyncio.TimeoutError:
            self.send(do="stop")
            st.state, st.note = SKIP, "no answer from the listener"
            self.warnings.append("Listening did not finish.")
        self.listening = False
        if st.state == RUN:
            st.state = DONE

    def finish(self) -> None:
        self.running, self.ended = False, time.monotonic()
        self.dirty = True
        n = sum(c.level == CAMERA for c in self.contacts.values())
        self.log_line(f"Sweep finished: {n} likely cameras.")
        t = Text()
        if self.warnings:
            t.append(" NOTE ", f"bold {INK} on {ALERT}")
            t.append(" " + " ".join(self.warnings) + "\n", BONE)
        t.append("Never an all-clear: wired, sleeping, cellular and memory-card cameras stay invisible. "
                 "Neighbours' gear shows up too. Use a flashlight as well.", ASH)
        self.query_one("#banner", Static).update(t)

    # ---- the root helper -----------------------------------------------------------------
    def on_unmount(self) -> None:
        if self.phone.desk:
            self.phone.desk.close()
        # Closing its stdin ends the helper, and that ends read_listener. Leaving waits for that thread,
        # so doing this any later would hang on quit.
        if self.listener:
            try:
                self.listener.stdin.close()
            except (AttributeError, OSError):
                pass

    def send(self, **cmd) -> None:
        try:
            self.listener.stdin.write(json.dumps(cmd) + "\n")
            self.listener.stdin.flush()
        except (AttributeError, OSError, ValueError):
            self.finished.set()

    @work(thread=True, group="listener")
    def read_listener(self) -> None:
        for line in self.listener.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            self.call_from_thread(self.on_listener, event)
        if self.is_running:
            self.call_from_thread(self.finished.set)

    def on_listener(self, ev: dict) -> None:
        st = self.stages[3] if self.stages else Stage("")
        kind = ev.get("event")
        if kind == "air":
            pulse = self.query_one(Pulse)
            pulse.channel, pulse.traffic = ev["channel"], {c: n for c, n in ev.get("traffic", [])}
            pulse.hot = {f["channel"] for f in ev["found"] if f["level"] == CAMERA}
            self.tuned, self.traffic = ev["channel"], ev.get("traffic", [])
            if not ev["final"]:
                st.part = 1 - ev["left"] / self.seconds
                st.note = f"ch {ev['channel']:<3} {ev['aps']} networks, {ev['stations']} devices, {ev['left']:.0f}s"
            else:
                st.note = f"{ev['aps']} networks, {ev['stations']} devices"
            for f in ev["found"]:
                if f["mac"] not in self.contacts:
                    self.log_line(f"heard {SHORT[f['level']].lower()}: {f['mac']} on {f['net']}")
                    vendor = scan.vendor_for(f["mac"])
                    name = vendor if vendor and "private" not in vendor else "unnamed device"
                else:
                    name = ""
                self.put(f["mac"], f["level"], name, f["mac"], f"on {f['net']}", f["why"], f["signal"], on_air=True)
                self.contacts[f["mac"]].channel = f["channel"]
            for a in ev["networks"]:
                self.add_ap(a["mac"], a["name"], round(a["signal"] / 2 - 100), a["why"])
        elif kind == "meter" and self.meter:
            self.meter.feed(ev["channel"], ev["signal"])
        elif kind == "heard":
            if self.meter:
                self.meter.heard_at(ev["heard"])
            self.phone.tell("meter", ch=ev["channel"], r=ev["heard"])
        elif kind in ("link", "pair"):
            if ev["state"] == "off":
                self.unlinked.set()
            self.phone.on_event(ev)
        elif kind == "error":
            self.log_line(f"Listener: {ev['text']}")
            if self.meter:
                self.phone.tell("trouble", text=ev["text"])
                self.notify(ev["text"], severity="error")
            else:
                st.state, st.note = SKIP, ev["text"]
                self.warnings.append(f"Listening failed: {ev['text']}.")
        elif kind == "done":
            self.log_line("Wi-Fi handed back.")
            self.finished.set()

    # ---- keys ----------------------------------------------------------------------------
    def action_listen(self) -> None:
        if self.running:
            self.notify("Wait for the sweep to finish.")
            return
        self.running = True
        self.warnings = [w for w in self.warnings if "isten" not in w]
        self.listen_only()

    @work(group="sweep", exclusive=True)
    async def listen_only(self) -> None:
        await self.do_listen()
        self.finish()

    def action_find(self) -> None:
        c = self.selected()
        if self.running:
            self.notify("Wait for the sweep to finish.")
        elif self.no_listen or not self.listener or self.listener.poll() is not None:
            self.notify(f"Homing in needs the listener: {self.no_listen or 'it is not running'}", severity="warning")
        elif not c:
            self.notify("Pick a device with a Wi-Fi address first.")
        elif problem := self.follow(c):
            self.notify(problem)

    def follow(self, c: Contact) -> str:
        """Home in on it. Returns why not, if it can not."""
        if self.no_listen or not self.listener or self.listener.poll() is not None:
            return f"Homing in needs the listener: {self.no_listen or 'it is not running'}"
        if not c.on_air:
            return "Only Wi-Fi devices can be followed."
        if self.phone.by == "wifi" and c.channel > 14:
            return "The laptop cannot hear this camera and keep its own network up at once. The Bluetooth link can."
        if self.meter:
            self.meter.action_close()
        elif isinstance(self.screen, LinkScreen):
            self.screen.dismiss()
        meter = self.meter = Meter(c)

        def closed(_):
            if self.meter is meter:
                self.meter = None

        self.push_screen(meter, closed)
        self.send(do="find", mac=c.address, channel=c.channel)
        return ""

    def action_phone(self) -> None:
        if self.no_listen or not self.listener or self.listener.poll() is not None:
            self.notify(f"The phone link needs the root helper: {self.no_listen or 'it is not running'}", severity="warning")
        elif not isinstance(self.screen, LinkScreen):
            self.push_screen(LinkScreen(self.phone))

    def action_all(self) -> None:
        self.show_all = not self.show_all
        self.dirty = True

    def action_log(self) -> None:
        if c := self.selected():
            self.log_signal(c, "sweep", c.signal, c.heard, c.channel, None)
        else:
            self.notify("Pick a device first.")

    def log_signal(self, c: Contact, source: str, signal: int | None, heard: float, channel: int, loudest: int | None) -> None:
        """Add one line about one device to the signal log, with the time and what was known then."""
        path = self.write_log(time.time(), LEVELS[c.level], c.name, c.address, c.where, channel, signal, heard, loudest, source, "; ".join(c.why))
        if not path:
            return
        self.phone.logged(c, source, signal)
        c.logged = time.strftime("%H:%M:%S")
        self.show_detail()
        self.notify(f"{f'{signal} dBm' if signal is not None else 'No signal reading'}, saved to {path}", title="SIGNAL LOGGED")

    def write_log(self, at, verdict, name, address, where, channel, signal, heard, loudest, source, reasons) -> Path | None:
        stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(t))
        blank = lambda v: "" if v is None else v
        path = Path.home() / "cartographer-signals.csv"
        try:
            with path.open("a", newline="") as f:
                w = csv.writer(f)
                if not f.tell():
                    w.writerow(["Logged at", "Verdict", "What", "Address", "Where", "Channel", "Signal dBm",
                                "Signal heard at", "Loudest dBm", "Logged from", "Reasons"])
                w.writerow([stamp(at), verdict, clean(name), address, clean(where), channel or "", blank(signal),
                            stamp(heard) if signal is not None else "", blank(loudest), source, clean(reasons)])
        except OSError as err:
            self.notify(f"Not logged: {err}", severity="error")
            return None
        return path

    def action_export(self) -> None:
        path = Path.home() / f"cartographer-sweep-{time.strftime('%Y%m%d-%H%M%S')}.csv"
        with path.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Verdict", "What", "Address", "Where", "Signal dBm", "Reasons", *stamp.COLUMNS])
            for c in sorted(self.contacts.values(), key=lambda c: ORDER.index(c.level)):
                w.writerow([LEVELS[c.level], clean(c.name), c.address, clean(c.where), c.signal or "", clean("; ".join(c.why)), *self.stamp.row()])
        self.notify(f"Saved {path}")


def start_listener() -> tuple[subprocess.Popen | None, str]:
    """The root helper, or why there is none. Asks for the sudo password before the screen opens."""
    if MAC_OS:
        return None, "listening works on Linux only"
    if not any(sweep.is_wifi(n) for n in os.listdir("/sys/class/net")):
        return None, "no Wi-Fi card"
    if os.environ.get("SSH_CONNECTION"):
        return None, "skipped over ssh, it would cut the connection"
    if not shutil.which("iw"):
        return None, "needs the 'iw' command"
    root = str(Path(__file__).resolve().parent.parent)
    cmd = ["env", f"PYTHONPATH={root}", sys.executable, "-B", "-m", "cartographer", "--listen-worker"]
    if os.geteuid() != 0:
        print("The listening part needs sudo. Ctrl-C to sweep without it.")
        try:
            if not shutil.which("sudo") or subprocess.run(["sudo", "-v"]).returncode:
                return None, "no sudo"
        except KeyboardInterrupt:
            print()
            return None, "skipped"
        cmd = ["sudo", "-n", *cmd]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1), ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cartographer sweep", description="Full camera and sensor sweep with a live screen")
    ap.add_argument("--sweep", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("networks", nargs="*", help="CIDRs or IPs; default: the Wi-Fi network this computer is on")
    ap.add_argument("--seconds", type=int, default=90, help="how long to listen (default 90)")
    ap.add_argument("--no-listen", action="store_true", help="skip listening, so Wi-Fi stays connected and no sudo is needed")
    a = ap.parse_args(argv)
    try:
        if a.networks:
            scan.parse_networks(" ".join(a.networks))
    except ValueError as err:
        ap.error(str(err))
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        ap.error("needs a terminal. For a plain report use --camera-sweep")
    listener, why = (None, "turned off") if a.no_listen else start_listener()
    try:
        SweepApp(a.networks, max(20, a.seconds), listener, why).run()
    finally:
        if listener:
            try:
                listener.stdin.close()             # tells it to hand Wi-Fi back and leave
            except OSError:
                pass
            print("Putting Wi-Fi and Bluetooth back ...")
            try:
                listener.wait(120)
            except subprocess.TimeoutExpired:
                print("The listener did not stop. If Wi-Fi stays off: nmcli dev set <card> managed yes")
    return 0
