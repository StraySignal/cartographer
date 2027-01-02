"""The link to a phone, the part that needs root: brings up a small network between the two and puts everything back.

By Bluetooth the laptop joins the phone's own hotspot, and its Wi-Fi card stays free for listening.
By Wi-Fi the laptop hosts a network, for phones that share no hotspot. Then the card has to do both.

Three things put it back: closing the link, the helper ending, and a separate watchdog when the helper is killed."""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from .phone import PORT

RUN = Path("/run/cartographer-link")
STATE = RUN / "state.json"
CON = "cartographer-link"
PROFILE = Path("/run/NetworkManager/system-connections") / f"{CON}.nmconnection"    # gone after a reboot
KEPT = Path("/var/lib/cartographer/network.json")  # the hosted network's name and password, for root only
PAIRED = Path("/var/lib/bluetooth")
ADDRESS = "10.42.77.1"
MON = "cartographer0"
HOTSPOT = "00001116-0000-1000-8000-00805f9b34fb"   # "shares its network", what a phone with a hotspot offers


def out(*cmd: str, timeout: float = 25) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def must(*cmd: str, timeout: float = 40) -> None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError(f"needs the '{cmd[0]}' command") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{cmd[0]} took too long") from None
    if r.returncode:
        raise RuntimeError(clean((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else f"{cmd[0]} failed")[:200])


def clean(text: str) -> str:
    return re.sub(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", "(address)", text)


def save(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(data, f)
    tmp.replace(path)


def load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


# ---- plain parts, tested without a radio -----------------------------------------------------
def paired_phones(folder: Path = PAIRED) -> list[tuple[str, str]]:
    """(address, name) of paired devices that share a network, newest first. Read from disk, because
    bluetoothctl lists none while the radio is off. Only the name and the services are looked at."""
    found = []
    for info in folder.glob("*/*/info"):
        try:
            text = info.read_text(errors="replace")
            when = info.stat().st_mtime
        except OSError:
            continue
        if "[LinkKey]" in text and HOTSPOT in text.lower():
            name = re.search(r"^Name=(.*)$", text, re.M)
            found.append((when, info.parent.name, name[1].strip() if name else "phone"))
    return [(mac, name) for _, mac, name in sorted(found, reverse=True)]


def bt_profile(phone: str) -> str:
    return f"""[connection]
id={CON}
type=bluetooth
autoconnect=false

[bluetooth]
bdaddr={phone}
type=panu

[ipv4]
method=auto
never-default=true
ignore-auto-dns=true

[ipv6]
method=disabled
"""


def wifi_profile(iface: str, name: str, key: str, channel: int) -> str:
    # pmf=1 means off: older cards can not set the extra key it needs, and then the network does not start
    return f"""[connection]
id={CON}
type=wifi
interface-name={iface}
autoconnect=false

[wifi]
mode=ap
ssid={name}
band=bg
channel={channel}

[wifi-security]
key-mgmt=wpa-psk
proto=rsn
pairwise=ccmp
group=ccmp
pmf=1
psk={key}

[ipv4]
method=shared
address1={ADDRESS}/24

[ipv6]
method=disabled
"""


def holder(listing: str, address: str) -> str:
    """Which interface has this address, from "ip -4 -o addr". Its name can not be guessed: bnep0 is often renamed."""
    for f in map(str.split, listing.splitlines()):
        if address and len(f) > 3 and f[3].split("/")[0] == address:
            return f[1]
    return ""


def holes(iface: str, wifi: bool = False) -> list[list[str]]:
    """Firewall openings, on the link's own interface only."""
    rule = lambda proto, port: ["INPUT", "-i", iface, "-p", proto, "--dport", str(port), "-m", "comment", "--comment", CON, "-j", "ACCEPT"]
    return [rule("tcp", PORT), rule("udp", 5353)] + ([rule("udp", 67)] if wifi else [])


def network(fresh: bool = False) -> dict:
    """The hosted network. Its password stays the same, so the phone comes back by itself."""
    have = load(KEPT)
    if fresh or not have.get("key"):
        letters = "abcdefghjkmnpqrstuvwxyz23456789"          # nothing that looks like something else
        name = re.sub(r"[^A-Za-z0-9-]", "", os.uname().nodename.split(".")[0])[:16].upper()
        have = {"name": f"CARTO-{name}", "key": "".join(secrets.choice(letters) for _ in range(20))}
        save(KEPT, have)
    return have


# ---- putting everything back -----------------------------------------------------------------
def restore() -> bool:
    """Safe to run twice, and from a half finished start. True when nothing is left to do."""
    if not STATE.exists():
        return True
    with open(RUN / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = load(STATE)
        if not old:
            return True
        if old.get("monitor"):
            out("iw", "dev", old["monitor"], "del")
        out("nmcli", "con", "down", CON)
        out("nmcli", "con", "delete", CON)
        PROFILE.unlink(missing_ok=True)
        for rule in old.get("holes", []):
            out("iptables", "-D", *rule)
        if old.get("bt_blocked"):
            out("bluetoothctl", "power", "off")
            out("rfkill", "block", "bluetooth")
        if old["by"] == "wifi" and old.get("uuid"):    # back to the Wi-Fi it was on
            out("ip", "link", "set", old["iface"], "up")
            out("nmcli", "dev", "set", old["iface"], "managed", "yes")
            out("nmcli", "dev", "set", old["iface"], "autoconnect", "yes")
            for _ in range(4):
                if f"{old['uuid']}:activated" in out("nmcli", "-t", "-f", "UUID,STATE", "con", "show", "--active").split():
                    break
                out("nmcli", "dev", "wifi", "rescan", "ifname", old["iface"])
                time.sleep(2)
                out("nmcli", "-w", "25", "con", "up", "uuid", old["uuid"], timeout=30)
            else:
                return False                           # keep the state, so that another try can finish it
        STATE.unlink(missing_ok=True)
    return True


def watchdog() -> int:
    """Runs beside the helper. Its stdin closes when the helper is gone, for whatever reason."""
    sys.stdin.read()
    for _ in range(5):
        if restore():
            return 0
        time.sleep(20)
    return 1


# ---- the link itself -------------------------------------------------------------------------
class Link:
    """Works on a thread of its own, so it never holds up listening. `emit` tells the screen what happened."""

    def __init__(self, emit):
        self.emit = emit
        self.lock = threading.Lock()               # one change at a time
        self.wanted = threading.Event()
        self.thread: threading.Thread | None = None
        self.guard: subprocess.Popen | None = None
        self.by, self.channel, self.iface, self.address = "", 0, "", ""
        self.asking: subprocess.Popen | None = None

    # ---- orders ----
    def start(self, by: str, channel: int = 6, fresh: bool = False) -> None:
        self.stop()
        if fresh:
            network(fresh=True)
        self.by, self.channel = by, channel
        self.wanted.set()
        self.thread = threading.Thread(target=self.keep, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """Waits until everything is back."""
        self.wanted.clear()
        self.stop_pairing()
        if self.thread:
            out("nmcli", "con", "down", CON)       # ends a call that is still ringing
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(90)
        self.thread = None
        if not restore():
            self.emit(event="link", state="trouble", text="Wi-Fi did not come back yet. The watchdog keeps trying.")
        elif self.guard:                           # nothing left for it to do
            self.guard.stdin.close()
            self.guard.wait(10)
            self.guard = None

    # ---- the thread ----
    def keep(self) -> None:
        """Up, and up again when it drops, until it is no longer wanted."""
        misses, was = 0, None
        while self.wanted.is_set():
            try:
                with self.lock:
                    alive = bool(self.address) and f"{CON}:activated" in out("nmcli", "-t", "-f", "NAME,STATE", "con", "show", "--active").split()
                    if not alive:
                        self.address = ""
                        if was:
                            self.emit(event="link", state="down")
                            was = None
                        self.up()
                        was, misses = self.address, 0
                        self.emit(event="link", state="up", by=self.by, address=self.address, channel=self.channel,
                                  **({"network": network()} if self.by == "wifi" else {}))
            except (RuntimeError, OSError, subprocess.SubprocessError) as err:
                misses += 1
                self.emit(event="link", state="trouble", text=clean(str(err)))
            for _ in range(6 if misses else 3):
                if not self.wanted.wait(0) or self.nap(1):
                    break
        self.address = ""

    def nap(self, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if not self.wanted.is_set():
                return True
            time.sleep(0.1)
        return False

    def protect(self, state: dict) -> None:
        """Before anything changes: write down how it was, and start the watchdog."""
        if not STATE.exists():
            save(STATE, state)
        if not self.guard or self.guard.poll() is not None:
            root = str(Path(__file__).resolve().parent.parent)
            self.guard = subprocess.Popen([sys.executable, "-B", "-m", "cartographer", "--link-watchdog"], stdin=subprocess.PIPE,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                                          env={**os.environ, "PYTHONPATH": root})

    def radio_on(self) -> None:
        blocked = "Soft blocked: yes" in out("rfkill", "list", "bluetooth")
        self.protect({"by": "bt", "bt_blocked": blocked, "holes": []})
        if blocked:
            must("rfkill", "unblock", "bluetooth")
            time.sleep(2)
        out("bluetoothctl", "power", "on")

    def up(self) -> None:
        for tool in ("nmcli", "ip"):
            if not shutil.which(tool):
                raise RuntimeError(f"needs the '{tool}' command")
        PROFILE.parent.mkdir(parents=True, exist_ok=True)
        self.up_bt() if self.by == "bt" else self.up_wifi()

    def profile(self, text: str) -> None:
        with open(os.open(PROFILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(text)
        must("nmcli", "con", "load", str(PROFILE))

    def up_bt(self) -> None:
        phones = paired_phones()
        if not phones:
            raise RuntimeError("no phone is paired with this laptop yet. Press A")
        self.radio_on()
        why = ""
        for mac, name in phones[:3]:
            self.emit(event="link", state="calling", text=name)
            self.profile(bt_profile(mac))
            try:
                must("nmcli", "-w", "25", "con", "up", CON, timeout=35)
            except RuntimeError as err:
                why = str(err)
                if not self.wanted.is_set():
                    return
                continue
            self.address = out("nmcli", "-g", "IP4.ADDRESS", "con", "show", CON).split("/")[0].strip()
            self.iface = holder(out("ip", "-4", "-o", "addr", "show"), self.address)
            if self.iface:
                self.open(holes(self.iface))
                return
            self.address, why = "", "it gave no address"
        raise RuntimeError(f"{phones[0][1]} did not answer. Is its hotspot on? ({why})")

    def up_wifi(self) -> None:
        iface = self.iface or next((n for n in sorted(os.listdir("/sys/class/net")) if Path(f"/sys/class/net/{n}/wireless").is_dir()), "")
        if not iface:
            raise RuntimeError("no Wi-Fi card")
        if not STATE.exists():
            active = dict(l.rsplit(":", 1)[::-1] for l in out("nmcli", "-t", "-f", "UUID,DEVICE", "con", "show", "--active").splitlines() if ":" in l)
            uuid = active.get(iface, "")
            flags = out("nmcli", "-g", "802-11-wireless-security.psk-flags", "con", "show", uuid).strip() if uuid else ""
            if flags and not flags.startswith("0"):
                raise RuntimeError("the Wi-Fi password is in a desktop wallet, so Wi-Fi could not come back by itself")
            self.protect({"by": "wifi", "iface": iface, "uuid": uuid, "holes": []})
        else:
            self.protect({})
        net = network()
        self.iface = iface
        self.open(holes(iface, wifi=True))         # before the phone asks for an address
        self.profile(wifi_profile(iface, net["name"], net["key"], self.channel))
        must("nmcli", "-w", "20", "con", "up", CON, timeout=30)
        self.address = ADDRESS

    def open(self, rules: list[list[str]]) -> None:
        if not shutil.which("iptables"):
            return
        state = load(STATE)
        for old in state.get("holes", []):         # the interface may have a new name
            out("iptables", "-D", *old)
        save(STATE, {**state, "holes": rules})
        for r in rules:
            must("iptables", "-I", *r)

    def beside(self, channel: int):
        """Something to listen with while this laptop hosts the phone's network: only on the channel they share."""
        from .listen import SNAP, Monitor, _interrupt
        link = self
        if not 1 <= channel <= 11:
            raise RuntimeError("the laptop cannot hear this one and keep its own network up at once. The Bluetooth link can")

        class Beside(Monitor):
            def __init__(self):
                self.wifi, self.sock, self.buf = link.iface, None, bytearray(SNAP)
                self.phy = Path(f"/sys/class/net/{self.wifi}/phy80211/name").read_text().strip()
                self.mac = Path(f"/sys/class/net/{self.wifi}/address").read_text().strip()
                self.channels = {channel: 2407 + 5 * channel}

            def __enter__(self):
                self.before = {sig: signal.signal(sig, _interrupt) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
                try:
                    if link.channel != channel:
                        with link.lock:            # the phone follows by itself, that takes a few seconds
                            link.channel = channel
                            link.up_wifi()
                    out("iw", "dev", MON, "del")
                    save(STATE, {**load(STATE), "monitor": MON})
                    self._run("iw", "phy", self.phy, "interface", "add", MON, "type", "monitor")
                    out("nmcli", "dev", "set", MON, "managed", "no")
                    self._run("ip", "link", "set", MON, "up")
                    self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
                    self.sock.bind((MON, 0))
                except BaseException:
                    self.__exit__()
                    raise
                return self

            def __exit__(self, *_):
                for sig in self.before:
                    signal.signal(sig, signal.SIG_IGN)
                if self.sock:
                    self.sock.close()
                out("iw", "dev", MON, "del")
                for sig, handler in self.before.items():
                    signal.signal(sig, handler)

            def tune(self, ch):
                return True                        # it hears the channel the network is on

        return Beside()

    # ---- pairing a phone, once ----
    def pair(self, minutes: float = 4) -> None:
        """Lets one phone pair. The number it shows goes to the screen, and only pair_yes() accepts it."""
        self.stop()
        self.wanted.set()
        self.thread = threading.Thread(target=self.pairing, args=(minutes * 60,), daemon=True)
        self.thread.start()

    def pairing(self, seconds: float) -> None:
        try:
            self.radio_on()
            p = self.asking = subprocess.Popen(["bluetoothctl", "--agent", "DisplayYesNo"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                               stderr=subprocess.DEVNULL, text=True, errors="replace", bufsize=0)
            for line in ("default-agent", "pairable on", "discoverable on"):
                self.say(line)
            threading.Timer(seconds, self.stop_pairing).start()
            self.emit(event="pair", state="ready", text=os.uname().nodename)
            seen, before = "", {m for m, _ in paired_phones()}
            while self.wanted.is_set() and (ch := p.stdout.read(1)):
                seen = (seen + ch)[-400:]
                if m := re.search(r"passkey\s+(\d{1,6})\s*\(yes/no\):", seen):
                    self.emit(event="pair", state="compare", number=f"{int(m[1]):06d}")
                    seen = ""
                elif re.search(r"Authorize service[^\n]*\(yes/no\):", seen):
                    self.say("no")                 # the laptop calls the phone, never the other way round
                    seen = ""
                elif re.search(r"Paired: yes", seen):
                    self.emit(event="pair", state="done", known=bool({m for m, _ in paired_phones()} - before))
                    break
        except (RuntimeError, OSError) as err:
            self.emit(event="pair", state="trouble", text=clean(str(err)))
        finally:
            self.stop_pairing()
            self.emit(event="pair", state="over")

    def say(self, line: str) -> None:
        try:
            self.asking.stdin.write(line + "\n")
        except (AttributeError, OSError, ValueError):
            pass

    def pair_yes(self, yes: bool = True) -> None:
        self.say("yes" if yes else "no")

    def stop_pairing(self) -> None:
        if p := self.asking:
            for line in ("discoverable off", "pairable off", "quit"):
                self.say(line)
            self.asking = None
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
