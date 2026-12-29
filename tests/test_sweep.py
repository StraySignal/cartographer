"""Run with: python3 -m unittest"""
import asyncio
import ipaddress
import socket
import struct
import unittest
from unittest import mock

from cartographer import scan, sweep
from cartographer.sweep import CAMERA, FINE, GATEWAY, HOUSE, LOOK, SELF, SOUND, UNKNOWN, Evidence


def ev(vendor="", hostname="", ip="10.0.0.5", mac="aa:bb:cc:00:00:01", **kw):
    return Evidence(scan.Host(ip, True, mac, vendor, hostname), **kw)


def level(*a, **kw):
    return sweep.judge(ev(*a, **kw))[0]


class Verdicts(unittest.TestCase):
    def test_levels(self):
        for want, e in [
            (CAMERA, ev("Ring LLC")), (CAMERA, ev(hostname="Ring-a1b2c3")), (CAMERA, ev(hostname="RingDoorbell-1f")),
            (CAMERA, ev("Texas Instruments", "Ring-0a1b2c.lan")), (CAMERA, ev("Apple, Inc.", rtsp=[554])),
            (LOOK, ev("Ring LLC", "ChimePro-2c")), (CAMERA, ev(onvif="yes")), (CAMERA, ev(p2p=True)), (CAMERA, ev(hap="17")), (CAMERA, ev(names=["DNVRS-Webs"])),
            (CAMERA, ev("TP-Link Systems Inc", "Tapo_C200")), (CAMERA, ev(hostname="IPCAM")),
            (SOUND, ev("Espressif Inc.", "minut-m3")), (SOUND, ev(hostname="NoiseAware-22")),
            (SOUND, ev("Amazon Technologies Inc.", "echo-dot")), (SOUND, ev(names=["Google Home Mini"])),
            (HOUSE, ev(hostname="August-lock")), (HOUSE, ev(hap="10")), (HOUSE, ev(hostname="hue-bridge")), (LOOK, ev(hap="2")),
            (CAMERA, ev(names=["Frigate"])), (CAMERA, ev(names=["Hipcam RealServer/V1.0"])),
            (LOOK, ev("Espressif Inc.")), (LOOK, ev("Tuya Smart Inc.")), (LOOK, ev("Ubiquiti Inc")),
            (LOOK, ev("Amazon Technologies Inc.")), (LOOK, ev("Synology", ports=[8000])),
            (UNKNOWN, ev()), (UNKNOWN, ev("(private MAC)")), (UNKNOWN, ev("Nestle Purina PetCare")),
            (UNKNOWN, ev("Zhejiang Tmall Technology Co., Ltd.")),
            (FINE, ev("Apple, Inc.")), (FINE, ev("TP-LINK TECHNOLOGIES CO.,LTD.", role=GATEWAY)), (FINE, ev(role=SELF)),
        ]:
            with self.subTest(vendor=e.host.vendor, name=e.host.hostname):
                self.assertEqual(sweep.judge(e)[0], want)
                self.assertTrue(sweep.judge(e)[1])

    def test_ordinary_names_do_not_match(self):
        for n in ("string-lights", "Spring", "camelot", "Camerons-iPhone", "monitoring", "minutes", "scam", "earring", "nginx", "Cams-iPhone", "Cam's iPhone", "Cam’s iPad"):
            with self.subTest(n):
                self.assertIsNone(sweep.match_name(n))

    def test_isolation(self):
        gw, me = ev(role=GATEWAY, mac="02:00:00:00:00:01"), ev(role=SELF, mac="")
        self.assertIn("Only the router", sweep.isolation_warning([gw, me]))
        self.assertIn("answering for", sweep.isolation_warning([gw, me] + [ev(mac=gw.host.mac) for _ in range(3)]))
        self.assertEqual(sweep.isolation_warning([gw, me, ev()]), "")

    def test_report_never_all_clear_and_strips_escapes(self):
        text = sweep.report([ev(hostname="evil\x1b[2Jcam")], ([], ""), ([], "off"), False)
        self.assertIn("never an all-clear", text)
        self.assertNotIn("\x1b", text)


class Networks(unittest.TestCase):
    def test_prefers_wifi_and_skips_vpn(self):
        w, t, e = [(n, ipaddress.IPv4Interface(a)) for n, a in
                   (("wlan0", "192.168.1.5/24"), ("tailscale0", "100.64.0.2/32"), ("eth0", "10.0.0.2/24"))]
        self.assertEqual(sweep.pick_networks([w, t, e], "eth0", lambda n: n == "wlan0"), [w])
        self.assertEqual(sweep.pick_networks([t, e], "eth0", lambda n: False), [e])

    def test_clamp(self):
        self.assertEqual(str(sweep.clamp(ipaddress.IPv4Interface("10.1.2.3/16"))), "10.1.0.0/20")
        self.assertEqual(str(sweep.clamp(ipaddress.IPv4Interface("10.1.2.3/24"))), "10.1.2.0/24")


