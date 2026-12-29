"""Textual UI for Cartographer: a map of every address, a radar of what answered, and the list."""
from __future__ import annotations

import csv
import ipaddress
import math
import sys
import time
import zlib
from itertools import islice
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import DataTable, Footer, Input, Static

from . import kinds, scan, stamp
from .sweep_app import ALERT, AMBER, ASH, BLUE, BONE, INK, PINK, VOLT, Canvas, Radar, big, clean, title_bar

COLUMNS = [("ip", "IP"), ("hostname", "Hostname"), ("mac", "MAC"), ("vendor", "Manufacturer"),
           ("rtt", "RTT"), ("ports", "Ports")]
# shape and colour of each kind of device, the same on the map, the radar and the list
MARK = {kinds.CAMERA: ("■", ALERT), kinds.NETWORK: ("◆", VOLT), kinds.SERVER: ("▲", BLUE), kinds.COMPUTER: ("▼", BONE),
        kinds.PHONE: ("●", AMBER), kinds.MEDIA: ("◇", PINK), kinds.SMART: ("○", "#2fd6c0"),
        kinds.PRINTER: ("□", "#b79bff"), kinds.OTHER: ("?", "#a5a298")}
IDLE, RUN, STOPPED, DONE = "idle", "run", "stopped", "done"
VERB = {IDLE: "STAND BY", RUN: "CALLING ADDRESSES", STOPPED: "STOPPED EARLY", DONE: "SCAN FINISHED"}
FAINT, WAITING, SILENT = "#3a3a34", "#93bf0a", "#55544f"
LANES = 96                                         # addresses called at the same time
ROOMY = 119                                        # columns the full panel needs
FRESH = 1.5                                        # seconds a new contact stands out


def _fmt_ports(h: scan.Host) -> str:
    return ",".join(scan.PORTS[p] for p in h.ports)


class Cell(Text):
    """Text, not str: DataTable parses str cells as markup and turns ":cd:" in a MAC into an emoji."""

    def __init__(self, text: str, style: str, order):
        super().__init__(clean(text), style, no_wrap=True, overflow="ellipsis")
        self.order = order


