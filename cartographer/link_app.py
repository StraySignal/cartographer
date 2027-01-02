"""The phone link in the sweep app: the screen with the code, and what goes back and forth once a phone is there."""
from __future__ import annotations

import math
import socket
import time
import uuid
from collections import deque

from rich.text import Text
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import Static

from . import homing, phone
from .sweep import CAMERA, FINE, LEVELS, LOOK, UNKNOWN

VOLT, INK, BONE, ASH, SMOKE, AMBER, FAINT = "#c8ff00", "#0a0a0a", "#eceae0", "#7d7b74", "#1b1b1a", "#ffd21f", "#3b3b36"
BY_PHONE = "ph "                                   # contacts the phone told us about; not sent back to it
ANSWERS = {"TOO QUIET": "quiet", "NOT CLEAR": "unclear", "CAN'T TELL": "cant"}


class PhoneLink:
    """Everything here runs on the screen's own thread, except `ask` and `turned`, which only pass things on."""

    def __init__(self, app, desk=phone.Desk):
        self.app, self.make = app, desk
        self.desk: phone.Desk | None = None
        self.by, self.state, self.text, self.address = "", "off", "", ""
        self.network: dict = {}
        self.pair: dict = {}
        self.track = homing.AngleTrack()
        self.inbox: deque = deque(maxlen=4000)
        self.entries: list[dict] = []              # the shared log of this session
        self.sent = ""
        self.away = 0.0                            # clock time the hosted network should be back

    # ---- up and down ---------------------------------------------------------------------
    @property
    def linked(self) -> bool:
        return bool(self.desk and self.desk.linked)

    def start(self, by: str) -> None:
        if self.by == by and self.state != "off":
            return
        try:
            if not self.desk:
                name = socket.gethostname().split(".")[0].upper()[:16]
                self.desk = self.make(name, self.ask, self.inbox.extend, greet=self.greet)
        except (RuntimeError, OSError) as err:
            self.state, self.text = "trouble", str(err)
            return
        self.by, self.state, self.text, self.pair = by, "starting", "", {}
        self.app.send(do="link", by=by)

    def stop(self) -> None:
        if self.desk:
            self.desk.close()
        if self.state != "off" or self.pair:
            self.app.send(do="unlink")
        self.by, self.state, self.address, self.pair = "", "off", "", {}

    def on_event(self, ev: dict) -> None:
        """What the root helper says about the link."""
        if ev["event"] == "pair":
            self.pair = {} if ev["state"] == "over" and self.pair.get("state") != "trouble" else ev if ev["state"] != "over" else self.pair
            if ev["state"] == "over" and self.by == "bt":
                self.by = ""
                self.start("bt")                   # paired, so try it
            return
        if self.state == "off" or ev["state"] == "off":    # late news about a link that was already replaced
            return
        self.state, self.text = ev["state"], ev.get("text", "")
        if self.state == "up":
            self.network = ev.get("network", self.network)
            self.away = 0.0
            if ev["address"] != self.desk.address:
                try:
                    self.desk.listen(ev["address"])
                except OSError as err:
                    self.state, self.text = "trouble", f"cannot listen for the phone: {err.strerror}"
                    return
            self.address = ev["address"]
            if self.desk.left() < 60 and not self.desk.guest:
                self.desk.new_code()

    def code(self) -> str:
        host = socket.gethostname().split(".")[0]
        return self.desk.code(self.by, [self.address, f"{host}.local"])

    # ---- from the phone, on the desk's threads ---------------------------------------------
    def ask(self, order: dict) -> None:
        try:
            self.app.call_from_thread(self.order, order)
        except RuntimeError:                       # the screen is closing
            pass

    # ---- on the screen's thread --------------------------------------------------------------
    def turned(self) -> homing.AngleTrack:
        """The phone's turning so far."""
        while self.inbox:
            self.track.add(*self.inbox.popleft())
        return self.track

    def order(self, o: dict) -> None:
        app, do = self.app, o["do"]
        if do == "sweep":
            app.action_sweep()
        elif do == "stop":
            app.action_halt()
        elif do == "home":
            self.home(str(o.get("key", "")))
        elif do == "log":
            self.note(o.get("entry"))
        elif do == "finds":
            self.finds(o.get("finds"))
        elif app.meter:
            {"leave": app.meter.action_close, "turn": lambda: app.meter.action_turn(True), "endturn": app.meter.end_turn}[do]()

    def home(self, key: str) -> None:
        c = self.app.contacts.get(key)
        if self.app.running:
            self.tell("trouble", text="The sweep is still running. Wait for it, or stop it.")
        elif not c:
            self.tell("trouble", text="The laptop does not have this one any more. Sweep again.")
        elif problem := self.app.follow(c):
            self.tell("trouble", text=problem)

    def finds(self, rows) -> None:
        for r in rows[:100] if isinstance(rows, list) else []:
            if not isinstance(r, dict):
                continue
            level, why = str(r.get("level")), [str(w)[:200] for w in r.get("why", [])[:4]]
            if level == "tracker":
                level = LOOK
            if level not in LEVELS or level in (UNKNOWN, FINE) or level == CAMERA and not why:
                continue
            dbm = r.get("dbm")
            self.app.put(BY_PHONE + str(r.get("id"))[:64], level, str(r.get("name") or "no name")[:60], "", "Bluetooth, by phone",
                         why, dbm if isinstance(dbm, int) and -127 < dbm < 0 else None)

    def note(self, e) -> None:
        """An entry for the shared log, from the phone."""
        try:
            entry = {"id": str(e["id"])[:64], "at": float(e["at"]), "name": str(e["name"])[:60], "level": str(e["level"])[:10],
                     "by": str(e["by"])[:10], "how": str(e["how"])[:60], "dbm": int(e["dbm"]) if e.get("dbm") is not None else None,
                     "note": str(e["note"])[:300] if e.get("note") else None}
        except (TypeError, KeyError, ValueError):
            return
        if entry["id"] not in {x["id"] for x in self.entries}:
            self.entries.append(entry)
            self.app.write_log(entry["at"], LEVELS.get(entry["level"], entry["level"].upper()), entry["name"], "", "", 0, entry["dbm"],
                               entry["at"], None, f"phone, {entry['how'].lower()}".rstrip(", "), entry["note"] or "")

    def logged(self, c, source: str, signal: int | None) -> None:
        """The laptop logged something itself."""
        e = {"id": str(uuid.uuid4()), "at": time.time(), "name": c.name, "level": c.level, "dbm": signal, "by": "LAPTOP", "how": source.upper(), "note": None}
        self.entries.append(e)
        self.tell("log", entries=[e])

    def tell(self, kind: str, **what) -> None:
        if self.desk:
            self.desk.tell(kind, **what)

    def greet(self) -> list[dict]:
        return [{"k": "state", **self.picture()}, {"k": "log", "entries": self.entries[-200:]}]

    def picture(self) -> dict:
        app = self.app
        order = list(LEVELS)
        rows = sorted((c for c in app.contacts.values() if not c.key.startswith(BY_PHONE)),
                      key=lambda c: (order.index(c.level), -(c.signal if c.signal is not None else -999)))[:200]
        away = max(0.0, self.away - time.time())
        return {"running": app.running, "note": " ".join(app.warnings)[:300],
                "stages": [[s.state, s.part or 0] for s in app.stages], "tuned": app.tuned if app.listening else 0,
                "traffic": app.traffic if app.listening else [], **({"away": round(away)} if away else {}),
                "contacts": [{"key": c.key, "name": c.name[:60], "level": c.level, "why": [w[:200] for w in c.why[:4]], "dbm": c.signal,
                              "at": c.heard, "ch": c.channel, "address": c.address if c.on_air else "", "where": c.where[:40]} for c in rows]}

    def push(self) -> None:
        """Every half second: the new state, if it is one."""
        self.turned()
        if self.linked and (new := repr(now := self.picture())) != self.sent:
            self.sent = new
            self.tell("state", **now)

    def show_turn(self, turn: homing.Turn, answer) -> None:
        what = {"done": round(turn.done, 3), "heard": turn.placed, "around": [v and round(v, 1) for v in homing.smooth(turn.slices)]}
        if answer:
            word, angle = answer
            what |= {"answer": "direction", "deg": round(math.degrees(angle), 1)} if angle is not None else {"answer": ANSWERS[word]}
        self.tell("turn", **what)


