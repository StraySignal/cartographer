"""Passive Wi-Fi listener (Linux, root, a card with monitor mode).

Hears which devices are talking on every Wi-Fi network in range, joined or not. It only reads
the unencrypted frame headers: who is sending, to which access point, how loud and how much.
Contents are cut off before they reach this program, nothing is transmitted, nothing is saved.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field

from . import scan
from .sweep import AP, CAMERA_VENDORS, LEVELS, CAMERA, LOOK, MIXED_VENDORS, _out, is_wifi, judge_ap, ap_vendor, say

MON = "cartomon0"
SNAP = 512                    # enough for the headers and a beacon's network name
STREAM_KBPS, STREAM_VISITS = 150, 3


@dataclass
class Frame:
    kind: str                 # beacon, data or control
    station: str = ""
    bssid: str = ""
    signal: int | None = None  # of whoever transmitted
    uplink: bool = False       # the station transmitted
    ssid: str | None = None


@dataclass
class Station:
    mac: str
    bssid: str = ""
    channel: int = 0
    best: int = -200                                        # loudest signal, dBm
    frames: int = 0
    up: Counter = field(default_factory=Counter)            # visit number -> bytes sent
    down: int = 0


def _mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def _radiotap(buf: bytes) -> tuple[int, int | None, bool]:
    """(header length, signal in dBm, damaged frame)."""
    length, present = struct.unpack_from("<HI", buf, 2)
    o, word = 8, present
    while word & 1 << 31:
        word, = struct.unpack_from("<I", buf, o)
        o += 4
    sig, bad = None, False
    for bit, align, size in ((0, 8, 8), (1, 1, 1), (2, 1, 1), (3, 2, 4), (4, 1, 2), (5, 1, 1)):
        if present & 1 << bit:
            o = (o + align - 1) // align * align
            if bit == 1:
                bad = bool(buf[o] & 0x40)
            elif bit == 5:
                sig = struct.unpack_from("b", buf, o)[0]
            o += size
    return length, sig, bad


def parse_frame(buf: bytes) -> Frame | None:
    try:
        off, sig, bad = _radiotap(buf)
        f = buf[off:]
        if bad or len(f) < 16:
            return None
        ftype, sub, to_ds, from_ds = f[0] >> 2 & 3, f[0] >> 4, f[1] & 1, f[1] >> 1 & 1
        a1, a2 = f[4:10], f[10:16]
        if ftype == 0 and sub in (5, 8):  # probe response, beacon
            ssid, p = None, 36
            while p + 2 <= len(f):
                if f[p] == 0:
                    raw = f[p + 2:p + 2 + f[p + 1]]
                    ssid = raw.decode("utf-8", "replace") if raw.strip(b"\0") else ""
                    break
                p += 2 + f[p + 1]
            return Frame("beacon", "", _mac(f[16:22]), sig, ssid=ssid)
        if ftype == 2 and to_ds != from_ds:
            sta, ap = (a2, a1) if to_ds else (a1, a2)
            return None if sta[0] & 1 else Frame("data", _mac(sta), _mac(ap), sig, bool(to_ds))
        if ftype == 1 and sub in (8, 9, 10, 11) and not (a1[0] | a2[0]) & 1:  # block ack, PS-poll, RTS
            return Frame("control", _mac(a2), _mac(a1), sig, True)
    except (struct.error, IndexError):
        pass
    return None


class Log:
    def __init__(self, own: set[str] = frozenset()):
        self.aps: dict[str, AP] = {}
        self.stations: dict[str, Station] = {}
        self.airtime: Counter = Counter()   # channel -> seconds listened
        self.heard: Counter = Counter()     # channel -> frames heard
        self.dwell = 0.5
        self.own = own

    def add(self, fr: Frame, size: int, channel: int, visit: int) -> None:
        if fr.kind == "beacon":
            ap = self.aps.setdefault(fr.bssid, AP("", fr.bssid, 0, str(channel)))
            ap.ssid = fr.ssid or ap.ssid
            if fr.signal is not None:
                ap.signal = max(ap.signal, max(0, min(100, 2 * (fr.signal + 100))))
            return
        sta, ap, up = fr.station, fr.bssid, fr.uplink
        if fr.kind == "control" and sta in self.aps:   # sent by the access point
            sta, ap, up = ap, sta, False
        if sta in self.own or sta in self.aps:
            return
        if fr.kind == "control" and ap not in self.aps:
            return                                     # cannot tell which end is which
        s = self.stations.setdefault(sta, Station(sta))
        s.bssid, s.channel, s.frames = ap, channel, s.frames + 1
        if up:
            if fr.signal is not None:
                s.best = max(s.best, fr.signal)
            if fr.kind == "data":
                s.up[visit] += size
        elif fr.kind == "data":
            s.down += size

    def streaming(self, s: Station) -> int:
        """Steady upload in kbit/s, or 0. A live camera sends far more than it receives, every time
        we look. Only what this card can decode is counted, so the real rate is higher."""
        busy = [b for b in s.up.values() if b * 8 / self.dwell / 1000 >= STREAM_KBPS]
        if len(busy) < STREAM_VISITS or sum(s.up.values()) < 3 * s.down:
            return 0
        return round(sum(busy) * 8 / (len(busy) * self.dwell) / 1000)


def judge_station(s: Station, kbps: int) -> tuple[str, list[str]] | None:
    found = []
    vendor = scan.vendor_for(s.mac)
    if CAMERA_VENDORS.match(vendor):
        found.append((CAMERA, f"made by {vendor}, a camera brand"))
    for pat, why in MIXED_VENDORS:
        if re.match(pat, vendor, re.I):
            found.append((LOOK, why))
            break
    if kbps:
        found.append((LOOK, f"sends a steady stream (about {kbps} kbit/s heard), like a live camera. A video call or upload looks the same"))
    if not found:
        return None
    return min((f[0] for f in found), key=list(LEVELS).index), [f[1] for f in found]


# ---- radio -----------------------------------------------------------------------------------
def parse_channels(text: str) -> dict[int, int]:
    """channel -> MHz from `iw phy`, leaving out disabled ones."""
    return {int(m[2]): int(m[1]) for m in re.finditer(r"\* (\d+)(?:\.\d+)? MHz \[(\d+)\](?!.*disabled)", text)}


def _interrupt(*_):
    raise KeyboardInterrupt


class Monitor:
    """Turns the Wi-Fi card into a listener, and always puts it back."""

    def __init__(self):
        self.wifi = next((n for n in sorted(os.listdir("/sys/class/net")) if is_wifi(n) and n != MON), "")
        if not self.wifi:
            raise RuntimeError("no Wi-Fi card found")
        for tool in ("iw", "ip"):
            if not shutil.which(tool):
                raise RuntimeError(f"needs the '{tool}' command")
        self.phy = open(f"/sys/class/net/{self.wifi}/phy80211/name").read().strip()
        info = _out("iw", "phy", self.phy, "info")
        if not re.search(r"^\s*\* monitor$", info, re.M):
            raise RuntimeError("this Wi-Fi card has no monitor mode")
        self.channels = parse_channels(info)
        self.mac = open(f"/sys/class/net/{self.wifi}/address").read().strip()
        self.was_up = int(open(f"/sys/class/net/{self.wifi}/flags").read(), 16) & 1
        self.nm = bool(shutil.which("nmcli")) and not re.search(
            r"unmanaged", _out("nmcli", "-g", "GENERAL.STATE", "dev", "show", self.wifi))
        self.sock = None
        self.buf = bytearray(SNAP)

    def _run(self, *cmd: str) -> None:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if r.returncode:
            raise RuntimeError(f"{' '.join(cmd)}: {(r.stderr or r.stdout).strip()}")

    def __enter__(self):
        self.before = {sig: signal.signal(sig, _interrupt) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            _out("iw", "dev", MON, "del")  # left over from a crash
            if self.nm:
                self._run("nmcli", "dev", "set", self.wifi, "managed", "no")
            self._run("ip", "link", "set", self.wifi, "down")
            self._run("iw", "phy", self.phy, "interface", "add", MON, "type", "monitor")
            if self.nm:
                _out("nmcli", "dev", "set", MON, "managed", "no")
            self._run("ip", "link", "set", MON, "up")
            self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
            self.sock.bind((MON, 0))
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)   # nothing may interrupt putting the card back
        if self.sock:
            self.sock.close()
        _out("ip", "link", "set", MON, "down")
        _out("iw", "dev", MON, "del")
        if self.was_up:
            _out("ip", "link", "set", self.wifi, "up")
        if self.nm:
            _out("nmcli", "dev", "set", self.wifi, "managed", "yes")
            _out("nmcli", "dev", "set", self.wifi, "autoconnect", "yes")
        for sig, handler in self.before.items():
            signal.signal(sig, handler)

    def tune(self, ch: int) -> bool:
        ok = subprocess.run(["iw", "dev", MON, "set", "freq", str(self.channels[ch])], capture_output=True).returncode == 0
        self.sock.setblocking(False)
        try:                                     # drop what was queued on the last channel
            while True:
                self.sock.recv(1)
        except OSError:
            pass
        return ok

    def frames(self, seconds: float):
        """(frame, its full size on air) for a while. Only the first SNAP bytes are ever read."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            self.sock.settimeout(left)
            try:
                size = self.sock.recv_into(self.buf, SNAP, socket.MSG_TRUNC)
            except (TimeoutError, socket.timeout, BlockingIOError):
                return
            if fr := parse_frame(bytes(self.buf[:min(size, SNAP)])):
                yield fr, size


