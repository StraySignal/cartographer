"""Security sweep: look for cameras and sound sensors on a network you are a guest on.

Standard library only, so it runs without the venv. It identifies devices from what they
announce or answer to anyone: it never logs in, tries passwords or opens a video stream.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import ipaddress
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import textwrap
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import scan

# ---- what we know ----------------------------------------------------------------------------
CAMERA, SOUND, HOUSE, LOOK, UNKNOWN, FINE = "camera", "sound", "house", "look", "unknown", "fine"
LEVELS = {
    CAMERA: "LIKELY CAMERA",
    SOUND: "LIKELY SOUND SENSOR OR MICROPHONE",
    HOUSE: "LOCKS, MOTION AND OCCUPANCY",
    LOOK: "WORTH A LOOK",
    UNKNOWN: "COULD NOT IDENTIFY",
    FINE: "PROBABLY FINE",
}

# Matched against the start of the manufacturer name, so "Nest Labs" never matches "Nestle".
CAMERA_VENDORS = re.compile(
    r"(ring llc|blink by amazon|arlo tech|wyze labs|nest labs|hangzhou hikvision|prama hikvision|"
    r"hangzhou ezviz|zhejiang dahua|zhejiang huaray|zhejiang uniview|reolink|amcrest|foscam|"
    r"shenzhen foscam|axis communications|vivotek|hanwha vision|hanwha techwin|verkada|swann comm|"
    r"lorex tech|tiandy|zmodo|tianjin hualai|shanghai imilab|mobotix|avigilon|geovision|xiongmai|"
    r"hangzhou xiongmai)", re.I)
# Makers of both cameras and ordinary gear, or of the bare Wi-Fi chip inside something else.
MIXED_VENDORS = [
    (r"amazon tech", "Amazon makes Echo speakers (microphones) and Fire TV, and is used in Ring and Blink gear"),
    (r"google", "Google makes Nest cameras, speakers with microphones, and Chromecasts"),
    (r"sonos", "Sonos speaker, many models have microphones"),
    (r"vivint", "Vivint makes alarm systems and cameras"),
    (r"ecobee", "ecobee thermostat: senses whether someone is home, some models have a microphone"),
    (r"(lumi united|woan tech)", "Aqara and SwitchBot make cameras, locks and motion sensors"),
    (r"tp-link", "TP-Link makes Tapo and Kasa cameras as well as routers and plugs"),
    (r"ubiquiti", "Ubiquiti makes UniFi Protect cameras as well as access points and switches"),
    (r"d-link", "D-Link makes cameras as well as routers"),
    (r"(beijing )?xiaomi", "Xiaomi makes cameras as well as phones and appliances"),
    (r"logitech", "Logitech makes Circle cameras as well as hubs"),
    (r"xiamen milesight", "Milesight makes cameras and sensors"),
    (r"tuya", "Tuya module: smart plugs and bulbs, also budget cameras and sensors"),
    (r"espressif", "Espressif chip: smart plugs and bulbs, also DIY cameras and sound sensors"),
    (r"(altobeam|ingenic|shenzhen bilian|(hunan )?fn-link|ampak|sercomm)",
     "generic Wi-Fi module often found in budget cameras, also in other gadgets"),
    (r"(texas instruments|silicon lab|murata)", "generic wireless chip, used in Ring gear and many other gadgets"),
]
FINE_VENDORS = re.compile(
    r"(apple|nintendo|sony interactive|roku|canon|hewlett packard|hp inc|seiko epson|brother industries|"
    r"valve corp|signify|philips lighting|intel corporate)", re.I)

# (pattern, level, meaning) for names a device gives itself: hostname, mDNS, web page, Wi-Fi name.
NAMES = [
    (r"\bminut\b|\bminut[-_ ]|point[ -]configuration", SOUND, "Minut noise sensor"),
    (r"noise[-_ ]?aware", SOUND, "NoiseAware noise sensor"),
    (r"roomonitor", SOUND, "Roomonitor noise sensor"),
    (r"alertify", SOUND, "Alertify noise sensor"),
    (r"party[-_ ]?squasher", SOUND, "Party Squasher occupancy sensor (counts phones)"),
    (r"noise[-_ ]?(sensor|monitor|meter)|sound[-_ ]?(sensor|meter)|decibel", SOUND, "names itself a noise sensor"),
    (r"\becho(-| )?(dot|show|pop|studio|\w{6,})|\balexa", SOUND, "Amazon Echo, has microphones"),
    (r"google[-_ ]?home|nest[-_ ]?(mini|audio|hub)", SOUND, "Google or Nest speaker, has microphones"),
    (r"homepod", SOUND, "HomePod, has microphones"),
    (r"\bring[-_ ]?(doorbell|cam|stick|spotlight|floodlight|indoor|setup|pro|[0-9a-f]{6}\b)", CAMERA, "Ring device"),
    (r"\bring\b", CAMERA, "Ring device"),
    (r"nest[-_ ]?(cam|doorbell|hello)", CAMERA, "Nest camera"),
    (r"\bblink[-_ ]", CAMERA, "Blink device"),
    (r"wyze", CAMERA, "Wyze device"),
    (r"\barlo\b", CAMERA, "Arlo device"),
    (r"eufy[-_ ]?(cam|security|doorbell)|\bt8[0-9]{3}\b", CAMERA, "Eufy security device"),
    (r"hikvision|\bds-2(cd|de|td)|app-webs|dnvrs-webs|ezviz", CAMERA, "Hikvision or Ezviz camera or recorder"),
    (r"dahua|\bipc-h[fd]|\bamcrest", CAMERA, "Dahua or Amcrest camera or recorder"),
    (r"reolink|foscam|vivotek|\bannke\b|\blorex\b|\bswann\b|\btapo[-_ ]?c\d|unifi[-_ ]?protect|\buvc\b", CAMERA, "camera brand"),
    (r"frigate|blue ?iris|shinobi|motioneye|zoneminder|go2rtc|scrypted|synology surveillance", CAMERA, "camera recording software"),
    (r"hipcam|h264dvr|netsurveillance|netwave|xmeye|yoosee|\bgw_ap|lookcam|newcam|vstarcam|^mv\d{5,}$|^ipc([-_ ]|\d|$)",
     CAMERA, "name used by budget cameras"),
    (r"ip[-_ ]?cam|web[-_ ]?cam|cloud[-_ ]?cam|wifi[-_ ]?cam|esp32[-_ ]?cam|v380|doorbell|net(work)?[-_ ]?camera|\bcamera\b|\bcam[-_ ]?\d*\b(?!['’])|\bn[vd]r\b|\bdvr\b",
     CAMERA, "names itself a camera, doorbell or recorder"),
    (r"\baugust\b|\byale\b|schlage|kwikset|ttlock|igloohome|lockly|ultraloq|smart ?lock|door ?lock", HOUSE,
     "smart lock, logs when the door is used"),
    (r"simplisafe|\babode\b|ring[-_ ]?alarm|alarm[-_ ]?(panel|hub|system)|konnected", HOUSE, "alarm system, usually has motion and door sensors"),
    (r"ecobee|nest[-_ ]?thermostat|thermostat", HOUSE, "thermostat, many sense whether someone is home"),
    (r"occupancy|presence|mmwave|people[-_ ]?count|motion[-_ ]?sens", HOUSE, "motion or occupancy sensor"),
    (r"smartthings|hubitat|home ?assistant|\bhue[-_ ]?bridge|aqara", HOUSE, "smart home hub, can relay motion and door sensors"),
    (r"^smartlife[-_]|^esp[-_]?[0-9a-f]{6}$|^esp32|^esp8266", LOOK, "gadget waiting to be set up: could be a plug, bulb, camera or sensor"),
]

RTSP_PORTS = (554, 5543, 7447, 8554, 10554)
CAM_PORTS = {37777: "Dahua control port", 34567: "XMeye/Xiongmai camera port", 8899: "common ONVIF camera port",
             8000: "used by Hikvision and Reolink, also by other software",
             9000: "used by Reolink, also by other software", 1935: "video streaming port (RTMP)",
             6036: "used by TVT recorders"}
WEB_PORTS = (80, 81, 8080)
ONVIF_TYPES = re.compile(r"NetworkVideoTransmitter|onvif\.org", re.I)
HAP_CATEGORY = {"17": (CAMERA, "HomeKit camera"), "18": (CAMERA, "HomeKit video doorbell"),
                "6": (HOUSE, "HomeKit door lock"), "9": (HOUSE, "HomeKit thermostat"), "10": (HOUSE, "HomeKit sensor"),
                "11": (HOUSE, "HomeKit security system"),
                "2": (LOOK, "HomeKit bridge, stands in for other devices that may include cameras or sensors")}
VIDEO_SERVICES = {"_axis-video._tcp.local", "_rtsp._tcp.local", "_onvif._tcp.local", "_nvr._tcp.local", "_camera._tcp.local"}
MDNS_SERVICES = ("_hap._tcp.local", *sorted(VIDEO_SERVICES), "_googlecast._tcp.local",
                 "_amzn-alexa._tcp.local", "_services._dns-sd._udp.local")
SELF, GATEWAY = "this computer", "the router"


@dataclass
class Evidence:
    host: scan.Host
    role: str = ""                                    # SELF, GATEWAY or ""
    rtsp: list[int] = field(default_factory=list)     # ports that answered as RTSP
    ports: list[int] = field(default_factory=list)    # other camera ports that are open
    names: list[str] = field(default_factory=list)    # web titles, server headers, mDNS names
    onvif: str = ""
    p2p: bool = False
    hap: str = ""                                     # HomeKit accessory category
    services: set[str] = field(default_factory=set)


# Bluetooth SIG assigned numbers: company IDs (manufacturer data) and 16-bit member UUIDs.
_LOCK, _MIXED = "smart lock, logs when the door is used", "could be a camera, lock, speaker or sensor"
BLE_COMPANY = {
    0x07E5: (SOUND, "Minut noise sensor"), 0x0C19: (CAMERA, "Arlo"), 0x0E25: (CAMERA, "Hikvision"), 0x0D5B: (CAMERA, "Axis"),
    0x01D1: (HOUSE, "August " + _LOCK), 0x0BDE: (HOUSE, "Yale " + _LOCK), 0x012E: (HOUSE, "Assa Abloy " + _LOCK),
    0x013B: (HOUSE, "Schlage/Allegion " + _LOCK), 0x0356: (HOUSE, "Kwikset " + _LOCK), 0x0F85: (HOUSE, "TTLock " + _LOCK),
    0x05BA: (HOUSE, "igloohome " + _LOCK), 0x0199: (HOUSE, "Salto " + _LOCK), 0x0C64: (HOUSE, "dormakaba " + _LOCK),
    0x06B1: (HOUSE, "SimpliSafe alarm system"), 0x0DE8: (HOUSE, "Vivint alarm system"), 0x07D6: (HOUSE, "ecobee thermostat or sensor"),
    0x03D1: (HOUSE, "Density people counter"), 0x0870: (LOOK, "Wyze: " + _MIXED), 0x01B5: (LOOK, "Nest: " + _MIXED),
    0x0171: (LOOK, "Amazon: Echo, Ring or Fire TV"), 0x07D0: (LOOK, "Tuya gadget"), 0x02E5: (LOOK, "Espressif gadget"),
    0x0B27: (LOOK, "Aqara: " + _MIXED), 0x0969: (LOOK, "SwitchBot: " + _MIXED), 0x0CC2: (LOOK, "Anker/Eufy: " + _MIXED + ", or earbuds"),
}
BLE_UUID = {
    0xFD3A: (CAMERA, "Verkada"), 0xFD3B: (CAMERA, "Verkada"), 0xFE24: BLE_COMPANY[0x01D1], 0xFCF4: BLE_COMPANY[0x013B],
    0xFCBF: BLE_COMPANY[0x012E], 0xFD7B: BLE_COMPANY[0x0870], 0xFEB0: BLE_COMPANY[0x01B5], 0xFEAF: BLE_COMPANY[0x01B5],
    0xFE00: BLE_COMPANY[0x0171], 0xFE03: BLE_COMPANY[0x0171], 0xFE15: BLE_COMPANY[0x0171], 0xFD50: BLE_COMPANY[0x07D0],
    0xFCB9: BLE_COMPANY[0x0B27], 0xFD3D: BLE_COMPANY[0x0969],
}


# ---- verdicts --------------------------------------------------------------------------------
def match_name(text: str) -> tuple[str, str] | None:
    for pat, level, meaning in NAMES:
        if re.search(pat, text, re.I):
            return level, meaning
    return None


def judge(e: Evidence) -> tuple[str, list[str]]:
    """Verdict plus the reasons for it. Anything not positively recognised stays unidentified."""
    found: list[tuple[str, str]] = []
    if e.rtsp:
        found.append((CAMERA, "answers as a video stream (RTSP) on port " + ", ".join(map(str, e.rtsp))))
    if e.onvif:
        found.append((CAMERA, f"announces itself as a security camera (ONVIF){': ' + e.onvif if e.onvif != 'yes' else ''}"))
    if e.p2p:
        found.append((CAMERA, "answers the phone-app protocol used by cheap Wi-Fi cameras (PPPP)"))
    if e.hap in HAP_CATEGORY:
        level, what = HAP_CATEGORY[e.hap]
        found.append((level, f"announces itself as a {what}"))
    if e.services & VIDEO_SERVICES:
        found.append((CAMERA, "advertises a video service"))
    if "_amzn-alexa._tcp.local" in e.services:
        found.append((SOUND, "advertises Alexa, has microphones"))
    for name in dict.fromkeys([e.host.hostname, *e.names]):
        hit = match_name(name) if name else None
        if hit:
            found.append((hit[0], f'{hit[1]} (name: "{name[:60]}")'))
    vendor = e.host.vendor.strip()
    chime = re.search(r"\bchime(pro)?\b", e.host.hostname, re.I)
    if chime:
        found = [f for f in found if not f[1].startswith("Ring device")]
        found.append((LOOK, "Ring Chime: a doorbell speaker, not a camera, but it means a Ring camera or doorbell is likely nearby"))
    if vendor and not chime and CAMERA_VENDORS.match(vendor):
        found.append((CAMERA, f"made by {vendor}, a camera brand"))
    if e.role != GATEWAY:
        for pat, why in MIXED_VENDORS:
            if vendor and re.match(pat, vendor, re.I):
                found.append((LOOK, why))
                break
    for p in e.ports:
        found.append((LOOK, f"port {p} open: {CAM_PORTS.get(p, 'video port, but it did not answer as video')}"))

    if e.role == SELF:
        return FINE, [SELF]
    if found:
        order = list(LEVELS)
        level = min((lv for lv, _ in found), key=order.index)
        return level, [why for _, why in sorted(found, key=lambda f: order.index(f[0]))]
    if e.role == GATEWAY:
        return FINE, [GATEWAY]
    if vendor and FINE_VENDORS.match(vendor):
        return FINE, [f"made by {vendor}, nothing camera-like found"]
    if vendor == "(private MAC)":
        return UNKNOWN, ["hides its maker, normal for phones and laptops, but not proof of one"]
    return UNKNOWN, [f"made by {vendor}, nothing camera-like found" if vendor else "maker unknown, nothing camera-like found"]


def isolation_warning(evidence: list[Evidence]) -> str:
    """Reason to distrust a quiet result, or ''."""
    if not evidence:
        return "Not connected, so no network was swept, only what is in radio range."
    others = [e for e in evidence if not e.role]
    gw = next((e.host.mac for e in evidence if e.role == GATEWAY and e.host.mac), "")
    if gw and sum(e.host.mac == gw for e in others) >= 3:
        return "The router is answering for other devices, so this network hides guests from each other."
    if not others:
        return "Only the router and this computer are visible. This network probably hides devices from each other."
    return ""


# ---- network details (Linux and macOS) -------------------------------------------------------
MAC_OS = sys.platform == "darwin"


def _out(*cmd: str, timeout: float = 10) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def parse_ifconfig(text: str) -> list[tuple[str, ipaddress.IPv4Interface]]:
    nets, name = [], ""
    for line in text.splitlines():
        if m := re.match(r"(\S+?): flags=", line):
            name = m[1]
        elif (m := re.match(r"\s+inet (\S+) netmask 0x([0-9a-f]{8})", line)) and name != "lo0":
            nets.append((name, ipaddress.IPv4Interface(f"{m[1]}/{bin(int(m[2], 16)).count('1')}")))
    return nets


def interfaces() -> list[tuple[str, ipaddress.IPv4Interface]]:
    return parse_ifconfig(_out("ifconfig")) if MAC_OS else scan.local_networks()


def default_route() -> tuple[str, str]:
    """(interface, gateway) or ('', '')."""
    if MAC_OS:
        text = _out("route", "-n", "get", "default")
        dev, gw = (re.search(rf"{k}: (\S+)", text) for k in ("interface", "gateway"))
        return (dev[1], gw[1]) if dev and gw else ("", "")
    for r in json.loads(_out("ip", "-j", "-4", "route", "show", "default") or "[]"):
        if r.get("gateway"):
            return r["dev"], r["gateway"]
    return "", ""


def is_wifi(ifname: str) -> bool:
    if MAC_OS:
        return bool(re.search(rf"Wi-Fi\s+Device: {re.escape(ifname)}\b", _out("networksetup", "-listallhardwareports")))
    return os.path.isdir(f"/sys/class/net/{ifname}/wireless")


def parse_neighbours(text: str) -> dict[str, str]:
    """IP to MAC from `ip -4 neigh` or macOS `arp -an` (which drops leading zeros)."""
    out = {}
    for line in text.splitlines():
        m = re.search(r"(\d+\.\d+\.\d+\.\d+)\)?.*?\b((?:[0-9a-f]{1,2}:){5}[0-9a-f]{1,2})\b", line, re.I)
        if m and not re.search(r"FAILED|INCOMPLETE", line):
            mac = ":".join(x.zfill(2) for x in m[2].lower().split(":"))
            if mac != "ff:ff:ff:ff:ff:ff" and not int(mac[:2], 16) & 1:
                out[m[1]] = mac
    return out


def neighbours() -> dict[str, str]:
    return parse_neighbours(_out("arp", "-an") if MAC_OS else _out("ip", "-4", "neigh"))


def pick_networks(ifaces, default_if: str, wifi=is_wifi):
    """Wi-Fi networks if there are any, else the default route's. Never VPNs, so a tunnel home
    is not swept from someone else's house."""
    return [i for i in ifaces if wifi(i[0])] or [i for i in ifaces if i[0] == default_if]