class Board:
    """A grid of characters to draw on."""

    def __init__(self, w: int, h: int):
        self.w, self.h = w, h
        self.grid = [[(" ", "")] * w for _ in range(h)]

    def put(self, x: int, y: int, text: str, style: str) -> None:
        for i, ch in enumerate(text):
            if 0 <= x + i < self.w and 0 <= y < self.h:
                self.grid[y][x + i] = (ch, style)

    def frame(self, plate: str, style: str) -> None:
        w, h = self.w, self.h
        for y in range(h):
            self.put(1, y, "│", BONE)
            self.put(w - 2, y, "│", BONE)
        for y in (0, h - 1):
            self.put(1, y, "─" * (w - 2), BONE)
            self.put(0, y, " ○ ", f"{INK} on {BONE}")
            self.put(w - 3, y, " ○ ", f"{INK} on {BONE}")
        self.put(w // 2 - 1, h - 1, "[+]", f"bold {BONE}")
        plate = f"  {plate}  "[:w - 8]
        self.put((w - len(plate)) // 2, 0, plate, f"bold {INK} on {style}")

    def text(self) -> Text:
        out, run, style = Text(no_wrap=True), "", ""
        for y, row in enumerate(self.grid):
            for ch, st in row:
                if st != style:
                    out.append(run, style)
                    run, style = "", st
                run += ch
            if y < self.h - 1:
                run += "\n"
        out.append(run, style)
        return out


class Chart:
    """Where each address sits on the map: two characters each while they fit, then one, then half of
    one, then a braille dot, then a dot for several."""

    def __init__(self, nets: list, cols: int, rows: int):
        self.share = 1
        # characters across for one address, addresses in a row, addresses on top of each other in a character
        for self.wide, self.per, self.stack in ((2, 32, 1), (1, 64, 1), (1, 32, 1), (1, 64, 2), (1, 32, 2)):
            if self.wide * self.per <= cols and self.fill(nets, self.per * rows * self.stack):
                return
        self.wide, self.per, self.stack = 1, cols * 2, 4
        if not self.fill(nets, self.per * rows * 4):
            self.slots = [int(ip) for n in nets for ip in n]
            self.share = math.ceil(len(self.slots) / (self.per * rows * 4))

    @property
    def dots(self) -> bool:
        return self.stack == 4

    def fill(self, nets: list, room: int) -> bool:
        """Every network starts on a new row, lined up so that a column means the same everywhere."""
        self.slots: list[int | None] = []
        if sum(n.num_addresses for n in nets) > room:
            return False
        for n in nets:
            first = int(n.network_address)
            self.slots += [None] * (-len(self.slots) % self.per + first % min(self.per, 256))
            self.slots += range(first, first + n.num_addresses)
        return len(self.slots) <= room

    def cell(self, slot: int) -> tuple[int, int]:
        """Character position of a slot."""
        slot //= self.share
        x, y = slot % self.per, slot // self.per
        return (x // 2 if self.dots else x * self.wide), y // self.stack

    def rows(self) -> list[int | None]:
        """The address each row of characters starts with."""
        step = self.per * self.share * self.stack
        return [next((a - i for i, a in enumerate(self.slots[k:k + step]) if a is not None), None)
                for k in range(0, len(self.slots), step)]


class Scope:
    """The sweep screen's radar with a shape for each kind of device. Quick answers sit near the middle,
    ones without a ping time on the rim. The direction is only for looks."""

    layout_cells = Radar.layout_cells

    def __init__(self):
        self.shape = (0, 0)

    def places(self, found: dict[int, scan.Host], w: int, h: int) -> dict[int, int]:
        """Cell -> address. Contacts that land on the same cell move round the ring."""
        taken: dict[int, int] = {}
        for ip, host in found.items():
            an = zlib.crc32(host.ip.encode()) % 3600 / 3600 * math.tau
            far = 0.93 if host.rtt is None else min(0.88, 0.18 + math.log1p(max(0, host.rtt)) / 5.6)
            for k in range(24):
                a = an + k * 0.27
                at = round(self.cy + math.sin(a) * far * self.ry) * w + round(self.cx + math.cos(a) * far * self.ry * 2)
                if at not in taken:
                    break
            taken[at] = ip
        return taken

    def draw(self, b: Board, x0: int, y0: int, w: int, h: int, app: Cartographer, picked: int | None, now: float) -> None:
        if self.shape != (w, h):
            self.layout_cells(w, h)
        spin, beam = app.state == RUN, now * 1.8 % math.tau
        blips = self.places(app.found, w, h)
        for i, (angle, ch, inside) in enumerate(self.cells):
            st = ASH if inside or ch == "+" else ""
            behind = (beam - angle) % math.tau if inside and spin else 9
            if behind < 0.55:                      # flat wedge, then it breaks up into dither
                ch, st = "█", VOLT
            elif behind < 1.5:
                ch, st = ("▓" if behind < 0.8 else "▒" if behind < 1.1 else "░"), "#7f9f10" if behind < 1.1 else "#4c5c14"
            if i in blips:
                ch, color = MARK[app.kind[blips[i]][0]]
                st = f"bold {INK} on {VOLT}" if behind < 0.55 else \
                    f"bold {INK} on {BONE}" if blips[i] == picked else f"bold {color}"
            b.put(x0 + i % w, y0 + i // w, ch, st)


class Map(Static):
    """The bolted panel on top: the address map, the count, and the radar."""

    LEFT = 10                                      # where the map starts, after the row labels

    def __init__(self, **kw):
        super().__init__(**kw)
        self.scope = Scope()
        self.chart: Chart | None = None
        self.made_for: object = None

    def render(self) -> Text:
        w, h = self.size.width, self.size.height
        if w < 40 or h < 9:
            return Text("")
        app, now = self.app, time.monotonic()
        full = w >= ROOMY - 2 and h >= 16
        ink = VOLT if app.state == RUN else ASH
        b = Board(w, h)
        n = len(app.nets)
        b.frame(f"{app.nets[0] if n == 1 else f'{n} NETWORKS'}  /  {len(app.targets)} ADDRESSES" if n else "NO SCAN YET", ink)
        picked = app.selected()
        spot = int(ipaddress.ip_address(picked.ip)) if picked else None
        cols, rows = min(64, w - self.LEFT - 4), 8 if full else 4
        if app.nets:
            if self.made_for != (app.nets, cols, rows):
                self.chart, self.made_for = Chart(app.nets, cols, rows), (list(app.nets), cols, rows)
            self.draw_map(b, self.chart, spot, now)
        y = 2 + rows
        if picked:
            tag = f" {picked.ip} "
            b.put(3, y, tag, f"bold {INK} on {BONE}")
            kind, why = app.kind[spot]
            line = [picked.hostname, f"likely {kind.lower()} ({why})" if why else "kind unknown", picked.vendor]
            b.put(4 + len(tag), y, " / ".join(clean(s) for s in line if s)[:self.LEFT + cols - 4 - len(tag)], BONE)
        tally = {k: 0 for k in kinds.KINDS}
        for k, _ in app.kind.values():
            tally[k] += 1
        if full:
            self.draw_count(b, y + 1, ink)
            for i, (k, c) in enumerate((k, c) for k, c in tally.items() if c):
                b.put(76, 2 + i, f"{MARK[k][0]} {k:<8}{c:>2}", f"bold {INK} on {MARK[k][1]}")
            if app.found:
                b.put(76, h - 4, "MIDDLE =", ASH)
                b.put(76, h - 3, "FAST REPLY", ASH)
            self.scope.draw(b, w - 29, 1, 27, 14, app, spot, now)
        else:
            tag = f" {len(app.found):03d} ANSWERED "
            b.put(3, y + 1, tag, f"bold {INK} on {ink}")
            x = 4 + len(tag)
            for k, c in tally.items():
                if c and x + 4 < w - 3:
                    b.put(x, y + 1, f"{MARK[k][0]} {c}", f"bold {MARK[k][1]}")
                    x += len(str(c)) + 4
            if w >= 94:
                self.scope.draw(b, w - 18, 1, 15, 7, app, spot, now)
        return b.text()

    def draw_map(self, b: Board, chart: Chart, spot: int | None, now: float) -> None:
        app, x0, y0 = self.app, self.LEFT, 2
        waiting = app.waiting()
        short = len(app.nets) == 1 and app.nets[0].num_addresses <= 256
        front = min(waiting, default=None)
        starts = chart.rows()
        for r, first in enumerate(starts):
            if first is None:
                continue
            o = (first & 255, first >> 8 & 255)
            label = f".{o[0]:03d}" if short else f"{o[1]}.{o[0]}"
            after = starts[r + 1] if r + 1 < len(starts) else None
            lit = front is not None and first <= front and (after is None or front < after or after < first)
            b.put(x0 - 1 - len(label), y0 + r, label, f"bold {VOLT}" if lit else ASH)
        if chart.dots:
            self.draw_dots(b, chart, waiting)
        elif chart.stack == 2:
            self.draw_halves(b, chart, waiting, now)
        for slot, a in enumerate(chart.slots):
            if a is None or chart.stack > 1 and a != spot:
                continue
            x, y = chart.cell(slot)
            if a == spot:                          # marks on the edges point at the picked device
                b.put(x0 + x, y0 - 1, "▼", BONE)
                b.put(x0 + chart.per * chart.wide // (2 if chart.dots else 1), y0 + y, "◀", BONE)
                if chart.stack > 1:
                    break
            if a in app.found:
                new = now - app.found_at.get(a, -9) < FRESH
                ch, st = ("██" if new else "█▌"), BONE if new else MARK[app.kind[a][0]][1]
            elif a in waiting:
                ch, st = "░░", WAITING
            elif a in app.finished:
                ch, st = "▪", SILENT
            elif a in app.wanted:
                ch, st = "·", FAINT
            else:
                ch, st = "×", FAINT                # the network's own address and its broadcast
            b.put(x0 + x, y0 + y, ch[:chart.wide], st)

    def draw_halves(self, b: Board, chart: Chart, waiting: set[int], now: float) -> None:
        """Two addresses to a character, one above the other."""
        app = self.app

        def color(slot: int) -> str:
            a = chart.slots[slot] if slot < len(chart.slots) else None
            if a in app.found:
                return BONE if now - app.found_at.get(a, -9) < FRESH else MARK[app.kind[a][0]][1]
            return INK if a not in app.wanted else "#566f0c" if a in waiting else "#33332f" if a in app.finished else "#1b1b1a"

        for y in range(math.ceil(len(chart.slots) / chart.per / 2)):
            for x in range(chart.per):
                top = 2 * y * chart.per + x
                b.put(self.LEFT + x, 2 + y, "▀", f"{color(top)} on {color(top + chart.per)}")

    def draw_dots(self, b: Board, chart: Chart, waiting: set[int]) -> None:
        """One dot per address. Those that stayed silent go out, so contacts are what is left."""
        app = self.app
        layers: list[list[tuple[int, str]]] = [[], [], []]
        for slot, a in enumerate(chart.slots):
            if a is None or a not in app.wanted:
                continue
            if a in app.found:
                layers[2].append((slot, MARK[app.kind[a][0]][1]))
            elif a in waiting:
                layers[1].append((slot, WAITING))
            elif a not in app.finished:
                layers[0].append((slot, FAINT))
        c = Canvas(chart.per // 2, 8 if b.h >= 16 else 4)
        for layer in layers:                       # a character has one colour: contacts win
            for slot, st in layer:
                slot //= chart.share
                c.dot(slot % chart.per, slot // chart.per, st)
        for y, (bits, ink) in enumerate(zip(c.bits, c.ink)):
            for x, (bit, st) in enumerate(zip(bits, ink)):
                if bit:
                    b.put(self.LEFT + x, 2 + y, chr(0x2800 + bit), st)

    def draw_count(self, b: Board, y: int, ink: str) -> None:
        app = self.app
        for i, row in enumerate(big(f"{len(app.found):03d}")):
            b.put(3, y + i, f"  {row}".ljust(20), f"{INK} on {ink}")
        b.put(13, y + 3, " ANSWERED ", f"bold {INK} on {ink}")
        x, right = 25, self.LEFT + 64
        done, total = len(app.finished), len(app.targets)
        note = f" {done:03d}/{total:03d}"
        head = f"> {VERB[app.state]}" + ("…" if app.state == RUN else "_")
        b.put(x, y, head.ljust(right - x - len(note), "."), "#3b3b36")
        b.put(x, y, head, ink)
        b.put(right - len(note), y, note, ink)
        n, part = 7, done / total if total else 0
        at, size = min(n, int(part * n)), 6
        for i in range(n):
            look = "▓" * size if i < at else "█" * size if i == at and app.state == RUN else "⣏" + "⣉" * (size - 2) + "⣹"
            b.put(x + i * (size + 1), y + 1, look, (VOLT if i == at else "#a4d010" if i < at else "#5f7412") if app.state == RUN else ASH)
        waiting = len(app.waiting())
        words = (("░░", WAITING, waiting, "WAITING"), ("▪", "#8a887f", done - len(app.found), "NO REPLY"),
                 ("·", ASH, total - done - waiting, "NOT TRIED"))
        for i, (ch, st, count, word) in enumerate(words):
            b.put(x + i * 16, y + 2, ch, st)
            b.put(x + i * 16 + 3, y + 2, f"{count:03d} {word}", BONE)
        b.put(x, y + 3, "╱" * (right - x), FAINT)


class Cartographer(App):
    TITLE = "CARTOGRAPHER"
    CSS = """
    Screen { background: #0a0a0a; color: #eceae0; }
    #title { height: 3; background: #c8ff00; color: #0a0a0a; }
    #map { height: 16; margin: 1 1 0 1; }
    #bar { height: 1; margin: 1 1 0 1; }
    .tag { width: auto; padding: 0 1; background: #eceae0; color: #0a0a0a; text-style: bold; }
    Input, Input:focus { border: none; height: 1; padding: 0 1; background: #1b1b1a; color: #eceae0; }
    Input:focus { background: #35351f; }
    #net { width: 32; margin: 0 2 0 0; }
    #filter { width: 1fr; }
    DataTable { height: 1fr; min-height: 4; margin: 1 1 0 1; background: #0a0a0a; scrollbar-color: #7d7b74; scrollbar-background: #1b1b1a; scrollbar-color-hover: #c8ff00; scrollbar-color-active: #c8ff00; scrollbar-size: 0 1; }
    DataTable > .datatable--header { background: #0a0a0a; color: #7d7b74; text-style: none; }
    DataTable > .datatable--odd-row { background: #0a0a0a; }
    DataTable > .datatable--even-row { background: #131312; }
    DataTable > .datatable--cursor { background: #35351f; }
    #status { height: 1; margin: 0 1; color: #7d7b74; }
    Footer { background: #1b1b1a; }
    FooterKey .footer-key--key { background: #c8ff00; color: #0a0a0a; }
    .low #title { height: 1; }
    .small #map { height: 9; margin: 0 1; }
    .small #bar, .small DataTable { margin: 0 1; }
    .small #net { width: 24; }
    .tiny #map, .list #map { display: none; }
    """
    BINDINGS = [
        Binding("s", "scan", "Scan"),
        Binding("x", "stop", "Stop"),
        Binding("e", "export", "Export CSV"),
        Binding("p", "toggle_ports", "Ports on/off"),
        Binding("slash", "focus_filter", "Filter"),
        Binding("a", "list_only", "List only"),    # one key, the footer shows whichever applies
        Binding("a", "show_map", "Show map"),
        Binding("escape", "focus_table", "Table", show=False),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, cidr: str | None = None, ports: bool = True, autoscan: bool = True):
        super().__init__()
        self.cidr = cidr  # comma/space separated networks; "auto" = every connected network
        self.ports = ports
        self.autoscan = autoscan
        self.hosts: dict[str, scan.Host] = {}
        self.sort_col = "ip"
        self.sort_rev = False
        self.state = IDLE
        self.began = self.ended = time.monotonic()
        self.stamp: stamp.Stamp | None = None
        self.ports_tried = ports                   # as it was when this scan started
        self.reset([])

    def reset(self, cidrs: list[str]) -> None:
        """An empty map of these networks. Addresses are plain numbers here."""
        self.nets = [ipaddress.ip_network(c) for c in cidrs]
        self.targets = [int(ipaddress.ip_address(ip)) for ip in dict.fromkeys(ip for c in cidrs for ip in scan.hosts_in(c))]
        self.wanted = set(self.targets)
        self.finished: set[int] = set()
        self.found: dict[int, scan.Host] = {}
        self.found_at: dict[int, float] = {}
        self.kind: dict[int, tuple[str, str]] = {}
        self.hosts.clear()

    def waiting(self) -> set[int]:
        """The addresses being called now: the scan takes them in order, LANES at a time."""
        if self.state != RUN:
            return set()
        return set(islice((a for a in self.targets if a not in self.finished), LANES))

    # ---- layout --------------------------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Static(id="title")
        yield Map(id="map")
        with Horizontal(id="bar"):
            yield Static("NET", classes="tag")
            yield Input(self.cidr or "", placeholder="auto, 10.0.0.0/24 ...", id="net")
            yield Static("FILTER", classes="tag")
            yield Input(placeholder="IP, name, MAC, maker", id="filter")
        yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
        yield Static("> press s to scan", id="status")
        yield Footer(show_command_palette=False)

    def on_resize(self, event) -> None:
        w, h = event.size
        self.screen.set_class(h < 34 or w < ROOMY, "small")
        self.screen.set_class(h < 28 or w < 64, "low")
        self.screen.set_class(h < 20 or w < 50, "tiny")
        self._rebuild(w)

    def on_mount(self) -> None:
        if not self.cidr:
            self.cidr = "auto"
        self.query_one("#net", Input).value = self.cidr
        self.query_one(DataTable).focus()
        self.set_interval(1 / 10, self.animate_all)
        if self.autoscan and self.cidr:
            self.action_scan()

    def status(self, msg: str) -> None:
        self.query_one("#status", Static).update(Text(f"> {msg}", no_wrap=True, overflow="ellipsis"))

    def animate_all(self) -> None:
        if not self.query("#status"):
            return                                 # starting up or closing down
        now = time.monotonic()
        took = 0 if self.state == IDLE else (now if self.state == RUN else self.ended) - self.began
        self.query_one("#title", Static).update(title_bar(
            "SCAN", self.stamp, took, self.size.width, not self.screen.has_class("low")))
        old = [a for a, at in self.found_at.items() if now - at >= FRESH]
        if self.state == RUN or old:
            self.query_one(Map).refresh()
        t = self.query_one(DataTable)
        for a in old:
            del self.found_at[a]
            h = self.found[a]
            if h.ip in t.rows:
                t.update_cell(h.ip, "ip", self._cells(h)[0])

    # ---- actions -------------------------------------------------------------------------
    def action_scan(self) -> None:
        try:
            cidrs = scan.parse_networks(self.query_one("#net", Input).value)
        except ValueError as e:
            self.status(f"bad network: {e}")
            return
        if not cidrs:
            self.status("no networks: none connected, enter one like 10.0.0.0/24")
            return
        self.cidr = ", ".join(cidrs)
        self.workers.cancel_group(self, "scan")
        self.reset(cidrs)
        self.stamp = stamp.take(cidrs)
        self._rebuild(self.size.width)
        self.state, self.began, self.ports_tried = RUN, time.monotonic(), self.ports
        self.run_scan(cidrs)

    def action_stop(self) -> None:
        self.workers.cancel_group(self, "scan")
        if self.state == RUN:
            self.state, self.ended = STOPPED, time.monotonic()
            left = len(self.targets) - len(self.finished)
            self.status(f"stopped: {len(self.found)} contacts, {left} of {len(self.targets)} addresses not checked")
            self.query_one(Map).refresh()
        else:
            self.status("no scan running")

    def action_toggle_ports(self) -> None:
        self.ports = not self.ports
        self.status(f"port probe {'on' if self.ports else 'off'} (applies to next scan)")

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in ("list_only", "show_map"):
            return self.screen.has_class("list") == (action == "show_map")
        return True

    def action_list_only(self) -> None:
        self.screen.add_class("list")
        self.refresh_bindings()

    def action_show_map(self) -> None:
        self.screen.remove_class("list")
        self.refresh_bindings()
        if self.screen.has_class("tiny"):
            self.status("this window is too small for the map")

    def action_focus_filter(self) -> None:
        self.query_one("#filter", Input).focus()

    def action_focus_table(self) -> None:
        self.query_one(DataTable).focus()

    def action_export(self) -> None:
        path = Path.home() / f"cartographer-{time.strftime('%Y%m%d-%H%M%S')}.csv"
        with path.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow([label for _, label in COLUMNS] + stamp.COLUMNS)
            for h in sorted(self.hosts.values(), key=lambda h: ipaddress.ip_address(h.ip)):
                w.writerow([*self._row(h), *(self.stamp.row() if self.stamp else [])])
        self.status(f"exported {len(self.hosts)} hosts to {path}")

    # ---- scan worker ---------------------------------------------------------------------
    @work(group="scan", exclusive=True)
    async def run_scan(self, cidrs: list[str]) -> None:
        off = "" if self.ports_tried else ", ports not checked"
        async for host, done, total in scan.sweep(cidrs, ports=self.ports_tried, concurrency=LANES):
            a = int(ipaddress.ip_address(host.ip))
            self.finished.add(a)
            if host.alive:
                self.found[a], self.found_at[a], self.kind[a] = host, time.monotonic(), kinds.guess(host)
                self.hosts[host.ip] = host
                self._upsert(host)
            self.status(f"sweeping {self.cidr}  {done}/{total}  contacts: {len(self.found)}{off}")
        self.state, self.ended = DONE, time.monotonic()
        self.status(f"done: {len(self.found)} contacts in {self.ended - self.began:.1f}s{off}. {self.caveat()}")
        self.query_one(Map).refresh()

    def caveat(self) -> str:
        if all(h.rtt is None for h in self.found.values()):
            return "Nothing answered ping, so devices are likely missing"
        return "No reply does not mean unused"

    # ---- the list ------------------------------------------------------------------------
    def _row(self, h: scan.Host) -> list[str]:
        return [h.ip, h.hostname, h.mac, h.vendor, f"{h.rtt:.1f} ms" if h.rtt is not None else "-",
                _fmt_ports(h)]

    def _cells(self, h: scan.Host) -> list[Cell]:
        a = int(ipaddress.ip_address(h.ip))
        icon, color = MARK[self.kind[a][0]]
        ip = Cell(f"{icon} {h.ip}", f"bold {BONE}", a)
        if a in self.found_at:
            ip.stylize(f"bold {INK} on {VOLT}")
        else:
            ip.stylize(f"bold {color}", 0, 1)
        ports = _fmt_ports(h).replace(",", " ") if self.ports_tried else "not checked"
        return [ip, Cell(h.hostname or "-", BONE if h.hostname else ASH, h.hostname.lower()), Cell(h.mac or "-", ASH, h.mac),
                Cell(h.vendor or "-", BONE if h.vendor and h.vendor[0] != "(" else ASH, h.vendor.lower()),
                Cell(f"{h.rtt:.1f} ms" if h.rtt is not None else "no ping", VOLT if h.rtt is not None else ASH,
                     h.rtt if h.rtt is not None else math.inf),
                Cell(ports or "-", VOLT if h.ports and self.ports_tried else ASH, ports)]

    def _matches(self, h: scan.Host) -> bool:
        q = self.query_one("#filter", Input).value.strip().lower()
        return not q or any(q in c.lower() for c in (*self._row(h), _fmt_ports(h).replace(",", " ")))

    def selected(self) -> scan.Host | None:
        t = self.query_one(DataTable)
        if not t.is_valid_row_index(t.cursor_row):
            return None
        return self.hosts.get(t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value)

    def _upsert(self, h: scan.Host) -> None:
        if self._matches(h):
            t = self.query_one(DataTable)
            keep = self.selected() if t.cursor_row > 0 else None
            t.add_row(*self._cells(h), key=h.ip)
            self._resort(keep)

    def _resort(self, keep: scan.Host | None = None) -> None:
        """Sort, and leave the cursor on the device it was on."""
        t = self.query_one(DataTable)
        t.sort(self.sort_col, key=lambda c: c.order, reverse=self.sort_rev)
        if keep and keep.ip in t.rows:
            t.move_cursor(row=t.get_row_index(keep.ip), animate=False)

    def _rebuild(self, width: int = 0) -> None:
        t = self.query_one(DataTable)
        keep = self.selected() if t.cursor_row > 0 else None
        if width:                                  # ports gets the rest, and scrolls sideways if it needs more
            ip = 2 + max((len(str(n.broadcast_address)) for n in self.nets), default=15)
            sizes = (17, 24, 17, 26, 9) if width >= 118 else (ip, 18, 17, 17, 8) if width >= 98 else (ip, 12, 17, 8, 7)
            t.clear(columns=True)
            for (key, label), size in zip(COLUMNS, (*sizes, None)):
                t.add_column(label if size or width >= 118 else f"{label} ▸", key=key, width=size)
        else:
            t.clear()
        for h in self.hosts.values():
            if self._matches(h):
                t.add_row(*self._cells(h), key=h.ip)
        self._resort(keep)
        self.query_one(Map).refresh()

    # ---- events --------------------------------------------------------------------------
    def on_data_table_row_highlighted(self, _) -> None:
        if self.query("#map"):
            self.query_one(Map).refresh()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter" and self.query_one(DataTable).columns:
            self._rebuild()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "net":
            self.action_scan()
        else:
            self.action_focus_table()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        key = event.column_key.value
        self.sort_rev = not self.sort_rev if key == self.sort_col else False
        self.sort_col = key
        self._resort()


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(prog="cartographer", description="TUI network scanner (Advanced IP Scanner for the terminal)",
                                 epilog="Also: 'cartographer sweep' for the camera and sensor sweep, 'cartographer update' to get the newest version.")
    ap.add_argument("networks", nargs="*", help="networks to sweep (CIDR or IP); default: every connected network")
    ap.add_argument("--auto", action="store_true", help="also sweep connected networks when networks are given")
    ap.add_argument("--no-ports", action="store_true", help="skip the port probe")
    ap.add_argument("--no-autoscan", action="store_true", help="wait for 's' before scanning")
    ap.add_argument("--sweep", action="store_true", help="same as 'cartographer sweep'")
    ap.add_argument("--camera-sweep", "--security-sweep", action="store_true",
                    help="no TUI: look for cameras and sound sensors, print a report (see README)")
    a = ap.parse_args()
    nets = " ".join(a.networks)
    if a.auto and nets:
        nets = "auto " + nets
    Cartographer(nets or None, ports=not a.no_ports, autoscan=not a.no_autoscan).run()
    sys.exit(0)


if __name__ == "__main__":
    main()
