import struct
import unittest
from unittest import mock

from cartographer import listen, scan

AP, STA, OWN = "02:aa:00:00:00:01", "02:bb:00:00:00:02", "02:cc:00:00:00:03"
raw = lambda m: bytes.fromhex(m.replace(":", ""))


def frame(ftype, sub, flags, a1, a2, a3=AP, body=b"", sig=-40, bad=False):
    # radiotap with TSFT, flags, rate, channel, signal and a second (extended) present word
    rt = struct.pack("<II4xQBBHHb", 0x2F | 1 << 31, 0, 1, 0x40 if bad else 0, 2, 2412, 0, sig)
    return struct.pack("<BBH", 0, 0, 4 + len(rt)) + rt + bytes([ftype << 2 | sub << 4, flags]) + b"\0\0" + raw(a1) + raw(a2) + raw(a3) + b"\0\0" + body


class Frames(unittest.TestCase):
    def test_kinds(self):
        up = listen.parse_frame(frame(2, 8, 1, AP, STA))
        self.assertEqual((up.kind, up.station, up.bssid, up.signal, up.uplink), ("data", STA, AP, -40, True))
        down = listen.parse_frame(frame(2, 8, 2, STA, AP))
        self.assertEqual((down.station, down.bssid, down.uplink), (STA, AP, False))
        b = listen.parse_frame(frame(0, 8, 0, "ff:ff:ff:ff:ff:ff", AP, AP, b"\0" * 12 + b"\0\4Ring\1\1\x82"))
        self.assertEqual((b.kind, b.bssid, b.ssid), ("beacon", AP, "Ring"))
        self.assertEqual(listen.parse_frame(frame(0, 8, 0, "ff:ff:ff:ff:ff:ff", AP, AP, b"\0" * 12 + b"\0\3\0\0\0")).ssid, "")

    def test_ignored(self):
        for f in (frame(2, 8, 1, AP, STA, bad=True), frame(2, 8, 2, "ff:ff:ff:ff:ff:ff", AP), frame(2, 8, 3, AP, STA), frame(1, 13, 0, AP, STA)):
            self.assertIsNone(listen.parse_frame(f))
        good = frame(0, 8, 0, AP, AP, AP, b"\0" * 12 + b"\0\4Ring")
        for cut in range(len(good)):
            listen.parse_frame(good[:cut])  # must not raise

    def test_channels(self):
        text = "\t\t\t* 2412.0 MHz [1] (20.0 dBm)\n\t\t\t* 2484 MHz [14] (disabled)\n\t\t\t* 5260 MHz [52] (20.0 dBm) (no IR, radar detection)\n"
        self.assertEqual(listen.parse_channels(text), {1: 2412, 52: 5260})


class Survey(unittest.TestCase):
    def log(self, up, down, visits):
        log = listen.Log({OWN})
        log.add(listen.Frame("beacon", "", AP, -30, ssid="Host private"), 200, 6, 0)
        for v in range(visits):
            log.add(listen.Frame("data", STA, AP, -45, True), up, 6, v)
            log.add(listen.Frame("data", STA, AP, -30, False), down, 6, v)
        return log

    def test_stream(self):
        for want, args in ((True, (40000, 500, 5)), (False, (40000, 500, 2)), (False, (40000, 90000, 5)), (False, (300, 0, 9))):
            log = self.log(*args)
            with self.subTest(args):
                self.assertEqual(bool(log.streaming(log.stations[STA])), want)

    def test_report(self):
        with mock.patch.object(scan, "vendor_for", return_value="Ring LLC"):
            text = listen.report(self.log(100, 100, 1))
        self.assertIn("\nLIKELY CAMERA: " + STA + "  -45 dBm, channel 6, on Host private", text)
        self.assertIn("Never an all-clear", text)

    def test_own_and_access_points_are_not_devices(self):
        log = self.log(1, 1, 1)
        log.add(listen.Frame("data", OWN, AP, -1, True), 100, 6, 1)
        log.add(listen.Frame("control", AP, STA, -30, True), 20, 6, 1)  # RTS from the access point
        self.assertEqual(list(log.stations), [STA])
        self.assertEqual(log.stations[STA].best, -45)


if __name__ == "__main__":
    unittest.main()