class Parsers(unittest.TestCase):
    def test_nmcli(self):
        a, b = sweep.parse_nmcli("My\\:Net:AA\\:BB\\:CC\\:00\\:11\\:22:80:6\n:AA\\:BB\\:CC\\:00\\:11\\:23:40:11\n")
        self.assertEqual((a.ssid, a.bssid, a.signal, a.channel), ("My:Net", "aa:bb:cc:00:11:22", 80, "6"))
        self.assertEqual(b.ssid, "")

    def test_neighbours(self):
        linux = "10.0.0.1 dev eth0 lladdr 02:11:22:33:44:55 REACHABLE\n10.0.0.9 dev eth0 FAILED\n"
        mac = "? (10.0.0.1) at 2:11:22:3:44:55 on en0 ifscope [ethernet]\n? (10.0.0.9) at (incomplete) on en0\n? (224.0.0.251) at 1:0:5e:0:0:fb on en0\n"
        self.assertEqual(sweep.parse_neighbours(linux), {"10.0.0.1": "02:11:22:33:44:55"})
        self.assertEqual(sweep.parse_neighbours(mac), {"10.0.0.1": "02:11:22:03:44:55"})

    def test_ifconfig(self):
        text = ("lo0: flags=8049<UP> mtu 16384\n\tinet 127.0.0.1 netmask 0xff000000\n"
                "en0: flags=8863<UP> mtu 1500\n\tinet 192.168.1.7 netmask 0xffffff00 broadcast 192.168.1.255\n")
        self.assertEqual(sweep.parse_ifconfig(text), [("en0", ipaddress.IPv4Interface("192.168.1.7/24"))])

    def test_airport(self):
        text = """{"SPAirPortDataType": [{"spairport_airport_interfaces": [{"spairport_airport_other_local_wireless_networks":
            [{"_name": "Ring-1a2b3c", "spairport_signal_noise": "-60 dBm / -90 dBm", "spairport_network_channel": "6"}]}]}]}"""
        self.assertEqual([(a.ssid, a.signal) for a in sweep.parse_airport(text)], [("Ring-1a2b3c", 80)])
        self.assertEqual(sweep.parse_airport("nope"), [])

    def test_bluetooth(self):
        text = ("Device C0:00:00:00:00:01 (random)\n\tName: Point\n\tUUID: August Home Inc (0000fe24-0000-1000-8000-00805f9b34fb)\n"
                "\tManufacturerData.Key: 0x07e5 (2021)\n\tRSSI: 0xffffffc4 (-60)\n")
        b = sweep.parse_btinfo("C0:00:00:00:00:01", text)
        self.assertEqual((b.name, b.rssi, b.companies, b.uuids), ("Point", -60, [0x07E5], [0xFE24]))
        self.assertEqual(sweep.judge_beacon(b)[0], SOUND)
        self.assertIsNone(sweep.judge_beacon(sweep.Beacon("x", "Someones AirPods", None, [0x4C])))

    def test_refused_wifi_scan_is_reported(self):
        def run(rows):
            with mock.patch.multiple(sweep, MAC_OS=False, is_wifi=lambda n: True, _out=lambda *c, **k: rows), \
                 mock.patch.object(sweep.shutil, "which", return_value="x"), mock.patch.object(sweep.time, "sleep"):
                return sweep.airspace()
        row = "Net:AA\\:BB\\:CC\\:00\\:11\\:2%d:80:6\n"
        self.assertIn("refused", run(row % 1)[1])
        self.assertEqual(run(row % 1 + row % 2)[1], "")
        self.assertIn("off", run("")[1])

    def test_bluetooth_never_silently_empty(self):
        def run(scan_text, devices=""):
            answers = {"show": "Powered: yes", "--timeout": scan_text, "devices": devices, "info": "\tName: x\n"}
            with mock.patch.object(sweep, "MAC_OS", False), mock.patch.object(sweep.shutil, "which", return_value="x"), \
                 mock.patch.object(sweep, "_out", lambda *c, **k: answers[c[1]]):
                return sweep.bluetooth()
        for bad in ("Failed to start discovery", "failed", "org.bluez.Error.NotSupported", "org.bluez.Error.NotReady"):
            self.assertIn("too old", run(bad)[1])
        self.assertIn("nothing", run("Discovery started")[1])
        self.assertEqual(run("Discovery started", "Device C0:00:00:00:00:01 x\n")[1], "")

    def test_proxy_answers_are_collapsed(self):
        gw = ev(role=GATEWAY, ip="10.0.0.1", mac="02:00:00:00:00:01")
        fakes = [ev(ip=f"10.0.0.{i}", mac=gw.host.mac) for i in range(10, 60)]
        text = sweep.report([gw, *fakes], ([], ""), ([], "off"), False)
        self.assertIn("WARNING", text)
        self.assertNotIn("10.0.0.33", text)

    def test_airspace_verdict(self):
        self.assertIn("Ring", sweep.judge_ap(sweep.AP("Ring Setup 4f", "", 50, "6")))
        self.assertTrue(sweep.judge_ap(sweep.AP("", "", 50, "6", "Espressif Inc.")))
        self.assertEqual(sweep.judge_ap(sweep.AP("TELUS1234", "", 50, "6", "Ubiquiti Inc")), "")

    def test_bundled_vendors(self):
        with mock.patch.object(scan, "OUI_FILES", ()), mock.patch.dict(scan._oui, clear=True):
            names = {scan.vendor_for(line[:8].replace("-", ":") + ":00:00:00")
                     for line in scan.OUI_BUNDLED.read_text().splitlines()[1:]}
        self.assertIn("Ring LLC", names)
        self.assertIn("Reolink Innovation Limited", names)

    def test_onvif(self):
        cam = b"<ProbeMatches><Types>dn:NetworkVideoTransmitter</Types><Scopes>onvif://www.onvif.org/name/ACME%20Cam onvif://www.onvif.org/hardware/X1</Scopes>"
        self.assertEqual(sweep.parse_onvif(cam), "ACME Cam X1")
        self.assertEqual(sweep.parse_onvif(b"<ProbeMatches><Types>wsdp:Device pub:Computer</Types>"), "")

    def test_mdns(self):
        def lab(n):
            return b"".join(bytes([len(p)]) + p.encode() for p in n.split(".")) + b"\0"
        inst, txt = lab("Front._hap._tcp.local"), b"\x05ci=18\x07md=Door"
        pkt = struct.pack(">6H", 0, 0x8400, 0, 2, 0, 0)
        pkt += lab("_hap._tcp.local") + struct.pack(">HHIH", 12, 1, 9, len(inst)) + inst
        pkt += inst + struct.pack(">HHIH", 16, 1, 9, len(txt)) + txt
        e = ev()
        sweep.apply_mdns(e, pkt)
        self.assertEqual((e.hap, e.names), ("18", ["Front", "Door"]))
        self.assertEqual(sweep.judge(e)[0], CAMERA)
        for cut in range(len(pkt)):
            sweep.parse_mdns(pkt[:cut])  # must not raise
        self.assertEqual(sweep.parse_mdns(struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0) + b"\xc0\x0c" * 8), [])


