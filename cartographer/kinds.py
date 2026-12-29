"""A guess at what a device is, from its name, its maker and the ports it has open."""
from __future__ import annotations

import re

from . import scan, sweep

CAMERA, NETWORK, SERVER, COMPUTER, PHONE, MEDIA, SMART, PRINTER, OTHER = KINDS = (
    "CAMERA", "NETWORK", "SERVER", "COMPUTER", "PHONE", "MEDIA", "SMART", "PRINTER", "UNKNOWN")

_NAMES = [
    (PRINTER, r"printer|laserjet|officejet|envy|\b(epson|brother|canon)|\bbrw?n?[0-9a-f]{12}\b"),
    (MEDIA, r"\b(smart)?tv\b|apple-?tv|roku|chromecast|sonos|speaker|playstation|\bps[45]\b|xbox|nintendo|steam-?deck|shield"),
    (NETWORK, r"\b(router|gateway|firewall|(core|poe|network)[-_ ]?switch|switch[-_ ]?\d*|ap|access[-_ ]?point|modem)\b|"
              r"unifi|openwrt|pfsense|opnsense|mikrotik|fritz\.?box"),
    (PHONE, r"iphone|ipad|android|\bpixel[-_ ]|galaxy[-_ ]|\b(phone|tablet)\b"),
    (SERVER, r"\b(nas|server|srv|proxmox|pve|esxi|truenas|docker|vm|raspberrypi)\b|synology|diskstation|qnap"),
    (COMPUTER, r"laptop|desktop|macbook|imac|mac-?mini|thinkpad|workstation|\bpc\b|-pc\b"),
]
_MAKERS = [
    (PRINTER, r"brother industries|seiko epson|canon|kyocera|lexmark|xerox|ricoh|zebra tech"),
    (NETWORK, r"ubiquiti|cisco|juniper|aruba|mikrotik|routerboard|netgear|zyxel|ruckus|eero|fortinet|arris|sagemcom|technicolor"),
    (SERVER, r"proxmox|synology|qnap|vmware|super micro|ixsystems"),
    (MEDIA, r"sonos|roku|nintendo|sony interactive|valve|lg electronics|vizio|bose|denon"),
    (SMART, r"espressif|tuya|ecobee|signify|philips lighting|shelly|allterco|lumi united|woan tech|nest labs|belkin|lifx"),
    (COMPUTER, r"intel corporate|dell|lenovo|asustek|micro-star|giga-byte|asrock|framework computer|wistron|compal|quanta"),
]


def guess(h: scan.Host) -> tuple[str, str]:
    """(kind, why). Always a guess: the screen has to word it as likely."""
    hit = sweep.match_name(h.hostname) if h.hostname else None
    if hit and hit[0] == sweep.CAMERA:
        return CAMERA, "its name"
    if sweep.CAMERA_VENDORS.match(h.vendor):
        return CAMERA, "its maker"
    for kind, words in _NAMES:
        if h.hostname and re.search(words, h.hostname, re.I):
            return kind, "its name"
    if hit and hit[0] in (sweep.HOUSE, sweep.SOUND):
        return SMART, "its name"
    for kind, words in _MAKERS:
        if re.match(words, h.vendor, re.I):
            return kind, "its maker"
    has = set(h.ports)

    def ports(*which: int) -> str:
        return "/".join(scan.PORTS[p] for p in which if p in has) + " open"

    if 5060 in has:
        return PHONE, ports(5060)
    if has & {135, 3389}:
        return COMPUTER, ports(135, 3389)
    if 53 in has:
        return NETWORK, ports(53)
    if has & {22, 139, 445}:
        return SERVER, ports(22, 139, 445)
    if h.vendor == "(private MAC)" and not has:
        return PHONE, "it hides its real MAC"
    return OTHER, ""
