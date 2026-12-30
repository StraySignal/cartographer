import asyncio
import csv
import io
import json
import os
import queue
import signal
import tempfile
import threading
import unittest
from unittest import mock

from cartographer import homing, listen, scan, stamp, sweep

try:
    from textual.geometry import Size
    from cartographer import sweep_app
except ImportError:   # Textual lives in the venv
    sweep_app = None

RING, GW, STA = "02:aa:00:00:00:01", "02:00:00:00:00:01", "02:bb:00:00:00:02"

TAKEN = stamp.Stamp("field-laptop", "10.0.0.9", "02:cc:00:00:00:09", 1.8e9)


class FakeMonitor:
    mac, channels = "02:cc:00:00:00:03", {1: 2412, 6: 2437}
    entered = left = 0

    def __enter__(self):
        FakeMonitor.entered += 1
        return self

    def __exit__(self, *_):
        FakeMonitor.left += 1

    def tune(self, ch):
        return True

    def frames(self, seconds):
        import time
        time.sleep(0.02)
        yield listen.Frame("beacon", "", GW, -30, ssid="Host private"), 200
        yield listen.Frame("data", STA, GW, -45, True), 40000


class Worker(unittest.TestCase):
    def run_worker(self, *cmds):
        FakeMonitor.entered = FakeMonitor.left = 0
        r, w = os.pipe()
        out = io.StringIO()
        with os.fdopen(r) as inp, os.fdopen(w, "w") as pipe, mock.patch.object(scan, "vendor_for", return_value="Ring LLC"):
            for c in cmds:
                pipe.write(json.dumps(c) + "\n")
            pipe.flush()
            threading.Timer(1.5, pipe.close).start()    # the screen goes away
            old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
            try:
                self.assertEqual(listen.worker(inp, out, FakeMonitor), 0)
            finally:
                for s, handler in old.items():
                    signal.signal(s, handler)
        return [json.loads(x) for x in out.getvalue().splitlines()]

    def test_listen(self):
        ev = self.run_worker({"do": "listen", "seconds": 1})
        final = [e for e in ev if e.get("final")][0]
        self.assertEqual((final["found"][0]["mac"], final["found"][0]["net"], final["found"][0]["level"]), (STA, "Host private", "camera"))
        self.assertEqual({c for c, _ in final["traffic"]}, {1, 6})
        self.assertTrue(all(rate > 0 for _, rate in final["traffic"]))
        self.assertEqual(ev[-1]["event"], "done")

    def test_wifi_comes_back_when_the_screen_dies(self):
        ev = self.run_worker({"do": "find", "mac": STA})   # would run forever
        self.assertTrue(any(e.get("signal") == -45 for e in ev))
        self.assertEqual((FakeMonitor.entered, FakeMonitor.left), (1, 1))


    def test_quitting_while_the_card_is_still_being_set_up(self):
        import time

        class Slow(FakeMonitor):
            def __init__(self):
                time.sleep(3)                      # longer than the screen lives

        start = time.monotonic()
        with mock.patch.dict(globals(), FakeMonitor=Slow):
            self.run_worker({"do": "find", "mac": STA})
        self.assertLess(time.monotonic() - start, 2.5)
        self.assertEqual(Slow.entered, Slow.left)

    def test_stop_cancels_a_job_that_has_not_begun(self):
        ev = self.run_worker({"do": "find", "mac": STA}, {"do": "stop"}, {"do": "listen", "seconds": 1})
        self.assertEqual(sum(e["event"] == "done" for e in ev), 2)
        self.assertTrue(any(e.get("final") for e in ev))      # the next job still runs


class FakeListener:
    """Stands in for the root helper process."""

    def __init__(self):
        self.q = queue.Queue()
        self.sent = []
        self.stdin, self.stdout = self, iter(self.q.get, None)

    def poll(self):
        return None

    def flush(self):
        pass

    def write(self, line):
        cmd = json.loads(line)
        self.sent.append(cmd)
        if cmd["do"] == "listen":
            for ev in (dict(event="air", channel=6, left=0, aps=9, stations=4, final=True, networks=[],
                            found=[dict(mac=RING, level="camera", why=["sends a steady stream (about 400 kbit/s heard)"], signal=-51, channel=6, net="Home"),
                                   dict(mac=STA, level="look", why=["generic chip"], signal=-70, channel=6, net="Host private")]),
                       dict(event="done")):
                self.q.put(json.dumps(ev))
        elif cmd["do"] == "find":
            for s in (-70, -60, None, -50):
                self.q.put(json.dumps(dict(event="meter", channel=6, signal=s)))


