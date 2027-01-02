import base64
import hashlib
import http.client
import json
import math
import os
import shutil
import ssl
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from cartographer import homing, link, phone


class Turning(unittest.TestCase):
    def turn(self, source, hole=(), late=0.0, speed=15, drop=14):
        """One turn with a device at `source` degrees; the body takes `drop` dB off from behind. Same as the app's test."""
        track, t = homing.AngleTrack(), homing.Turn(100)
        pending, answer, now = [], None, 100.0
        while now < 100 + 400 / speed + 5 and answer is None:
            at = (now - 100) * speed
            if at <= 400 and not any(a <= at < b for a, b in hole):
                pending.append((now, (at + 350) % 360))            # starts just before north, so it crosses it
            while pending and pending[0][0] <= now - late:
                track.add(*pending.pop(0))
            if round((now - 100) * 30) % 6 == 0:
                t.heard(now, round(-50 - drop * (1 - math.cos(math.radians(at - source))) / 2))
            answer = t.answer(track, now)
            now += 1 / 30
        return answer

    def test_finds_the_side(self):
        for source, side in ((0, "AHEAD"), (90, "RIGHT"), (180, "BEHIND"), (270, "LEFT"), (315, "AHEAD LEFT")):
            word, angle = self.turn(source)
            self.assertEqual(word, side)
            self.assertLess(abs(math.remainder(math.degrees(angle) - source, 360)), 15)

    def test_late_angles_are_waited_for(self):
        self.assertEqual(self.turn(90, late=2.0)[0], "RIGHT")

    def test_no_guess_without_angles(self):
        self.assertEqual(self.turn(90, hole=[(20, 110), (150, 240)])[0], "CAN'T TELL")

    def test_same_all_round(self):
        self.assertEqual(self.turn(90, drop=2)[0], "NOT CLEAR")

    def test_nothing_heard(self):
        track, t = homing.AngleTrack(), homing.Turn(0)
        for i in range(400):
            track.add(i / 10, i)
        self.assertEqual(t.answer(track, 50), ("TOO QUIET", None))

    def test_junk(self):
        track = homing.AngleTrack()
        for t, a in ((1, math.nan), (math.inf, 3), (2, 10), (1, 50), (2.1, 20)):
            track.add(t, a)
        self.assertEqual(track.turns, [10, 20])
        self.assertIsNone(track.turned(5))


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class DeskTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.keys = phone.Keys(Path(cls.folder.name, "keys"))

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def setUp(self):
        self.orders, self.angles = [], []
        self.desk = phone.Desk("LAPTOP", self.orders.append, self.angles.extend, self.keys, greet=lambda: [{"k": "state", "running": False}])
        self.desk.listen("127.0.0.1", 0)
        self.addCleanup(self.desk.close)

    def ask(self, path, body=None, token=""):
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        c = http.client.HTTPSConnection("127.0.0.1", self.desk.port, context=ctx, timeout=5)
        self.addCleanup(c.close)
        c.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), {"Authorization": f"Bearer {token}"} if token else {})
        self.seen = c.sock.getpeercert(True) if c.sock else self.seen
        r = c.getresponse()
        return r if path == "/live" else (r.status, json.loads(r.read()))

    def hello(self, name="one", key=None):
        return self.ask("/hello", {"key": key or self.desk.key, "phone": name, "name": "iPhone"})

    def link(self):
        self.hello()
        self.assertTrue(self.desk.allow())
        return self.hello()[1]["token"]

    def test_the_code_names_the_right_certificate(self):
        code = urlparse(self.desk.code("bt", ["10.0.0.2", "laptop.local"]))
        q = {k: v[0] for k, v in parse_qs(code.query).items()}
        self.assertEqual((code.scheme, code.netloc, q["by"], q["at"]), ("cartographer", "link", "bt", "10.0.0.2,laptop.local"))
        self.hello()
        self.assertEqual(q["pin"], base64.urlsafe_b64encode(hashlib.sha256(self.seen).digest()[:16]).decode().rstrip("="))

    def test_only_y_lets_a_phone_in(self):
        status, first = self.hello()
        self.assertEqual((status, set(first)), (200, {"number", "laptop"}))
        self.assertRegex(first["number"], r"^\d{4}$")
        self.assertEqual(self.hello()[1], first)                   # asks again and again, same number
        self.assertEqual(self.desk.waiting()["number"], first["number"])
        self.assertTrue(self.desk.allow())
        token = self.hello()[1]["token"]
        self.assertEqual(self.ask("/time", token=token)[0], 200)
        self.assertNotIn(token, self.keys.list.read_text())        # only its hash is kept
        self.assertEqual(self.keys.list.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.keys.key.stat().st_mode & 0o777, 0o600)

    def test_a_code_works_for_one_phone_and_not_for_ever(self):
        self.assertEqual(self.hello(key="guess")[0], 403)
        self.hello("mine")
        self.assertEqual(self.hello("somebody else")[0], 403)
        self.desk.new_code()
        self.desk.until = time.monotonic() - 1
        self.assertEqual(self.hello("late")[0], 403)
        self.assertFalse(self.desk.allow())

    def test_strangers_get_nothing(self):
        for path, body in (("/time", None), ("/live", None), ("/motion", [[1, 2]]), ("/do", {"do": "sweep"})):
            for token in ("", "wrong"):
                r = self.ask(path, body, token)
                self.assertEqual(r[0] if isinstance(r, tuple) else r.status, 401)
        self.assertEqual((self.orders, self.angles), ([], []))

    def test_orders_and_angles(self):
        token, now = self.link(), time.time()
        self.assertEqual(self.ask("/do", {"do": "home", "key": "x"}, token)[0], 200)
        self.assertEqual(self.ask("/do", {"do": "format"}, token)[0], 404)
        self.assertEqual(self.ask("/do", [], token)[0], 400)
        self.assertEqual(self.ask("/motion", [[now, 10.5], [now - 900, 3]], token)[0], 200)
        self.assertEqual((self.orders, self.angles), ([{"do": "home", "key": "x"}], [(now, 10.5)]))

    def test_live_speaks_even_when_nothing_happens(self):
        r = self.ask("/live", token=self.link())

        def message():
            while not (line := r.readline().strip()):
                pass
            return json.loads(line[5:])
        self.assertEqual(message()["k"], "state")
        began = time.monotonic()
        self.assertEqual(message()["k"], "beat")
        self.assertLess(time.monotonic() - began, 2)
        self.assertEqual(self.desk.linked, 1)
        for i in range(3):
            self.desk.tell("state", n=i)
        self.desk.tell("meter", r=[[1, -50]])
        got = [message() for _ in range(2)]
        while got[-1]["k"] != "meter":
            got.append(message())
        self.assertEqual([m["n"] for m in got if m["k"] == "state"][-1], 2)

    def test_a_new_certificate_forgets_every_phone(self):
        with tempfile.TemporaryDirectory() as d:
            keys = phone.Keys(Path(d))
            token, pin = keys.add("a", "A"), keys.pin()
            self.assertEqual(keys.knows(token), "a")
            keys.renew()
            self.assertIsNone(keys.knows(token))
            self.assertNotEqual(keys.pin(), pin)