class Reply(asyncio.DatagramProtocol):
    def __init__(self, answer): self.answer = answer
    def connection_made(self, t): self.t = t
    def datagram_received(self, data, addr):
        if (r := self.answer(data)): self.t.sendto(r, addr)


class Live(unittest.IsolatedAsyncioTestCase):
    """Fake devices on loopback addresses."""

    async def test_rtsp(self):
        seen = []

        async def cam(r, w):
            seen.append(await r.read(500))
            w.write(b"RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\n\r\n")
            await w.drain()
            w.close()

        async def mute(r, w):
            await r.read(500)
            w.close()
        a, b = await asyncio.start_server(cam, "127.0.0.1", 0), await asyncio.start_server(mute, "127.0.0.1", 0)
        pa, pb = (s.sockets[0].getsockname()[1] for s in (a, b))
        self.assertIs(await sweep.rtsp_probe("127.0.0.1", pa), True)
        self.assertIs(await sweep.rtsp_probe("127.0.0.1", pb), False)
        a.close(), b.close()
        self.assertIsNone(await sweep.rtsp_probe("127.0.0.1", 1))
        self.assertTrue(seen[0].startswith(b"OPTIONS "))
        self.assertNotIn(b"Authorization", seen[0])

    async def test_discovery(self):
        loop = asyncio.get_running_loop()
        t1, _ = await loop.create_datagram_endpoint(lambda: Reply(
            lambda d: b"<ProbeMatches><Types>dn:NetworkVideoTransmitter</Types>" if b"Probe" in d else None), ("127.0.0.2", 3702))
        t2, _ = await loop.create_datagram_endpoint(lambda: Reply(
            lambda d: b"\xf1\x41\x00\x04abcd" if d == b"\xf1\x30\0\0" else None), ("127.0.0.3", 32108))
        evidence = {ip: ev(ip=ip) for ip in ("127.0.0.2", "127.0.0.3", "127.0.0.4")}
        await sweep.discover(evidence, "127.0.0.1", "127.255.255.255")
        t1.close(), t2.close()
        self.assertEqual([sweep.judge(e)[0] for e in evidence.values()], [CAMERA, CAMERA, UNKNOWN])


if __name__ == "__main__":
    unittest.main()
