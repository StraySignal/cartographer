import asyncio
import io
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cartographer import homing, phone, scan, stamp, sweep

try:
    from cartographer import link_app, sweep_app
except ImportError:   # Textual lives in the venv
    sweep_app = None

CAM, FAR = "02:aa:00:00:00:01", "02:aa:00:00:00:02"
TAKEN = stamp.Stamp("field-laptop", "10.0.0.9", "02:cc:00:00:00:09", 1.8e9)


class Helper:
    """Stands in for the root helper: takes orders, says what the test tells it to."""

    def __init__(self):
        self.orders, self.stdout = [], []
        self.stdin = mock.Mock(write=lambda s: self.orders.append(json.loads(s)))

    def poll(self):
        return None

    def did(self, what):
        return [o for o in self.orders if o["do"] == what]


@unittest.skipUnless(sweep_app and shutil.which("openssl"), "needs Textual and openssl")
class PhoneApp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)    # on by default here, and makes Textual many times slower

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.keys = phone.Keys(Path(cls.dir.name, "keys"))

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def setUp(self):
        self.said = []
        real = phone.Desk

        def desk(name, order, angles, greet):
            d = real(name, order, angles, self.keys, greet)
            d.tell = lambda kind, **what: self.said.append({"k": kind, **json.loads(json.dumps(what))})
            d.listen = lambda address: setattr(d, "address", address)
            self.desk = d
            return d
        for p in (mock.patch.object(sweep, "plan", lambda *_: []), mock.patch.object(sweep, "airspace", lambda: ([], "")),
                  mock.patch.object(sweep, "bluetooth", mock.Mock(return_value=([], ""))), mock.patch.object(stamp, "take", lambda *_: TAKEN),
                  mock.patch.object(Path, "home", lambda: Path(self.dir.name))):
            p.start()
            self.addCleanup(p.stop)
        self.helper = Helper()
        self.app = sweep_app.SweepApp(seconds=20, listener=self.helper)
        self.app.phone.make = desk

    async def swept(self, pilot):
        """Past the first sweep, with two cameras heard."""
        for _ in range(100):
            if self.app.listening:
                break
            await pilot.pause(0.05)
        found = [dict(mac=m, level="camera", why=["made by X, a camera brand"], signal=s, channel=ch, net="GUEST") for m, s, ch in ((CAM, -60, 6), (FAR, -70, 149))]
        with mock.patch.object(scan, "vendor_for", return_value="X"):
            self.app.on_listener(dict(event="air", channel=6, left=0, aps=2, stations=2, final=True, traffic=[[6, 40.0]], found=found, networks=[]))
        self.app.on_listener({"event": "done"})
        for _ in range(100):
            if not self.app.running:
                return
            await pilot.pause(0.05)
        self.fail("the sweep did not finish")

    def text(self):
        return str(self.app.screen.query_one("#link").render())

    async def test_the_screen_from_code_to_linked(self):
        async with self.app.run_test(size=(136, 38)) as pilot:
            await self.swept(pilot)
            await pilot.press("p")
            self.assertEqual(self.helper.did("link")[-1]["by"], "bt")           # Bluetooth is the first choice
            self.app.on_listener(dict(event="link", state="trouble", text="Phone did not answer. Is its hotspot on? (timeout)"))
            await pilot.pause(0.3)
            self.assertIn("Is its hotspot on?", self.text())
            self.app.on_listener(dict(event="link", state="up", by="bt", address="172.20.10.7", channel=0))
            await pilot.pause(0.4)
            if shutil.which("qrencode"):
                self.assertIn("▀", self.text())
                self.assertIn("OPENS THE APP", self.text())
                code = [s for s in self.app.screen._compositor.render_strips()[12] if "▀" in s.text]
                self.assertTrue(code and all(s.style.bgcolor.triplet.hex == "#0a0a0a" for s in code))
            self.assertNotIn(self.desk.key, self.text())                       # only ever as a code
            self.desk.hello(self.desk.key, "id", "iPhone")
            await pilot.pause(0.3)
            self.assertIn("SAME NUMBER", self.text())
            for row in sweep_app.big(self.desk.guest["number"]):
                self.assertIn(row.strip(), self.text())
            await pilot.press("y")
            self.assertTrue(self.desk.guest["token"])
            self.desk.feeds.append(phone.Feed())
            await pilot.pause(0.3)
            self.assertIn("LINKED", self.text())
            await pilot.press("escape")
            self.assertTrue(self.app.phone.linked)                             # leaving the screen keeps the link

    async def test_it_fits_every_window(self):
        async with self.app.run_test(size=(136, 38)) as pilot:
            await self.swept(pilot)
            await pilot.press("p")
            self.app.on_listener(dict(event="link", state="up", by="bt", address="172.20.10.7", channel=0))
            for w, h in ((136, 38), (200, 60), (100, 40), (80, 24)):
                await pilot.resize_terminal(w, h)
                await pilot.pause(0.3)
                rows = self.text().split("\n")
                self.assertEqual((len(rows), max(map(len, rows))), (h, w))

    async def test_wifi_has_two_codes(self):
        async with self.app.run_test(size=(136, 38)) as pilot:
            await self.swept(pilot)
            await pilot.press("p", "w")
            self.assertEqual([o["do"] for o in self.helper.orders[-3:]], ["link", "unlink", "link"])
            self.app.on_listener({"event": "link", "state": "off"})             # late news about the old one
            self.app.on_listener(dict(event="link", state="up", by="wifi", address="10.42.77.1", channel=6, network={"name": "CARTO-T", "key": "k" * 20}))
            with mock.patch.object(phone, "squares", return_value=["▀" * 30] * 15) as drawn:
                await pilot.pause(0.3)
                self.assertTrue(drawn.call_args.args[0].startswith("WIFI:T:WPA;S:CARTO-T;P:"))
                self.assertNotIn("k" * 20, self.text())
                await pilot.press("2")
                await pilot.pause(0.3)
                self.assertIn("by=wifi", drawn.call_args.args[0])

    async def linked(self, pilot, by="bt"):
        await self.swept(pilot)
        self.app.phone.start(by)
        self.app.on_listener(dict(event="link", state="up", by=by, address="172.20.10.7", channel=6, network={"name": "N", "key": "k"}))
        self.desk.feeds.append(phone.Feed())

    async def test_the_phone_homes_in_and_turns(self):
        async with self.app.run_test(size=(120, 40)) as pilot:
            await self.linked(pilot)
            ask = self.app.phone.order
            ask({"do": "home", "key": CAM})
            await pilot.pause(0.2)
            self.assertEqual(self.helper.did("find")[-1]["mac"], CAM)
            self.assertIsInstance(self.app.screen, sweep_app.Meter)
            ask({"do": "turn"})
            meter, t0 = self.app.meter, time.time()
            meter.circle = homing.Turn(t0 - 30)                                # as if the turn began half a minute ago
            for i in range(900):
                self.app.phone.inbox.append((t0 - 30 + i / 30, i * 0.45))
            heard = [[t0 - 29 + i * 0.25, -80 if 150 < i * 3.375 < 330 else -55] for i in range(106)]
            self.app.on_listener({"event": "heard", "channel": 6, "heard": heard})
            await pilot.pause(0.6)
            turns = [m for m in self.said if m["k"] == "turn"]
            self.assertEqual(turns[-1]["answer"], "direction")
            self.assertEqual(len(turns[-1]["around"]), 24)
            self.assertIn("rough guess", meter.picture().plain)
            self.assertEqual([m for m in self.said if m["k"] == "meter"][-1]["r"][0][1], -55)
            ask({"do": "home", "key": FAR})                                    # straight on to the next one
            await pilot.pause(0.2)
            self.assertEqual(self.app.meter.contact.key, FAR)
            ask({"do": "leave"})
            await pilot.pause(0.2)
            self.assertIsNone(self.app.meter)
            self.assertEqual(len(self.app.screen_stack), 1)

    async def test_what_it_can_not_do_is_said(self):
        async with self.app.run_test(size=(120, 40)) as pilot:
            await self.linked(pilot, "wifi")
            for key, words in ((FAR, "Bluetooth link can"), ("gone", "Sweep again")):
                self.app.phone.order({"do": "home", "key": key})
                self.assertIn(words, self.said[-1]["text"])
            self.assertFalse(self.helper.did("find"))

    async def test_finds_and_log_go_both_ways(self):
        async with self.app.run_test(size=(120, 40)) as pilot:
            await self.linked(pilot)
            order = self.app.phone.order
            order({"do": "finds", "finds": [{"id": "a", "name": "IPC-1\x1b[2J", "level": "camera", "why": ["budget camera name"], "dbm": -50}, {"level": "fine"}, 7]})
            self.assertEqual(self.app.contacts["ph a"].level, "camera")
            keys = [c["key"] for c in self.app.phone.picture()["contacts"]]
            self.assertEqual(sorted(keys), [CAM, FAR])                         # not sent back to where it came from
            entry = {"id": "1", "at": 1.8e9, "name": "Tile", "level": "tracker", "by": "PHONE", "how": "SWEEP", "dbm": -70}
            order({"do": "log", "entry": entry})
            order({"do": "log", "entry": entry})
            order({"do": "log", "entry": {"id": "2"}})
            self.assertEqual(len(self.app.phone.entries), 1)
            await pilot.pause(0.7)
            await pilot.press("g")
            self.assertEqual(self.said[-1]["entries"][0]["by"], "LAPTOP")
            log = Path(self.dir.name, "cartographer-signals.csv").read_text()
            self.assertEqual(log.count("Tile"), 1)

    async def test_sweeping_with_a_phone(self):
        async with self.app.run_test(size=(120, 40)) as pilot:
            await self.linked(pilot)
            sweep.bluetooth.reset_mock()
            self.app.phone.order({"do": "sweep"})
            for _ in range(60):
                await pilot.pause(0.05)
                if self.app.listening:
                    break
            sweep.bluetooth.assert_not_called()                                # the phone does that part
            self.app.phone.order({"do": "home", "key": CAM})
            self.assertIn("still running", self.said[-1]["text"])
            self.app.phone.order({"do": "stop"})
            await pilot.pause(0.2)
            self.assertFalse(self.app.running)
            self.assertEqual(self.helper.orders[-1]["do"], "stop")

    async def test_a_hosted_network_steps_aside_for_a_sweep(self):
        async with self.app.run_test(size=(120, 40)) as pilot:
            await self.linked(pilot, "wifi")
            self.app.phone.order({"do": "sweep"})
            await pilot.pause(0.9)
            self.assertGreater(self.said[-1]["away"], 60)                      # the phone was told first
            self.assertEqual(self.helper.orders[-1]["do"], "unlink")
            self.app.on_listener({"event": "link", "state": "off"})
            await self.swept(pilot)
            self.assertEqual(self.helper.orders[-1], {"do": "link", "by": "wifi"})


if __name__ == "__main__":
    unittest.main()
