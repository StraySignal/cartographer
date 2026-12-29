import ipaddress
import time
import unittest
from unittest import mock

from cartographer import stamp, sweep

IFACES = [("eth0", ipaddress.IPv4Interface("10.0.0.9/24")), ("wlan0", ipaddress.IPv4Interface("10.1.0.9/24")),
          ("tun0", ipaddress.IPv4Interface("10.8.0.2/32"))]
MACS = {"eth0": "02:cc:00:00:00:01", "wlan0": "02:cc:00:00:00:02"}


class Take(unittest.TestCase):
    def take(self, nets, ifaces=IFACES, route=("eth0", "10.0.0.1")):
        with mock.patch.object(sweep, "interfaces", lambda: ifaces), mock.patch.object(sweep, "default_route", lambda: route), \
             mock.patch.object(sweep, "is_wifi", lambda n: n == "wlan0"), mock.patch.object(stamp, "own_mac", lambda n: MACS.get(n, "")), \
             mock.patch.object(stamp.socket, "gethostname", lambda: "field-laptop.example"):
            s = stamp.take(nets)
        self.assertEqual(s.host, "field-laptop")
        self.assertAlmostEqual(s.when, time.time(), delta=5)
        return s.ip, s.mac

    def test_address_on_the_scanned_network(self):
        self.assertEqual(self.take(["10.0.0.0/24"]), ("10.0.0.9", MACS["eth0"]))
        self.assertEqual(self.take(["10.1.0.0/24", "10.0.0.0/24"]), ("10.1.0.9", MACS["wlan0"]))
        self.assertEqual(self.take(["10.1.0.77/32"]), ("10.1.0.9", MACS["wlan0"]))
        self.assertEqual(self.take(["10.8.0.0/24"]), ("10.8.0.2", ""))

    def test_elsewhere_and_offline(self):
        self.assertEqual(self.take(["172.16.5.0/24"]), ("10.0.0.9", MACS["eth0"]))
        self.assertEqual(self.take([]), ("10.1.0.9", MACS["wlan0"]))      # the sweep's own pick: Wi-Fi first
        self.assertEqual(self.take([], [], ("", "")), ("", ""))
        self.assertEqual(self.take(["172.16.5.0/24"], [], ("", "")), ("", ""))


class Words(unittest.TestCase):
    def test_who_and_when_go_last(self):
        s = stamp.Stamp("field-laptop", "10.0.0.9", MACS["eth0"], 1.8e9)
        for width in range(100):
            text = s.text(width)
            self.assertLessEqual(len(text), width)
            if width >= 33:
                self.assertIn("field-laptop", text)
                self.assertRegex(text, r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual(s.text(99).split("  ")[:3], ["field-laptop", "10.0.0.9", MACS["eth0"]])
        self.assertIn("offline", stamp.Stamp("x", "", "", 1.8e9).text(99))
        self.assertIn("no MAC", stamp.Stamp("x", "10.8.0.2", "", 1.8e9).text(99))


if __name__ == "__main__":
    unittest.main()