def survey(mon: Monitor, seconds: int, tell=None) -> Log:
    """Visit every channel once, then keep returning to the ones in use."""
    log = Log({mon.mac})
    visit, end = 0, time.monotonic() + seconds

    def listen(ch, dwell):
        nonlocal visit
        visit += 1
        if mon.tune(ch):
            for fr, size in mon.frames(dwell):
                log.add(fr, size, ch, visit)
                log.heard[ch] += 1
            log.airtime[ch] += dwell
        if tell:
            tell(log, ch, max(0, end - time.monotonic()))

    say(f"  trying {len(mon.channels)} channels ...")
    for ch in mon.channels:
        listen(ch, 0.25)
    for s in log.stations.values():   # short first visits do not count towards a stream
        s.up.clear()
        s.down = 0
    shown = 0.0
    while time.monotonic() < end:
        busy = sorted({int(a.channel) for a in log.aps.values()} | {s.channel for s in log.stations.values()})
        for ch in busy or list(mon.channels):
            if time.monotonic() >= end:
                break
            listen(ch, log.dwell)
            if time.monotonic() - shown > 10:
                shown = time.monotonic()
                say(f"  {max(0, end - shown):.0f}s left: {len(log.aps)} access points, {len(log.stations)} devices")
    return log


def find(mon: Monitor, mac: str, tell=None, each=None) -> None:
    """Live signal meter for one device, to walk around with. `each` gets every reading with its moment, right away."""
    say(f"Looking for {mac} ...")
    step = 0.5 if tell else 1                          # seconds per reading
    while True:
        spot = next((ch for ch in mon.channels if mon.tune(ch)
                     and any(mac in (f.station, f.bssid) for f, _ in mon.frames(0.6))), None)
        if spot is None:
            if tell:
                tell(0, None)
            say("  not heard, trying again (it may be quiet)")
            continue
        say(f"  on channel {spot}. Louder means closer. Ctrl-C stops.")
        mon.tune(spot)
        quiet = 0
        while quiet * step < 15:
            seen, fresh, sent = [], [], time.monotonic()
            for f, _ in mon.frames(step):
                if f.signal is not None and (f.station == mac and f.uplink or f.kind == "beacon" and f.bssid == mac):
                    seen.append(f.signal)
                    fresh.append((round(time.time(), 3), f.signal))
                if each and fresh and time.monotonic() - sent > 0.08:
                    each(spot, fresh[-20:])
                    fresh, sent = [], time.monotonic()
            if each and fresh:
                each(spot, fresh[-20:])
            quiet = 0 if seen else quiet + 1
            if tell:
                tell(spot, max(seen) if seen else None)
                continue
            print(f"{max(seen):4d} dBm  " + "#" * max(0, (max(seen) + 95) // 2) if seen else "  ... quiet", flush=True)


def as_root(argv: list[str]) -> None:
    """Start again through sudo if needed."""
    if os.geteuid() != 0:
        if not shutil.which("sudo"):
            raise RuntimeError("needs root")
        say("Listening needs sudo.")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sys.stdout.flush()
        os.execvp("sudo", ["sudo", "env", f"PYTHONPATH={root}", sys.executable, "-B", "-m", "cartographer", "--camera-sweep", *argv])


def findings(log: Log) -> list[tuple[Station, str, list[str]]]:
    """Stations worth knowing about, most serious first, then loudest."""
    rows = [(s, *hit) for s in list(log.stations.values()) if (hit := judge_station(s, log.streaming(s)))]
    return sorted(rows, key=lambda r: (list(LEVELS).index(r[1]), -r[0].best))


def network_name(log: Log, bssid: str) -> str:
    ap = log.aps.get(bssid)
    return (ap.ssid or "a hidden network") if ap else "an unknown network"


def report(log: Log) -> str:
    out, rows = [], findings(log)
    for a in log.aps.values():
        a.vendor = ap_vendor(a.bssid)
    clean = lambda t: "".join(c if c.isprintable() else "?" for c in t)
    out.append(f"HEARD ON THE AIR: {len(log.aps)} access points, {len(log.stations)} devices, {len(rows)} worth knowing about")
    for s, level, why in rows:
        net = network_name(log, s.bssid)
        loud = f"{s.best} dBm" if s.best > -200 else "signal unknown"
        out.append("\n" + clean(f"{LEVELS[level]}: {s.mac}  {loud}, channel {s.channel}, on {net}"))
        out += [clean(f"    - {w}") for w in why]
    odd = [(a, w) for a in log.aps.values() if (w := judge_ap(a))]
    if odd:
        out.append("\nSUSPICIOUS NETWORKS")
        out += [clean(f"  - {a.ssid or '(hidden)'}  {a.bssid}  signal {a.signal}%: {w}") for a, w in sorted(odd, key=lambda x: -x[0].signal)]
    out.append("\nThis includes the neighbours. Roughly: above -50 dBm is likely the same room, below -75 likely another home."
               "\nTo home in on one: cartographer --camera-sweep --find <address>"
               "\nNever an all-clear: wired, sleeping, cellular and memory-card cameras are silent here.")
    return "\n".join(out)


def worker(inp=sys.stdin, out=sys.stdout, monitor=Monitor, linker=None) -> int:
    """The part of the sweep screen that runs as root. Takes one JSON command per line on stdin
    ({"do": "listen", "seconds": 90} | {"do": "find", "mac": ...} | {"do": "stop"}, and for a phone
    {"do": "link", "by": "bt"} | "unlink" | "pair" | "pair-yes" | "pair-no") and writes JSON
    events. When stdin closes, because the screen quit or crashed, it hands Wi-Fi back and exits."""
    import json
    import queue
    import threading

    jobs: queue.Queue = queue.Queue()
    busy, closed = threading.Event(), threading.Event()
    skip = 0                                       # jobs up to this one were stopped before they began

    speaking = threading.Lock()

    def emit(**event):
        try:
            with speaking:
                out.write(json.dumps(event) + "\n")
                out.flush()
        except (OSError, ValueError):
            pass

    link, chores = None, queue.Queue()             # the phone link has a thread of its own and never waits for listening

    def plumb():
        nonlocal link
        while (cmd := chores.get()) is not None:
            if link is None:
                from .link import Link
                link = (linker or Link)(emit)
            try:
                {"link": lambda: link.start(cmd.get("by", "bt"), fresh=bool(cmd.get("fresh"))), "unlink": lambda: (link.stop(), emit(event="link", state="off")), "pair": link.pair,
                 "pair-yes": link.pair_yes, "pair-no": lambda: link.pair_yes(False)}[cmd["do"]]()
            except (RuntimeError, OSError, subprocess.SubprocessError) as err:
                emit(event="link", state="trouble", text=str(err))
        if link:
            link.stop()

    plumber = threading.Thread(target=plumb)

    def read():
        nonlocal skip
        given = 0
        for line in inp:
            try:
                cmd = json.loads(line)
            except ValueError:
                continue
            if cmd.get("do") in ("link", "unlink", "pair", "pair-yes", "pair-no"):
                chores.put(cmd)
            elif cmd.get("do") == "stop":
                skip = given
                if busy.is_set():
                    os.kill(os.getpid(), signal.SIGTERM)
            else:
                given += 1
                jobs.put(cmd)
        closed.set()                               # before looking at busy, so one side always sees the other
        jobs.put(None)
        if busy.is_set():
            os.kill(os.getpid(), signal.SIGTERM)

    last = 0.0

    def survey_event(log, ch, left, final=False):
        nonlocal last
        if final or time.monotonic() - last > 0.4:
            last = time.monotonic()
            for a in log.aps.values():
                a.vendor = a.vendor or ap_vendor(a.bssid)
            emit(event="air", channel=ch, left=left, aps=len(log.aps), stations=len(log.stations), final=final,
                 traffic=[[c, round(n / max(0.1, log.airtime[c]), 1)] for c, n in sorted(log.heard.items())],
                 found=[dict(mac=s.mac, level=lv, why=why, signal=s.best if s.best > -200 else None, channel=s.channel,
                             net=network_name(log, s.bssid)) for s, lv, why in findings(log)],
                 networks=[dict(mac=a.bssid, name=a.ssid, signal=a.signal, why=w)
                           for a in list(log.aps.values()) if (w := judge_ap(a))])

    def stop(*_):                                  # a late "stop" must not kill the helper
        if busy.is_set():
            raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    threading.Thread(target=read, daemon=True).start()
    plumber.start()
    emit(event="ready")
    number = 0
    while (cmd := jobs.get()) is not None:
        number += 1
        try:
            busy.set()
            if closed.is_set():
                break
            if number <= skip:
                raise KeyboardInterrupt
            hosting = link is not None and link.by == "wifi" and link.address and cmd["do"] == "find"
            mon = link.beside(int(cmd.get("channel") or 0)) if hosting else monitor()
            with mon:
                emit(event="started", do=cmd["do"])
                if cmd["do"] == "find":
                    find(mon, cmd["mac"].lower(), lambda ch, dbm: emit(event="meter", channel=ch, signal=dbm),
                         lambda ch, heard: emit(event="heard", channel=ch, heard=heard))
                else:
                    log = survey(mon, cmd["seconds"], survey_event)
                    survey_event(log, 0, 0, final=True)
                    if not log.aps:
                        emit(event="error", text="heard no networks at all, so listening did not work on this card")
        except KeyboardInterrupt:
            pass
        except (RuntimeError, OSError, KeyError, subprocess.TimeoutExpired) as err:
            emit(event="error", text=str(err))
        finally:
            busy.clear()
        emit(event="done")
    chores.put(None)
    plumber.join(120)                              # the network goes back the way it was before this ends
    return 0


def main(seconds: int = 90, target: str = "") -> int:
    argv = ["--find", target] if target else ["--listen", str(seconds)]
    try:
        as_root(argv)
        mon = Monitor()
        say(f"Listening on {mon.wifi}. Wi-Fi is disconnected meanwhile and comes back after.")
        log = None
        try:
            with mon:
                if target:
                    find(mon, target.lower())
                else:
                    log = survey(mon, seconds)
        finally:
            say("Wi-Fi handed back.")
    except KeyboardInterrupt:
        return 0 if target else 130
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as err:
        say(f"Cannot listen: {err}")
        return 1
    if not log.airtime or not log.aps:
        say("Heard no networks at all, so listening did not work on this card. Do not read this as clean.")
        return 1
    print("\n" + report(log))
    return 0