def clamp(iface: ipaddress.IPv4Interface) -> ipaddress.IPv4Network:
    """The network, or the /20 around our own address when it is too big to sweep."""
    net = iface.network
    return net if net.num_addresses <= scan.MAX_HOSTS else ipaddress.ip_network(f"{iface.ip}/20", strict=False)


# ---- probes ----------------------------------------------------------------------------------
async def _ask(ip: str, port: int, request: bytes, timeout: float = 2.0) -> bytes | None:
    """None if the port is closed, else whatever came back (maybe b'')."""
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), 1.5)
    except (asyncio.TimeoutError, OSError):
        return None
    data = b""
    try:
        w.write(request)
        await w.drain()
        while len(data) < 16384:
            chunk = await asyncio.wait_for(r.read(4096), timeout)
            if not chunk:
                break
            data += chunk
            if request.startswith(b"OPTIONS"):
                break
    except (asyncio.TimeoutError, OSError):
        pass
    finally:
        w.close()
    return data


async def rtsp_probe(ip: str, port: int) -> bool | None:
    """True: speaks RTSP. False: open but silent. None: closed. OPTIONS only, no stream."""
    data = await _ask(ip, port, f"OPTIONS rtsp://{ip}:{port}/ RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
    return None if data is None else data.startswith(b"RTSP/")


def web_names(page: str) -> list[str]:
    out = re.findall(r"^Server:\s*(.+?)\s*$", page, re.I | re.M)[:1]
    out += re.findall(r'^WWW-Authenticate:.*?realm="([^"]+)"', page, re.I | re.M)[:1]
    out += [" ".join(t.split()) for t in re.findall(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)[:1]]
    return [t for t in out if t]


async def probe_host(e: Evidence) -> None:
    ip = e.host.ip

    async def rtsp(p):
        r = await rtsp_probe(ip, p)
        if r:
            e.rtsp.append(p)
        elif r is False:
            e.ports.append(p)

    async def port(p):
        if await scan._port(ip, p):
            e.ports.append(p)

    async def web(p):
        data = await _ask(ip, p, f"GET / HTTP/1.0\r\nHost: {ip}\r\n\r\n".encode())
        if data:
            e.names += web_names(data.decode("utf-8", "replace"))

    await asyncio.gather(*map(rtsp, RTSP_PORTS), *map(port, CAM_PORTS), *map(web, WEB_PORTS))
    e.rtsp.sort()
    e.ports.sort()


class _Collect(asyncio.DatagramProtocol):
    def __init__(self):
        self.got: list[tuple[str, bytes]] = []

    def datagram_received(self, data, addr):
        self.got.append((addr[0], data))

    def error_received(self, exc):
        pass


async def _shout(messages: list[tuple[bytes, tuple[str, int]]], local_ip: str, wait: float,
                 mdns: bool = False) -> list[tuple[str, bytes]]:
    """Send UDP messages (twice, Wi-Fi loses some) from local_ip and collect replies."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setblocking(False)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
        if mdns:  # share 5353 with avahi and hear multicast answers, which firewalls usually allow
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            s.bind(("", 5353))
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                         socket.inet_aton("224.0.0.251") + socket.inet_aton(local_ip))
        else:
            s.bind((local_ip, 0))
    except OSError:
        s.close()
        return []
    t, proto = await asyncio.get_running_loop().create_datagram_endpoint(_Collect, sock=s)
    try:
        for _ in range(2):
            for msg, addr in messages:
                t.sendto(msg, addr)
            await asyncio.sleep(wait / 2)
    finally:
        t.close()
    return proto.got


def onvif_probe_message() -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8"?><e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
            f'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
            f'xmlns:dn="http://www.onvif.org/ver10/network/wsdl"><e:Header><w:MessageID>uuid:{uuid.uuid4()}</w:MessageID>'
            f'<w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
            f'<w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>'
            f'<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>').encode()


def parse_onvif(data: bytes) -> str:
    """Make/model from a ProbeMatch, 'yes' if it is a camera without one, '' if it is not a camera
    (printers and Windows PCs answer WS-Discovery too)."""
    text = data.decode("utf-8", "replace")
    if "ProbeMatch" not in text or not ONVIF_TYPES.search(text):
        return ""
    from urllib.parse import unquote
    bits = [unquote(m) for k in ("name", "hardware") for m in re.findall(rf"onvif://www\.onvif\.org/{k}/([^\s<]+)", text)[:1]]
    return " ".join(dict.fromkeys(bits)) or "yes"


SSDP = b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\nMX: 2\r\nST: ssdp:all\r\n\r\n'


async def ssdp_names(ip: str, replies: list[bytes]) -> list[str]:
    """Names from a device's UPnP answers and the description file it points to (on that device only)."""
    from urllib.parse import urlsplit
    out, urls = [], set()
    for data in replies:
        text = data.decode("utf-8", "replace")
        out += re.findall(r"^SERVER:\s*(.+?)\s*$", text, re.I | re.M)
        urls.update(re.findall(r"^LOCATION:\s*(\S+)", text, re.I | re.M))
    for url in sorted(urls)[:3]:
        try:
            u = urlsplit(url)
            host, port = u.hostname, u.port or 80
        except ValueError:
            continue
        if host == ip and u.scheme == "http":
            page = await _ask(ip, port, f"GET {u.path or '/'} HTTP/1.0\r\nHost: {ip}\r\n\r\n".encode()) or b""
            out += re.findall(r"<(?:friendlyName|modelName|modelDescription)>([^<]+)<", page.decode("utf-8", "replace"))
            if b"DigitalSecurityCamera" in page:
                out.append("UPnP security camera")
    return list(dict.fromkeys(out))


def mdns_query(names) -> bytes:
    q = struct.pack(">6H", 0, 0, len(names), 0, 0, 0)
    for n in names:
        q += b"".join(bytes([len(p)]) + p.encode() for p in n.split(".")) + b"\0" + struct.pack(">HH", 12, 1)
    return q


def parse_mdns(data: bytes) -> list[tuple[str, int, object]]:
    """(name, type, value) for the PTR (str) and TXT (dict) records of a DNS response."""
    def name(o: int) -> tuple[str, int]:
        parts, end, hops = [], None, 0
        while data[o]:
            n = data[o]
            if n & 0xC0 == 0xC0:
                end = end or o + 2
                o = (n & 0x3F) << 8 | data[o + 1]
                hops += 1
                if hops > 20:
                    raise ValueError("pointer loop")
            else:
                parts.append(data[o + 1:o + 1 + n].decode("utf-8", "replace"))
                o += n + 1
        return ".".join(parts), end or o + 1

    out: list[tuple[str, int, object]] = []
    try:
        _, flags, qd, an, ns, ar = struct.unpack(">6H", data[:12])
        if not flags & 0x8000:
            return []
        o = 12
        for _ in range(qd):
            o = name(o)[1] + 4
        for _ in range(an + ns + ar):
            nm, o = name(o)
            typ, _, _, ln = struct.unpack(">HHIH", data[o:o + 10])
            o += 10
            if typ == 12:
                out.append((nm, typ, name(o)[0]))
            elif typ == 16:
                txt, p = {}, o
                while p < o + ln:
                    k, _, v = data[p + 1:p + 1 + data[p]].decode("utf-8", "replace").partition("=")
                    txt[k.lower()] = v
                    p += 1 + data[p]
                out.append((nm, typ, txt))
            o += ln
    except (IndexError, struct.error, ValueError):
        pass
    return out


def apply_mdns(e: Evidence, data: bytes) -> None:
    for nm, typ, val in parse_mdns(data):
        low = nm.lower()
        if typ == 12:
            if low == "_services._dns-sd._udp.local":
                e.services.add(str(val).lower())
            elif low in MDNS_SERVICES:
                e.services.add(low)
                e.names.append(str(val).split("._")[0])
        elif "._hap._tcp" in low:
            e.hap = val.get("ci", e.hap)
            e.names.append(val.get("md", ""))
        elif "._googlecast._tcp" in low:
            e.names += [val.get("md", ""), val.get("fn", "")]
    e.names = [n for n in dict.fromkeys(e.names) if n]


async def discover(evidence: dict[str, Evidence], local_ip: str, broadcast: str) -> None:
    """ONVIF, cheap-camera P2P and mDNS. The first two also go straight to each host, because a
    firewall such as ufw drops answers to a multicast question."""
    onvif, p2p = onvif_probe_message(), b"\xf1\x30\x00\x00"
    ips = [ip for ip, e in evidence.items() if e.role != SELF]
    o, p, u, m = await asyncio.gather(
        _shout([(onvif, (a, 3702)) for a in ["239.255.255.250", *ips]], local_ip, 5),
        _shout([(p2p, (a, 32108)) for a in [broadcast, *ips]], local_ip, 4),
        _shout([(SSDP, (a, 1900)) for a in ["239.255.255.250", *ips]], local_ip, 5),
        _shout([(mdns_query(MDNS_SERVICES), ("224.0.0.251", 5353))], local_ip, 5, mdns=True))

    def at(ip):  # a device can answer here without having answered the ping sweep
        if ip not in evidence and ip != local_ip:
            evidence[ip] = Evidence(scan.Host(ip, alive=True))
        return evidence.get(ip)

    for ip, data in o:
        hit = parse_onvif(data)
        if hit and (e := at(ip)):
            e.onvif = hit if e.onvif in ("", "yes") else e.onvif
    for ip, data in p:
        if len(data) >= 4 and data[0] == 0xF1 and data != p2p and (e := at(ip)):
            e.p2p = True
    for ip, data in m:
        if e := evidence.get(ip):
            apply_mdns(e, data)
    by_ip: dict[str, list[bytes]] = {}
    for ip, data in u:
        by_ip.setdefault(ip, []).append(data)

    async def upnp(e, replies):
        e.names += await ssdp_names(e.host.ip, replies)

    await asyncio.gather(*(upnp(e, d) for ip, d in by_ip.items() if (e := at(ip)) and e.role != SELF))


# ---- Wi-Fi airspace --------------------------------------------------------------------------
@dataclass
class AP:
    ssid: str
    bssid: str
    signal: int
    channel: str
    vendor: str = ""


def parse_nmcli(text: str) -> list[AP]:
    """`nmcli -t` separates with ':' and escapes literal ones as '\\:'."""
    out = []
    for line in text.splitlines():
        f = [re.sub(r"\\(.)", r"\1", x) for x in re.split(r"(?<!\\):", line)]
        if len(f) >= 4 and f[-2].isdigit():
            out.append(AP(":".join(f[:-3]), f[-3].lower(), int(f[-2]), f[-1]))
    return out


def ap_vendor(bssid: str) -> str:
    v = scan.vendor_for(bssid)
    if v == "(private MAC)":  # access points derive extra addresses by setting this bit
        v = scan.vendor_for(f"{int(bssid[:2], 16) & ~2:02x}{bssid[2:]}")
        return f"{v} (guess)" if v else ""
    return v


def judge_ap(ap: AP) -> str:
    """Why this access point is interesting, or ''."""
    hit = match_name(ap.ssid) if ap.ssid else None
    if hit:
        return f"network name suggests: {hit[1]}"
    if CAMERA_VENDORS.match(ap.vendor):
        return f"broadcast by {ap.vendor}, a camera brand"
    if re.match(r"espressif|tuya|altobeam|ingenic", ap.vendor, re.I):
        return f"broadcast by a gadget chip ({ap.vendor}), not a normal router"
    return ""


def parse_airport(text: str) -> list[AP]:
    """macOS system_profiler. It gives no hardware addresses, and hides names from Terminal."""
    out = []
    try:
        for card in json.loads(text)["SPAirPortDataType"]:
            for i in card.get("spairport_airport_interfaces", []):
                seen = i.get("spairport_airport_other_local_wireless_networks", [])
                if cur := i.get("spairport_current_network_information"):
                    seen = [cur, *seen]
                for n in seen:
                    dbm = re.match(r"-?\d+", n.get("spairport_signal_noise", ""))
                    pct = max(0, min(100, 2 * (int(dbm[0]) + 100))) if dbm else 0
                    out.append(AP(n.get("_name", ""), "", pct, str(n.get("spairport_network_channel", ""))))
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return out


def airspace() -> tuple[list[AP], str]:
    """Access points in range, strongest first, and a note when the list is missing or partial."""
    if MAC_OS:
        aps = parse_airport(_out("system_profiler", "-json", "SPAirPortDataType", timeout=40))
        if not aps:
            return [], "could not list them"
        hidden = sum("redacted" in a.ssid for a in aps)
        aps = sorted((a for a in aps if "redacted" not in a.ssid), key=lambda a: -a.signal)
        return aps, f"macOS hid the names of {hidden} networks, so they could not be checked" if hidden else ""
    if not shutil.which("nmcli"):
        return [], "needs NetworkManager (nmcli)"
    if not any(is_wifi(n) for n in os.listdir("/sys/class/net")):
        return [], "no Wi-Fi card"
    # Without permission (over ssh, say) nmcli does not fail, it just lists the network we are on.
    allowed = re.search(r"wifi\.scan\s+yes", _out("nmcli", "general", "permissions"))
    sudo = [] if allowed or os.geteuid() == 0 or not shutil.which("sudo") else ["sudo"] if sys.stdin.isatty() else ["sudo", "-n"]
    if sudo:
        say("  scanning for Wi-Fi networks needs sudo here")
    cmd = [*sudo, "nmcli", "-t", "-f", "SSID,BSSID,SIGNAL,CHAN", "dev", "wifi", "list", "--rescan"]
    _out(*cmd, "yes", timeout=60)
    time.sleep(4)  # results keep arriving after the first answer
    aps = parse_nmcli(_out(*cmd, "yes", timeout=60) or _out(*cmd[len(sudo):], "no"))
    for ap in aps:
        ap.vendor = ap_vendor(ap.bssid)
    note = "" if len(aps) > 1 else "only the current network was listed, so the scan was probably refused" if aps \
        else "Wi-Fi is off or the scan failed"
    return sorted(aps, key=lambda a: -a.signal), note


# ---- Bluetooth -------------------------------------------------------------------------------
@dataclass
class Beacon:
    mac: str
    name: str = ""
    rssi: int | None = None
    companies: list[int] = field(default_factory=list)
    uuids: list[int] = field(default_factory=list)


def parse_btinfo(mac: str, text: str) -> Beacon:
    """`bluetoothctl info <mac>`. Only 16-bit UUIDs are assigned to companies."""
    name = re.search(r"^\s*Name: (.+)$", text, re.M)
    rssi = re.search(r"^\s*RSSI:.*?(-\d+)", text, re.M)
    return Beacon(mac, name[1].strip() if name else "", int(rssi[1]) if rssi else None,
                  [int(x, 16) for x in re.findall(r"ManufacturerData(?:\.| )Key:\s*0x([0-9a-f]+)", text, re.I)],
                  [int(x, 16) for x in re.findall(r"0000([0-9a-f]{4})-0000-1000-8000-00805f9b34fb", text, re.I)])


def judge_beacon(b: Beacon) -> tuple[str, str] | None:
    hits = [h for h in [match_name(b.name) if b.name else None,
                        *(BLE_COMPANY.get(c) for c in b.companies), *(BLE_UUID.get(u) for u in b.uuids)] if h]
    return min(hits, key=lambda h: list(LEVELS).index(h[0])) if hits else None


def bluetooth(seconds: int = 15) -> tuple[list[Beacon], str]:
    """Bluetooth LE devices in range, and a note when there is no list. Listens only."""
    if MAC_OS:
        return [], "not on macOS, use a phone app or a Linux laptop"
    if not shutil.which("bluetoothctl"):
        return [], "no bluetoothctl, install BlueZ"
    if not re.search(r"Powered: yes", _out("bluetoothctl", "show")):
        return [], "off or missing, turn Bluetooth on and run again"
    text = _out("bluetoothctl", "--timeout", str(seconds), "scan", "le", timeout=seconds + 10)
    if re.search(r"failed|not ?supported|not ?ready|error", text, re.I):
        return [], "scan failed, this Bluetooth radio may be too old for Bluetooth LE"
    macs = dict.fromkeys(re.findall(r"^Device ((?:[0-9A-F]{2}:){5}[0-9A-F]{2})", _out("bluetoothctl", "devices"), re.M))
    if not macs:
        return [], "heard nothing, which is unusual. The radio may be blocked or too old for Bluetooth LE"
    return [parse_btinfo(m, _out("bluetoothctl", "info", m)) for m in macs], ""


# ---- run and report --------------------------------------------------------------------------
def say(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


async def find_devices(net: str, local_ip: str, seen=None) -> dict[str, str]:
    """IP to MAC of everything on a directly connected network. Sending any packet makes the
    kernel look the address up (ARP), which devices answer even when they ignore ping. Needs no
    privileges and no ping command. Three rounds, since sleepy Wi-Fi gadgets miss some."""
    ips = [ip for ip in scan.hosts_in(net) if ip != local_ip]
    wanted, found = set(ips), {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setblocking(False)
    try:
        for rnd in range(3):
            for i in range(0, len(ips), 64):
                for ip in ips[i:i + 64]:
                    if ip not in found:
                        try:
                            s.sendto(b"\0", (ip, 9))
                        except OSError:
                            pass
                await asyncio.sleep(0.3)
                found.update({ip: m for ip, m in neighbours().items() if ip in wanted})
            await asyncio.sleep(2)
            found.update({ip: m for ip, m in neighbours().items() if ip in wanted})
            say(f"  round {rnd + 1} of 3: {len(found)} devices")
            if seen:
                seen(found)
    finally:
        s.close()
    return found


async def sweep_network(net: str, local_ip: str, gateway: str, seen=None, checked=None) -> list[Evidence]:
    """seen({ip: mac}) is called as devices turn up, checked(evidence, done, total) as each is examined."""
    say(f"Sweeping {net} ...")
    ev: dict[str, Evidence] = {}
    if local_ip:
        if ipaddress.ip_address(local_ip) in ipaddress.ip_network(net):
            ev[local_ip] = Evidence(scan.Host(local_ip, alive=True), SELF)
        for ip, mac in (await find_devices(net, local_ip, seen)).items():
            ev[ip] = Evidence(scan.Host(ip, True, mac, scan.vendor_for(mac)), GATEWAY if ip == gateway else "")
        say("Asking cameras and sensors to announce themselves ...")
        await discover(ev, local_ip, str(ipaddress.ip_network(net).broadcast_address))
    else:  # not directly connected: ping is all there is
        async for h, _, _ in scan.sweep(net, ports=False):
            if h.alive:
                ev[h.ip] = Evidence(h)
    say(f"Checking {len(ev)} devices for names and video ports ...")
    sem = asyncio.Semaphore(24)

    async def one(e):
        async with sem:
            if not e.host.hostname:
                names = await asyncio.gather(scan._rdns(e.host.ip), scan._mdns(e.host.ip), scan._netbios(e.host.ip))
                e.host.hostname = next((n for n in names if n), "")
            await probe_host(e)
        nonlocal done
        done += 1
        if checked:
            checked(e, done, len(todo))

    done, todo = 0, [e for e in ev.values() if e.role != SELF]
    await asyncio.gather(*map(one, todo))
    return list(ev.values())


def report(evidence: list[Evidence], air: tuple[list[AP], str], bt: tuple[list[Beacon], str], color: bool) -> str:
    tint = {CAMERA: "1;31", SOUND: "1;35", HOUSE: "1;34", LOOK: "1;33", UNKNOWN: "1;36", FINE: "1;32"}
    width = min(shutil.get_terminal_size((80, 24)).columns, 100)
    paint = lambda s, code: f"\033[{code}m{s}\033[0m" if color else s
    wrap = lambda s, ind: textwrap.fill(s, width, initial_indent=ind, subsequent_indent=" " * len(ind))
    clean = lambda s: "".join(c if c.isprintable() else "?" for c in s)  # names come from strangers' devices
    out: list[str] = []
    # a router that answers for every address would otherwise list hundreds of devices that may not exist
    gw = next((e.host.mac for e in evidence if e.role == GATEWAY and e.host.mac), "")
    proxied = [e for e in evidence if gw and not e.role and e.host.mac == gw]
    skip = {e.host.ip for e in proxied if len(proxied) >= 3 and judge(e)[0] in (UNKNOWN, LOOK) and not e.names and not e.ports}
    judged = [(e, *judge(e)) for e in evidence if e.host.ip not in skip]
    for level, title in LEVELS.items():
        rows = sorted((j for j in judged if j[1] == level), key=lambda j: ipaddress.ip_address(j[0].host.ip))
        if not rows:
            continue
        out.append("\n" + paint(f"{title} ({len(rows)})", tint[level]))
        if level == UNKNOWN:
            out.append(wrap("Nothing camera-like found, but nothing says what these are either.", "  "))
        for e, _, why in rows:
            label = e.host.hostname or next(iter(e.names), "") or e.host.vendor or "no name"
            if level in (UNKNOWN, FINE):  # long lists, one line each
                extra = e.role or (e.host.vendor if e.host.vendor != label else "") or e.host.mac
                out.append(wrap(clean(f"{e.host.ip}  {label}  {extra}"), "  "))
                continue
            out.append(wrap(clean(f"{e.host.ip}  {label}  {e.host.mac}"), "  "))
            out += [wrap(clean(w), "    - ") for w in dict.fromkeys(why)]
    aps, note = air
    if aps:
        hits = [(a, w) for a in aps if (w := judge_ap(a))]
        hidden = [a for a in aps if not a.ssid]
        out.append("\n" + paint(f"WI-FI IN RANGE: {len(aps)} access points, {len(hits)} suspicious, {len(hidden)} hidden", "1"))
        out += [wrap(clean(f"{a.ssid or '(hidden)'}  {a.bssid}  signal {a.signal}%: {w}"), "  - ") for a, w in hits]
        out += [wrap(clean(f"(hidden)  {a.bssid}  signal {a.signal}%  {a.vendor}"), "  - ") for a in hidden if not judge_ap(a)]
    if note:
        out.append("\n" + wrap(f"Wi-Fi in range NOT fully checked: {note}.", ""))
    beacons, note = bt
    if note:
        out.append("\n" + wrap(f"Bluetooth NOT checked: {note}.", ""))
    else:
        hits = [(b, h) for b in beacons if (h := judge_beacon(b))]
        hits.sort(key=lambda x: (list(LEVELS).index(x[1][0]), -(x[0].rssi or -999)))
        out.append("\n" + paint(f"BLUETOOTH IN RANGE: {len(beacons)} devices, {len(hits)} recognised", "1"))
        out += [wrap(clean(f"{LEVELS[h[0]]}: {b.name or 'no name'}  {b.mac}"
                           f"{f'  {b.rssi} dBm' if b.rssi is not None else ''}: {h[1]}"), "  - ") for b, h in hits]
    if aps or beacons:
        out.append(wrap("Stronger signal (higher %, or dBm closer to 0) means closer. Your own and the neighbours' gear shows up too.", "  "))
    if skip:
        out.append("\n" + wrap(f"{len(skip)} more addresses were answered by the router itself and are not listed.", ""))
    warn = isolation_warning(evidence)
    if warn:
        out.append("\n" + paint(wrap("WARNING: " + warn + " Cameras could be here and not show up.", ""), "1;33"))
    out.append("\n" + wrap("This is never an all-clear. It cannot see cameras that are on another network, asleep "
                           "(battery Ring and Blink often are), wired to a recorder or saving to a memory card. "
                           "Search by eye and flashlight too.", ""))
    return "\n".join(out).lstrip("\n")


def plan(networks: list[str]) -> list[tuple[str, str, str]]:
    """(network, our address on it, its router) for each network to sweep. ValueError on a bad one."""
    ifaces = interfaces()
    route_if, gateway = default_route()
    gateways = {route_if: gateway}
    jobs = []
    if networks:
        for n in scan.parse_networks(" ".join(networks)):
            own = next(((i, f) for i, f in ifaces if f.ip in ipaddress.ip_network(n)
                        or ipaddress.ip_network(n).subnet_of(f.network)), None)
            jobs.append((n, str(own[1].ip) if own else "", gateways.get(own[0], "") if own else ""))
    else:
        for i, f in pick_networks(ifaces, route_if):
            if clamp(f) != f.network:
                say(f"{f.network} is too big, sweeping only {clamp(f)} around this computer.")
            jobs.append((str(clamp(f)), str(f.ip), gateways.get(i, "")))
    return jobs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cartographer --camera-sweep",
                                 description="Look for cameras and sound sensors on this network and in Wi-Fi range")
    ap.add_argument("--camera-sweep", "--security-sweep", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("networks", nargs="*", help="CIDRs or IPs; default: the Wi-Fi network this computer is on")
    ap.add_argument("--csv", metavar="FILE", help="also save the device list")
    ap.add_argument("--listen", metavar="SECONDS", nargs="?", type=int, const=90,
                    help="Linux, sudo: hear devices on every Wi-Fi in range without joining any (default 90 s, disconnects Wi-Fi meanwhile)")
    ap.add_argument("--find", metavar="ADDRESS", help="Linux, sudo: live signal meter for one device from --listen")
    a = ap.parse_args(argv)
    if a.find and not re.fullmatch(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", a.find):
        ap.error("--find needs a hardware address like 12:34:56:78:9a:bc")
    if a.listen is not None and a.listen < 10:
        ap.error("--listen needs at least 10 seconds")
    if a.listen or a.find:
        if MAC_OS:
            ap.error("listening works on Linux only")
        from . import listen
        return listen.main(a.listen or 90, a.find or "")

    try:
        jobs = plan(a.networks)
    except ValueError as err:
        ap.error(str(err))
    from . import stamp   # it uses this module, so not at the top
    taken = stamp.take([net for net, _, _ in jobs])
    if not scan.vendor_for("001132000000"):  # Synology, only in the full IEEE list
        say("Full manufacturer list not found (Debian/Ubuntu: ieee-data, Arch: hwdata). Using the built-in camera list.")
    if not jobs:
        say("Not connected to a network, checking what is in radio range.")

    start = time.monotonic()
    try:
        async def everything():
            return [e for j in jobs for e in await sweep_network(*j)]
        evidence = asyncio.run(everything())
        say("Listing Wi-Fi networks in range ...")
        air = airspace()
        say("Listening for Bluetooth devices ...")
        bt = bluetooth()
    except KeyboardInterrupt:
        say("stopped")
        return 130
    say(f"Done in {time.monotonic() - start:.0f}s.\n")
    print(report(evidence, air, bt, sys.stdout.isatty() and "NO_COLOR" not in os.environ))
    if a.csv:
        with Path(a.csv).open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Verdict", "IP", "Hostname", "MAC", "Manufacturer", "Reasons", *stamp.COLUMNS])
            for e in evidence:
                level, why = judge(e)
                w.writerow([LEVELS[level], e.host.ip, e.host.hostname, e.host.mac, e.host.vendor, "; ".join(why), *taken.row()])
        say(f"Saved {a.csv}")
    if not jobs and not MAC_OS and any(is_wifi(n) for n in os.listdir("/sys/class/net")):
        from . import listen   # offline there is no connection to lose, so go straight on
        say("\nNo connection, so listening to all Wi-Fi in range instead.")
        return listen.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