class LinkScreen(ModalScreen):
    BINDINGS = [Binding("escape,q", "back", "Back"), Binding("b", "by('bt')", "Bluetooth"), Binding("w", "by('wifi')", "Wi-Fi"),
                Binding("a", "pair", "Add a phone"), Binding("y", "yes", "Numbers match"), Binding("n", "new", "New code"),
                Binding("1", "step(1)", "Join code"), Binding("2", "step(2)", "App code"), Binding("u", "unlink", "Unlink")]
    LEFT, CODE = 67, 53                            # columns

    def __init__(self, link: PhoneLink):
        super().__init__()
        self.link, self.step, self.drawn = link, 1, ("", None)
        self.told = ""

    def compose(self):
        yield Static(id="link")

    def on_mount(self) -> None:
        if self.link.state == "off":
            self.link.start("bt")                  # the way that keeps the Wi-Fi card free
        self.set_interval(0.15, self.draw)

    # ---- keys ----
    def action_back(self) -> None:
        self.dismiss()

    def action_by(self, by: str) -> None:
        self.step = 1
        if self.link.by != by:
            self.link.stop()
            self.link.start(by)

    def action_step(self, n: int) -> None:
        self.step = n

    def action_unlink(self) -> None:
        self.link.stop()
        self.dismiss()

    def action_pair(self) -> None:
        if self.link.by == "bt":
            self.link.pair = {"state": "starting"}
            self.link.state = "starting"
            self.app.send(do="pair")

    def action_yes(self) -> None:
        if self.link.pair.get("state") == "compare":
            self.app.send(do="pair-yes")
        elif self.link.desk and self.link.desk.waiting() and self.link.desk.allow():
            self.told = "LINKED"

    def action_new(self) -> None:
        if self.link.pair.get("state") == "compare":
            self.app.send(do="pair-no")
        elif self.link.by == "wifi" and self.step == 1:
            self.link.state = "starting"
            self.app.send(do="link", by="wifi", fresh=True)    # a new password for the network
        elif self.link.desk:
            self.link.desk.new_code()

    # ---- drawing ----
    def squares(self) -> list[str] | None:
        """The code to show now, made again only when it changes."""
        k, d = self.link, self.link.desk
        if k.state != "up" or not d:
            return []
        want = f"WIFI:T:WPA;S:{k.network['name']};P:{k.network['key']};;" if k.by == "wifi" and self.step == 1 else k.code()
        if self.drawn[0] != want:
            self.drawn = (want, phone.squares(want))
        return self.drawn[1]

    def words(self) -> tuple[str, str, str, list[str], list[str]]:
        """(state line, big words, small line, steps, notes)"""
        k, d = self.link, self.link.desk
        bt = k.by != "wifi"
        notes = (["You turn the hotspot on each time. No app can.", "Stays up in a full sweep. Works for 5 GHz cameras."] if bt else
                 ["While linked this laptop has no internet over Wi-Fi.", "A full sweep pauses the link. It comes back by itself."])
        notes.append("The code is a key. Do not photograph or share it.")
        steps = (["iPhone: Personal Hotspot on, Allow Others to Join.", "Never paired? Settings, Bluetooth there, press A here.",
                  "Scan the code. It opens the app and links.", "Same number on both? Press Y here."] if bt else
                 ["iPhone Camera on code 1, tap Join.", "Keep the network when it says no internet.",
                  "Press 2 here, scan that code too.", "Same number on both? Press Y here."])
        if k.linked:
            return "LINKED", "LINKED", "Leave this screen with ESC. The link stays.", ["Put the phone on the keyboard, screen up.", "Sweep and home in from either one."], notes[:2]
        p = k.pair.get("state")
        if p == "trouble":
            return "PAIRING FAILED", "NO LUCK", k.pair["text"], steps, notes
        if p:
            small = {"compare": "Same number on the phone? Press Y, and Pair there.", "done": "Paired."}.get(p, f"On the iPhone, tap {k.pair.get('text') or 'this laptop'}.")
            return "PAIRING OVER BLUETOOTH", "PAIR ONCE", small, ["iPhone: Settings, Bluetooth, stay on that page.", "Tap this laptop's name in the list.", "Compare the numbers, press Y here."], notes[:1]
        if k.state == "up":
            return "WAITING FOR A PHONE…", "SCAN TO LINK" if bt or self.step == 2 else "SCAN TO JOIN", "", steps, notes
        if k.state == "trouble":
            return "TRYING AGAIN…", "NOT YET", k.text[:1].upper() + k.text[1:], steps, notes
        return "STARTING…", "HANG ON", f"Calling {k.text}" if k.state == "calling" else "Looking again, the link dropped." if k.state == "down" else "", steps, notes

    def draw(self) -> None:
        from .sweep_app import CALM, LISTEN, Canvas, big, clean, title_bar
        app, k, d = self.app, self.link, self.link.desk
        W, H = app.size.width, app.size.height
        grid = [[(" ", "")] * W for _ in range(H)]

        def put(x: int, y: int, text: str, style: str = "") -> None:
            for i, ch in enumerate(text):
                if 0 <= x + i < W and 0 <= y < H:
                    grid[y][x + i] = (ch, style)

        state, word, small, steps, notes = self.words()
        code = self.squares()
        side, wide, compare = W >= self.LEFT + self.CODE + 4, min(self.LEFT, W - 4), k.pair.get("state") == "compare"
        guest = d.waiting() if d else None
        number = k.pair.get("number") if compare else guest["number"] if guest else ""
        way = "BLUETOOTH" if k.by != "wifi" else "WI-FI"
        y = 4
        put(2, y, f"> {state} ", VOLT)
        put(4 + len(state) + 1, y, "." * max(0, wide - len(state) - len(way) - 4), FAINT)
        put(2 + wide - len(way), y, way, VOLT)
        if side or not (code and not number):
            wolf = Canvas(12, 6)
            wolf.picture(CALM if k.linked else LISTEN, VOLT)
            for j, (bits, ink) in enumerate(zip(wolf.bits, wolf.ink)):
                for i, (b, st) in enumerate(zip(bits, ink)):
                    if b:
                        put(2 + i, y + 2 + j, chr(0x2800 + b), st)
            for j, row in enumerate(big(word)):
                put(16, y + 2 + j, row[:wide - 14], BONE)
            # long troubles take a second line
            text = clean(small)
            put(16, y + 6, text[:wide - 14], AMBER if k.state == "trouble" and not k.pair else BONE)
            put(16, y + 7, text[wide - 14:2 * (wide - 14)], AMBER)
            gap = 2 if H >= 34 else 1
            for i, s in enumerate(steps):
                put(2, y + 9 + i * gap, f" {i + 1} ", f"bold {INK} on {VOLT}")
                put(5, y + 9 + i * gap, f" {s}".ljust(wide - 3), f"{BONE} on {SMOKE}")
            y += 9 + 4 * gap
            if number:
                rows = big(number)
                put(2, y, " " * wide, f"on {VOLT}")
                for j in range(3):
                    put(2, y + 1 + j, " " * wide, f"on {VOLT}")
                    put(wide - len(rows[0]) - 3, y + 1 + j, f"  {rows[j]} ", f"bold {VOLT} on #26261f")
                put(2, y + 4, " " * wide, f"on {VOLT}")
                put(4, y + 1, "SAME NUMBER ON THE PHONE?", f"bold {INK} on {VOLT}")
                put(4, y + 2, "Y YES   N NO, NEW CODE", f"{INK} on {VOLT}")
                put(4, y + 3, clean(guest["name"])[:30] if guest else "", f"{INK} on {VOLT}")
            for i, s in enumerate(notes):
                put(2, y + 6 + i, "//", f"bold {AMBER}")
                put(5, y + 6 + i, s, BONE)
        x = self.LEFT + 6 if side else 2
        if code is None:
            put(x, 12, "Needs qrencode to draw the code:", AMBER)
            put(x, 13, "install the package 'qrencode', then press N", BONE)
        elif code and not k.linked and not number:
            tall, cols = len(code), len(code[0])
            top = max(5, (H - tall) // 2 - 1) if side else 6
            if top + tall > H - 2 or x + cols > W:
                put(2, H - 3, "THE CODE NEEDS A BIGGER WINDOW, OR SMALLER LETTERS", f"bold {INK} on {AMBER}")
            else:
                for j, row in enumerate(code):
                    put(x + 2, top + j, row, VOLT)
                left = d.left()
                put(x + 2, top + tall + 2, "OPENS THE APP AND LINKS." if k.by == "bt" or self.step == 2 else "JOIN ONCE. THE PASSWORD STAYS THE SAME.", f"bold {VOLT}")
                put(x + 2, top + tall + 3, "" if k.by == "wifi" and self.step == 1 else f"WORKS FOR {left // 60:02d}:{left % 60:02d}" if left else "TOO OLD. PRESS N FOR A NEW ONE", BONE if left else AMBER)
        keys = [("b", "Bluetooth", k.by == "bt"), ("w", "Wi-Fi", k.by == "wifi")]
        keys += [("1", "Join", self.step == 1), ("2", "Link", self.step == 2)] if k.by == "wifi" else [("a", "Add a phone", False)]
        keys += [("y", "Numbers match", False), ("n", "New password" if k.by == "wifi" and self.step == 1 else "New code", False), ("u", "Unlink", False), ("esc", "Back", False)]
        put(0, H - 1, " " * W, f"on {SMOKE}")
        at = 0
        for key, says, on in keys:
            put(at, H - 1, f" {key} ", f"{INK} on {BONE if on else VOLT}")
            put(at + len(key) + 2, H - 1, f" {says}  ", f"{VOLT if on else BONE} on {SMOKE}")
            at += len(key) + len(says) + 5
        out = Text(no_wrap=True)                   # not the title itself: its lime would fill the whole screen
        out.append_text(title_bar("PHONE LINK", app.stamp, time.monotonic() - app.began, W, W >= 64))
        for row in grid[3 if W >= 64 else 1:]:
            out.append("\n")
            for ch, st in row:
                out.append(ch, st)
        self.query_one("#link", Static).update(out)
