"""Who took this scan, from where and when: shown as a dot code at the top and saved with every export."""
from __future__ import annotations

import ipaddress
import re
import socket
import time
from dataclasses import dataclass
from pathlib import Path

from . import code, sweep

COLUMNS = ["Scanned by", "Scanner IP", "Scanner MAC", "Scan started"]


@dataclass(frozen=True)
class Stamp:
    host: str
    ip: str       # '' when this computer was on no network
    mac: str      # '' when there is none, as on a VPN
    when: float

    def row(self) -> list[str]:
        return [self.host, self.ip, self.mac, time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(self.when))]

    def dots(self) -> list[str]:
        return code.draw(code.encode(self.host, self.ip, self.mac, self.when))

    def text(self, width: int) -> str:
        """As much as fits: everything, then without the MAC, then only who and when."""
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.when))
        ip = self.ip or "offline"
        for parts in ((self.host, ip, self.mac or "no MAC", at), (self.host, ip, at), (self.host, at)):
            if len(line := "  ".join(parts)) <= width:
                return line
        room = width - len(at) - 2
        return f"{self.host[:room - 1]}…  {at}" if room > 3 else at[:max(0, width)]


def own_mac(ifname: str) -> str:
    if sweep.MAC_OS:
        m = re.search(r"^\s+ether (\S+)", sweep._out("ifconfig", ifname), re.M)
        return m[1] if m else ""
    try:
        mac = Path(f"/sys/class/net/{ifname}/address").read_text().strip()
    except OSError:
        return ""
    return mac if re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac) and mac != "00:00:00:00:00:00" else ""


def take(networks: list[str]) -> Stamp:
    """This computer's address on the first of these networks it is on, else on its way out."""
    host = "".join(c for c in socket.gethostname().split(".")[0] if c.isprintable()) or "unknown"
    ifaces, (out, _) = sweep.interfaces(), sweep.default_route()
    nets = [ipaddress.ip_network(n) for n in networks]
    on = [i for n in nets for i in ifaces if i[1].ip in n or n.subnet_of(i[1].network)]
    on += sweep.pick_networks(ifaces, out, sweep.is_wifi) if not nets else [i for i in ifaces if i[0] == out]
    name, iface = (on or [("", None)])[0]
    return Stamp(host, str(iface.ip) if iface else "", own_mac(name) if name else "", time.time())