@unittest.skipUnless(sweep_app, "needs Textual")
class Screen(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)    # on by default here, and makes Textual many times slower
        async def fake_net(net, local, gw, seen=None, checked=None):
            hosts = [sweep.Evidence(scan.Host("10.0.0.1", True, GW, "x"), sweep.GATEWAY),
                     sweep.Evidence(scan.Host("10.0.0.5", True, RING, "Ring LLC", "Ring\x1b[2J-cam"))]
            seen({h.host.ip: h.host.mac for h in hosts})
            for i, h in enumerate(hosts, 1):
                checked(h, i, 2)
            return hosts
        beacon = sweep.Beacon("C0:00:00:00:00:01", "Front", -60, [0x01D1])
        for p in (mock.patch.object(sweep, "plan", lambda n: [("10.0.0.0/24", "10.0.0.9", "10.0.0.1")]),
                  mock.patch.object(stamp, "take", lambda nets: TAKEN),
                  mock.patch.object(sweep, "sweep_network", fake_net), mock.patch.object(sweep, "say", sweep.say),
                  mock.patch.object(sweep, "airspace", lambda: ([sweep.AP("Ring Setup", "02:dd:00:00:00:01", 60, "6")], "")),
                  mock.patch.object(sweep, "bluetooth", lambda: ([beacon], ""))):
            p.start()
            self.addCleanup(p.stop)

    async def finish(self, app, pilot):
        for _ in range(100):
            await pilot.pause(0.05)
            if not app.running:
                break
        await pilot.pause(0.7)
        self.assertFalse(app.running)

    async def test_full_sweep_merges_and_homes_in(self):
        helper = FakeListener()
        app = sweep_app.SweepApp(listener=helper)
        async with app.run_test(size=(120, 40)) as pilot:
            await self.finish(app, pilot)
            ring = app.contacts[RING]
            self.assertEqual((ring.level, ring.signal), ("camera", -51))
            self.assertTrue(any("steady stream" in w for w in ring.why) and any("Ring" in w for w in ring.why))
            self.assertEqual(app.contacts["bt C0:00:00:00:00:01"].level, "house")
            self.assertEqual([s.state for s in app.stages], ["done"] * 4)
            self.assertNotIn(GW, app.order)        # the router is fine, so hidden until asked for
            await pilot.press("a")
            await pilot.pause(0.7)
            self.assertIn(GW, app.order)
            await pilot.press("home", "f")
            await pilot.pause(0.5)
            self.assertEqual(helper.sent[-1]["do"], "find")
            self.assertIn(-50, app.meter.history)
            await pilot.press("escape")
            await pilot.pause(0.2)
            self.assertEqual(helper.sent[-1], {"do": "stop"})
        helper.q.put(None)

    async def test_log_one_signal_from_the_list_and_while_homing_in(self):
        helper = FakeListener()
        app = sweep_app.SweepApp(listener=helper)
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, HOME=home):
            async with app.run_test(size=(120, 40)) as pilot:
                await self.finish(app, pilot)
                app.query_one("#table").move_cursor(row=app.order.index(RING))
                await pilot.press("g")
                await pilot.pause(0.2)
                self.assertIn("LOGGED", str(app.query_one("#detail").render()))
                await pilot.press("f")
                await pilot.pause(0.5)
                await pilot.press("g")
                await pilot.pause(0.2)
                self.assertIn("LOGGED", str(app.meter.picture()))
                await pilot.press("escape")
                await pilot.pause(0.2)
                app.log_signal(app.contacts[GW], "sweep", None, 0.0, 0, None)    # only seen on the network
                with mock.patch.object(sweep_app.Path, "open", side_effect=OSError("disk full")):
                    app.contacts[GW].logged = ""
                    app.log_signal(app.contacts[GW], "sweep", None, 0.0, 0, None)
                self.assertEqual(app.contacts[GW].logged, "")                     # a failed save never looks saved
            helper.q.put(None)
            with open(os.path.join(home, "cartographer-signals.csv"), newline="") as f:
                rows = list(csv.DictReader(f))
        self.assertEqual([(r["Address"], r["Signal dBm"], r["Loudest dBm"], r["Channel"], r["Logged from"]) for r in rows],
                         [(RING, "-51", "", "6", "sweep"), (RING, "-50", "-50", "6", "homing in"), (GW, "", "", "", "sweep")])
        self.assertRegex(rows[0]["Signal heard at"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4}$")
        self.assertEqual(rows[2]["Signal heard at"], "")
        self.assertNotIn("\x1b", rows[0]["What"])

    async def test_block_letters_cover_every_headline(self):
        for w in ("NETWORK", "WI-FI", "BLUETOOTH", "LISTENING", "0123456789 CAMERAS", "SEARCHING", "RIGHT HERE", "CLOSER", "FAR"):
            self.assertLessEqual(set(w), set(sweep_app.FONT))
            self.assertEqual(len({len(row) for row in sweep_app.big(w)}), 1)

    async def test_panel_draws_at_every_moment_and_size(self):
        p = sweep_app.Pulse()
        for w, h in ((42, 15), (36, 8), (21, 6), (5, 3)):
            with mock.patch.object(sweep_app.Pulse, "size", Size(w, h)):
                for step in range(60):
                    p.began, p.running, p.count, p.part = sweep_app.time.monotonic() - step / 10, step % 9 > 0, step % 3, step / 59
                    p.fired = sweep_app.time.monotonic() - step / 20
                    p.listening, p.channel = step % 2 > 0, step
                    p.traffic, p.hot = {ch: ch * 9.5 for ch in range(step % 40)}, {3}
                    lines = p.render().plain.split("\n")
                    self.assertLessEqual(max(map(len, lines)), w)
                    self.assertLessEqual(len([x for x in lines if x.strip()]), h)

    def turn(self, loud):
        """A finished turn in which loud(slice) was heard twice a second."""
        m, clock = sweep_app.Meter(sweep_app.Contact(STA, "camera", "Thing", STA, "")), [100.0]
        with mock.patch.object(sweep_app.time, "monotonic", lambda: clock[0]):
            m.action_turn()
            for i in range(2 * m.TURN):
                clock[0] = 100 + m.READY + (i + 0.5) / 2
                m.feed(6, loud(i // 2))
                m.picture()
            clock[0] += 5
            m.feed(6, -20)                         # after the turn, must not count
            return homing.bearing(m.slices), m.picture().plain

    async def test_turning_on_the_spot(self):
        near = lambda at: lambda i: -80 + max(0, 25 - 4 * min((i - at) % 24, (at - i) % 24))
        for at, words in ((0, "AHEAD"), (6, "RIGHT"), (12, "BEHIND"), (18, "LEFT"), (9, "BEHIND RIGHT"), (21, "AHEAD LEFT")):
            (said, angle), shown = self.turn(near(at))
            self.assertEqual(said, words)
            self.assertIn("rough guess", shown)
        self.assertEqual(self.turn(lambda i: -60 + i % 2)[0], ("NOT CLEAR", None))
        self.assertEqual(self.turn(lambda i: -60 if i < 5 else None)[0], ("TOO QUIET", None))

    def test_every_letter_can_be_drawn(self):
        for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-":
            self.assertTrue("".join(sweep_app.big(c)).strip(), c)

    async def test_the_answer_holds_still(self):
        whole = [row.rstrip() for row in sweep_app.big("TOO QUIET")]
        shown = self.turn(lambda i: -60 if i < 5 else None)[1]
        for row in whole:
            self.assertIn(row, shown)

    async def test_homing_screen_draws_at_every_signal(self):
        m = sweep_app.Meter(sweep_app.Contact(STA, "camera", "A very long name for a small plate", STA, ""))
        self.assertIn(STA, m.picture().plain)
        for s in (None, -100, -95, -80, None, -60, -45, -30, 0, *[None] * 40):
            m.feed(6, s)
            rows = m.picture().plain.split("\n")
            self.assertEqual({len(x) for x in rows}, {m.W})
            self.assertEqual(len(rows), m.H)
        self.assertEqual([m.action_turn(), m.action_back(), m.turning][-1], 0.0)

    async def test_pulses_follow_the_scan(self):
        p, clock = sweep_app.Pulse(), [100.0]
        with mock.patch.object(sweep_app.time, "monotonic", lambda: clock[0]):
            p.running, p.began = True, 90.0
            p.notice("checking 1", 0)
            self.assertEqual(p.fired, 100.0)
            clock[0] = 101.0                       # too soon after the last one
            p.notice("checking 2", 0)
            self.assertEqual(p.fired, 100.0)
            clock[0] = 102.5
            p.notice("checking 2", 0)
            self.assertEqual(p.fired, 102.5)
            clock[0] = 104.8                       # nothing new
            p.notice("checking 2", 0)
            self.assertEqual(p.fired, 102.5)
            p.notice("checking 2", 1)              # a camera cuts in at once
            self.assertEqual(p.fired, 104.8)
            p.running, clock[0] = False, 120.0
            p.notice(None, 1)
            self.assertEqual(p.fired, 104.8)

    async def test_exports_say_who_took_them(self):
        import csv
        from pathlib import Path
        app = sweep_app.SweepApp(no_listen="no sudo")
        with tempfile.TemporaryDirectory() as home, mock.patch.object(Path, "home", return_value=Path(home)):
            async with app.run_test(size=(120, 40)) as pilot:
                await self.finish(app, pilot)
                self.assertIn(TAKEN.dots()[1], str(app.query_one("#title").render()))
                await pilot.press("e")
                await pilot.pause()
            rows = list(csv.reader(next(Path(home).glob("*.csv")).read_text().splitlines()))
        self.assertEqual(rows[0][-4:], stamp.COLUMNS)
        self.assertGreater(len(rows), 1)
        self.assertTrue(all(r[-4:] == TAKEN.row() for r in rows[1:]))

    async def test_each_wave_keeps_its_corner_and_has_its_own_brightness(self):
        p = sweep_app.Pulse()
        p.running = True
        green = lambda style: int(style[3:5], 16)
        for cols in (42, 36):
            most, left = 0, False
            for ms in range(150, int(p.GAP * 1000) + 1, 50):
                dots = []
                with mock.patch.object(sweep_app.Canvas, "dot", lambda c, x, y, style: dots.append((round(x), style))):
                    p.draw_pulse(sweep_app.Canvas(cols, 5), 30, cols * 2 - 2, 1.0, ms / 1000, sweep_app.VOLT)
                waves = {}
                for x, style in dots:
                    if style != sweep_app.VOLT:                         # the ruler and the marker never dim
                        waves.setdefault(style, []).append(x)
                self.assertTrue(all(min(xs) == 44 for xs in waves.values()))
                order = sorted(waves, key=lambda s: max(waves[s]))      # nearest front first
                self.assertEqual([green(s) for s in order], sorted((green(s) for s in order), reverse=True))
                most = max(most, len(waves))
                left |= any(max(xs) >= cols * 2 for xs in waves.values())
            self.assertGreaterEqual(most, 3)
            self.assertTrue(left)                                       # a front made it out of the box
            self.assertEqual(waves, {})                                 # over before the next pulse

    async def test_dim_waves_light_up_only_where_a_front_crosses_the_ruler(self):
        p = sweep_app.Pulse()
        p.running = True

        def cells(fired):
            c = sweep_app.Canvas(42, 5)
            p.draw_pulse(c, 30, 82, 1.0, fired, sweep_app.VOLT)
            return [[b if st == sweep_app.VOLT else 0 for b, st in zip(bits, ink)][28:] for bits, ink in zip(c.bits, c.ink)]

        ruler, most = cells(99), 0
        for ms in range(150, 2200, 25):
            now = cells(ms / 1000)
            lit = [(y, x) for y, row in enumerate(now) for x, b in enumerate(row) if b != ruler[y][x]]
            self.assertLessEqual({y for y, _ in lit}, {2})              # only in the ruler's own row
            self.assertTrue(all(b - a > 1 for (_, a), (_, b) in zip(lit, lit[1:])))   # one cell a front, never a run
            most = max(most, len(lit))
        self.assertGreaterEqual(most, 2)

    async def test_missing_parts_are_said_out_loud(self):
        with mock.patch.object(sweep, "airspace", side_effect=RuntimeError("boom")), \
             mock.patch.object(sweep, "bluetooth", lambda: ([], "radio off")):
            app = sweep_app.SweepApp(no_listen="no sudo")
            async with app.run_test(size=(80, 24)) as pilot:
                await self.finish(app, pilot)
                self.assertEqual([s.state for s in app.stages], ["done", "skip", "skip", "skip"])
                text = " ".join(app.warnings)
                self.assertIn("radio off", text)
                self.assertIn("no sudo", text)
                self.assertIn(RING, app.contacts)

    async def test_skipped_checks_fit_their_tiles(self):
        notes = ("off or missing, turn Bluetooth on and run again", "no bluetoothctl, install BlueZ",
                 "scan failed, this Bluetooth radio may be too old for Bluetooth LE", "failed: " + "x" * 300)
        for w, h in ((80, 24), (120, 34), (120, 40)):
            for note in notes:
                with self.subTest(size=(w, h), note=note[:30]), mock.patch.object(sweep, "bluetooth", lambda: ([], note)):
                    app = sweep_app.SweepApp(no_listen="skipped over ssh, it would cut the connection")
                    async with app.run_test(size=(w, h)) as pilot:
                        await self.finish(app, pilot)
                        tile = app.query_one("#tile2")
                        lines = str(tile.render()).split("\n")
                        self.assertLessEqual(max(map(len, lines)), tile.size.width)
                        self.assertLessEqual(len(lines), tile.size.height)
                        shown = " ".join(lines[2:])
                        self.assertTrue(note.startswith(shown) or shown.endswith("…"), shown)


if __name__ == "__main__":
    unittest.main()