class Radio(unittest.TestCase):
    """The root part, with every command written down instead of run."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        d = Path(self.dir.name)
        self.ran, self.answers, self.events = [], {}, []

        def out(*cmd, timeout=0):
            self.ran.append(" ".join(cmd))
            return next((v for k, v in self.answers.items() if " ".join(cmd).startswith(k)), "")

        for name, value in (("RUN", d), ("STATE", d / "state.json"), ("PROFILE", d / "nm" / "x.nmconnection"), ("KEPT", d / "network.json"),
                            ("PAIRED", d / "bt"), ("out", out), ("must", lambda *c, timeout=0: out(*c) and None)):
            p = mock.patch.object(link, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(link.shutil, "which", lambda x: "/bin/" + x)
        p.start()
        self.addCleanup(p.stop)
        guard = mock.patch.object(link.subprocess, "Popen", side_effect=lambda *a, **k: mock.Mock(poll=lambda: None))
        self.popen = guard.start()
        self.addCleanup(guard.stop)

    def paired(self, folder, mac, name, hotspot=True, key=True):
        f = folder / "02:00:00:00:00:99" / mac / "info"
        f.parent.mkdir(parents=True)
        f.write_text(f"[General]\nName={name}\nServices={link.HOTSPOT if hotspot else '0000110a-0000-1000-8000-00805f9b34fb'};\n" + ("[LinkKey]\nKey=SECRET\n" if key else ""))

    def test_only_paired_phones_with_a_hotspot(self):
        d = Path(self.dir.name, "bt")
        self.paired(d, "02:00:00:00:00:01", "Phone")
        self.paired(d, "02:00:00:00:00:02", "Speaker", hotspot=False)
        self.paired(d, "02:00:00:00:00:03", "Forgotten", key=False)
        self.assertEqual(link.paired_phones(d), [("02:00:00:00:00:01", "Phone")])

    def test_bluetooth_up_and_everything_back(self):
        self.answers = {"rfkill list": "Soft blocked: yes", "nmcli -g IP4.ADDRESS": "172.20.10.7/28\n",
                        "ip -4 -o addr": "2: enxabc inet 172.20.10.7/28 brd x", "nmcli -t -f NAME,STATE": f"{link.CON}:activated\n"}
        with mock.patch.object(link, "paired_phones", lambda *_: [("02:00:00:00:00:01", "Phone")]), mock.patch.object(link.time, "sleep"):
            l = link.Link(lambda **e: self.events.append(e))
            l.start("bt")
            end = time.monotonic() + 5
            while not any(e.get("state") == "up" for e in self.events) and time.monotonic() < end:
                pass
            up = next(e for e in self.events if e["state"] == "up")
            self.assertEqual((up["by"], up["address"]), ("bt", "172.20.10.7"))
            opened = [c for c in self.ran if c.startswith("iptables -I")]
            self.assertTrue(opened and all("-i enxabc" in c for c in opened))
            self.assertIn("rfkill unblock bluetooth", self.ran)
            self.assertIn("--link-watchdog", self.popen.call_args.args[0])
            l.stop()
        self.assertEqual([c.replace("-D", "-I") for c in self.ran if c.startswith("iptables -D")], opened)
        self.assertEqual(self.ran[-1], "rfkill block bluetooth")
        self.assertFalse(link.STATE.exists() or link.PROFILE.exists())
        self.assertTrue(link.restore())                            # twice does no harm

    def test_bluetooth_that_was_on_stays_on(self):
        link.save(link.STATE, {"by": "bt", "bt_blocked": False, "holes": []})
        link.restore()
        self.assertFalse(any("rfkill" in c or "power off" in c for c in self.ran))

    def test_wifi_keeps_trying_until_it_is_back(self):
        old = {"by": "wifi", "iface": "wlan0", "uuid": "U-1", "holes": []}
        link.save(link.STATE, old)
        with mock.patch.object(link.time, "sleep"):
            self.answers = {"nmcli -t -f UUID,STATE": "U-1:activating\n"}      # still being made is not back
            self.assertFalse(link.restore())
            self.assertTrue(link.STATE.exists())
            self.answers = {"nmcli -t -f UUID,STATE": "U-1:activated\n"}
            self.assertTrue(link.restore())
        self.assertFalse(link.STATE.exists())

    def test_the_hosted_password_stays(self):
        first = link.network()
        self.assertEqual((link.network(), len(first["key"]), link.KEPT.stat().st_mode & 0o777), (first, 20, 0o600))
        self.assertNotEqual(link.network(fresh=True)["key"], first["key"])

    def test_no_phone_paired(self):
        l = link.Link(lambda **e: self.events.append(e))
        l.start("bt")
        time.sleep(0.2)
        l.stop()
        self.assertIn("Press A", self.events[0]["text"])
        self.assertFalse(any("rfkill" in c for c in self.ran))     # the radio was left alone


class Pairing(unittest.TestCase):
    def test_the_number_needs_a_yes(self):
        with tempfile.TemporaryDirectory() as d:
            tool = Path(d, "bluetoothctl")
            tool.write_text("""#!/bin/sh
while read -r line; do case "$line" in
  discoverable\\ on) printf 'Request confirmation\\n[agent] Confirm passkey 012345 (yes/no): ';;
  yes) echo "[CHG] Device 02:00:00:00:00:01 Paired: yes";;
  quit) exit;;
esac; done
""")
            tool.chmod(0o755)
            events, l = [], None

            def emit(**e):
                events.append(e)
                if e.get("state") == "compare":
                    l.pair_yes()
            l = link.Link(emit)
            with mock.patch.dict(os.environ, {"PATH": f"{d}:{os.environ['PATH']}"}), mock.patch.object(l, "radio_on"), \
                    mock.patch.object(link, "restore", lambda: True), mock.patch.object(link, "paired_phones", lambda *_: []):
                l.pair(0.2)
                l.thread.join(8)
            self.assertEqual([e["state"] for e in events], ["ready", "compare", "done", "over"])
            self.assertEqual(events[1]["number"], "012345")


if __name__ == "__main__":
    unittest.main()
