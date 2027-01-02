import asyncio
import ipaddress
import time
import unittest
from unittest import mock

from cartographer import code, kinds, scan, stamp

try:
    from cartographer import app as ui
except ImportError:   # Textual lives in the venv
    ui = None

NET = "10.20.30.0/24"
TAKEN = stamp.Stamp("field-laptop", "10.20.30.7", "02:cc:00:00:00:07", 1.8e9)


def host(n, name="", vendor="", ports=(), rtt=1.0):
    return scan.Host(f"10.20.30.{n}", True, f"02:4c:cd:00:00:{n:02x}", vendor, name, rtt, list(ports))


HOSTS = {h.ip: h for h in (host(9, "nas.example", "Synology Incorporated", [22, 445], 10.0), host(40, "", "", rtt=None),
                           host(200, "tv-den", "LG Electronics", rtt=2.0))}


class Kinds(unittest.TestCase):
    def test_guesses(self):
        for h, want in ((host(1, vendor="Ubiquiti Inc"), kinds.NETWORK), (host(1, "cam-porch"), kinds.CAMERA),
                        (host(1, vendor="Reolink Innovation Limited", ports=[22]), kinds.CAMERA),
                        (host(1, ports=[3389, 445]), kinds.COMPUTER), (host(1, ports=[22]), kinds.SERVER),
                        (host(1, ports=[53, 22]), kinds.NETWORK), (host(1, vendor="(private MAC)"), kinds.PHONE),
                        (host(1, vendor="(private MAC)", ports=[22]), kinds.SERVER), (host(1, vendor="Espressif Inc."), kinds.SMART),
                        (host(1, "nintendo-switch"), kinds.MEDIA), (host(1, "thermostat"), kinds.SMART),
                        (host(1, "printer-office"), kinds.PRINTER), (host(1, "minivan"), kinds.OTHER)):
            self.assertEqual(kinds.guess(h)[0], want, h)

    def test_unknown_stays_unknown(self):
        self.assertEqual(kinds.guess(host(1)), (kinds.OTHER, ""))
        self.assertEqual(kinds.guess(host(1, ports=[80]))[0], kinds.OTHER)


@unittest.skipUnless(ui, "needs Textual")
class Chart(unittest.TestCase):
    def nets(self, *cidrs):
        return [ipaddress.ip_network(c) for c in cidrs]

    def test_every_address_has_a_place(self):
        for cidrs in (["10.0.0.0/24"], ["10.0.0.0/24", "10.0.1.0/24"], ["10.0.0.0/24", "10.0.4.0/24", "10.9.0.0/28"], ["10.0.0.0/20"], ["10.0.0.0/20", "10.1.0.0/20"],
                      ["10.0.0.7/32"], ["10.0.0.128/25", "10.2.0.4/30"], [f"10.0.{i}.1/32" for i in range(30)]):
            for cols, rows in ((64, 8), (64, 4), (40, 4)):
                c = ui.Chart(self.nets(*cidrs), cols, rows)
                want = {int(ip) for n in self.nets(*cidrs) for ip in n}
                self.assertEqual({a for a in c.slots if a is not None}, want, cidrs)
                for i in range(len(c.slots)):
                    x, y = c.cell(i)
                    self.assertTrue(0 <= x < cols and 0 <= y < rows, (cidrs, cols, rows, i))

    def test_a_small_network_lines_up_with_its_real_numbers(self):
        c = ui.Chart(self.nets("10.0.0.40/29"), 64, 8)
        self.assertEqual(c.cell(c.slots.index(int(ipaddress.ip_address("10.0.0.42"))))[0], 20)
        self.assertEqual(c.rows()[0] & 255, 32)


@unittest.skipUnless(ui, "needs Textual")
class Screen(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)    # on by default here, and makes Textual many times slower

    def setUp(self):
        self.gate = asyncio.Event()
        p = mock.patch.object(stamp, "take", lambda nets: TAKEN)
        p.start()
        self.addCleanup(p.stop)
        self.asked = []

        async def sweep(cidrs, ports=True, concurrency=0):
            self.asked.append((cidrs, ports, concurrency))
            ips = scan.hosts_in(cidrs[0])
            for i, ip in enumerate(ips, 1):
                if i == 101:
                    await self.gate.wait()
                yield HOSTS.get(ip, scan.Host(ip)), i, len(ips)

        patch = mock.patch.object(scan, "sweep", sweep)
        patch.start()
        self.addCleanup(patch.stop)

    def words(self, app, part):
        return str(app.query_one(part).render())

    async def settle(self, pilot, app, state):
        for _ in range(100):
            await pilot.pause(0.02)
            if app.state == state and (state != ui.RUN or len(app.finished) == 100):
                return
        self.fail(f"never got to {state}")

    async def test_scan_to_the_end(self):
        app = ui.Cartographer(NET)
        async with app.run_test(size=(120, 38)) as pilot:
            await self.settle(pilot, app, ui.RUN)
            page = self.words(app, "#map")
            for part in ("CALLING ADDRESSES", "100/254", "096 WAITING", "098 NO REPLY", "058 NOT TRIED", "254 ADDRESSES"):
                self.assertIn(part, page)
            self.gate.set()
            await self.settle(pilot, app, ui.DONE)
            page = self.words(app, "#map")
            for part in ("SCAN FINISHED", "000 WAITING", "251 NO REPLY", "000 NOT TRIED", "▲ SERVER", "◇ MEDIA", "? UNKNOWN", "likely server"):
                self.assertIn(part, page)
            self.assertIn("No reply does not mean unused", self.words(app, "#status"))
            self.assertEqual(self.asked, [([NET], True, ui.LANES)])

    async def test_stopping_says_what_was_not_checked(self):
        app = ui.Cartographer(NET)
        async with app.run_test(size=(120, 38)) as pilot:
            await self.settle(pilot, app, ui.RUN)
            await pilot.press("x")
            await pilot.pause()
            self.assertEqual(app.state, ui.STOPPED)
            self.assertIn("154 of 254 addresses not checked", self.words(app, "#status"))
            self.assertIn("154 NOT TRIED", self.words(app, "#map"))

    async def test_ports_off_is_not_shown_as_closed(self):
        app = ui.Cartographer(NET, ports=False)
        self.gate.set()
        async with app.run_test(size=(120, 38)) as pilot:
            await self.settle(pilot, app, ui.DONE)
            await pilot.press("p")                 # only counts from the next scan
            self.assertEqual({str(c) for c in app.query_one("#table").get_column("ports")}, {"not checked"})

    async def test_the_radar_leaves_the_legend_alone(self):
        self.gate.set()
        for width, full in ((112, False), (118, False), (119, True), (200, True)):
            app = ui.Cartographer(NET)
            async with app.run_test(size=(width, 38)) as pilot:
                await self.settle(pilot, app, ui.DONE)
                page = self.words(app, "#map")
                self.assertEqual("▲ SERVER   1" in page and "FAST REPLY" in page, full, width)
                self.assertEqual("001 ANSWERED".replace("1", "3") in page, not full, width)

    async def test_says_so_when_ping_gets_nothing(self):
        self.gate.set()
        for found in ({}, {"10.20.30.40": HOSTS["10.20.30.40"]}):
            with mock.patch.dict(HOSTS, found, clear=True):
                app = ui.Cartographer(NET)
                async with app.run_test(size=(80, 24)) as pilot:
                    await self.settle(pilot, app, ui.DONE)
                    self.assertIn("Nothing answered ping", self.words(app, "#status"))

    async def test_ports_can_be_reached_on_a_small_screen(self):
        self.gate.set()
        many = {"10.20.30.9": host(9, ports=[21, 22, 23, 53, 80, 443, 445])}
        with mock.patch.dict(HOSTS, many, clear=True):
            app = ui.Cartographer(NET)
            async with app.run_test(size=(80, 24)) as pilot:
                await self.settle(pilot, app, ui.DONE)
                t = app.query_one("#table")
                await pilot.press(*["right"] * 8)
                await pilot.pause(0.4)
                self.assertGreater(t.scroll_x, 0)
                await pilot.press("slash", *"ssh", "space", *"telnet")
                await pilot.pause()
                self.assertEqual(t.row_count, 1)

    async def test_a_folds_the_map_away_and_back(self):
        self.gate.set()
        app = ui.Cartographer(NET)
        async with app.run_test(size=(120, 38)) as pilot:
            await self.settle(pilot, app, ui.DONE)
            await pilot.press("down")
            footer = lambda: [k.description for k in app.query("FooterKey") if k.key == "a"]
            tall = app.query_one("#table").size.height
            for shown, words in ((False, "Show map"), (True, "List only"), (False, "Show map")):
                await pilot.press("a")
                await pilot.pause(0.2)
                self.assertEqual((app.query_one("#map").display, footer()), (shown, [words]))
                self.assertEqual(app.query_one("#table").size.height > tall, not shown)
                self.assertEqual(app.selected().ip, "10.20.30.40")
            await pilot.press("s")                 # a new scan leaves the list as it is
            await self.settle(pilot, app, ui.DONE)
            self.assertFalse(app.query_one("#map").display)
            await pilot.press("slash", "a")        # and typing an a is just typing
            self.assertEqual(app.query_one("#filter").value, "a")
            self.assertFalse(app.query_one("#map").display)

    async def test_sort_filter_and_the_picked_device(self):
        app = ui.Cartographer(NET)
        async with app.run_test(size=(120, 38)) as pilot:
            await self.settle(pilot, app, ui.RUN)
            await pilot.press("down")
            self.assertEqual(app.selected().ip, "10.20.30.40")
            self.gate.set()
            await self.settle(pilot, app, ui.DONE)
            self.assertEqual(app.selected().ip, "10.20.30.40")
            t = app.query_one("#table")
            order = lambda: [t.coordinate_to_cell_key((i, 0)).row_key.value.rsplit(".")[-1] for i in range(t.row_count)]
            self.assertEqual(order(), ["9", "40", "200"])
            app.sort_col = "rtt"
            app._resort()
            self.assertEqual(order(), ["200", "9", "40"])     # 2 ms, 10 ms, no ping
            await pilot.press("slash", *"synology")
            await pilot.pause()
            self.assertEqual(order(), ["9"])
            await pilot.press(*"zz")
            await pilot.pause()
            self.assertIsNone(app.selected())
            self.assertNotIn("likely", self.words(app, "#map"))

    async def test_sizes(self):
        self.gate.set()
        for cidr in (NET, "10.20.16.0/20", "10.20.28.0/22", "10.20.30.9/32"):
            sizes = ((200, 60), (112, 34), (100, 30), (80, 24), (60, 20), (40, 12), (20, 6))
            for size in sizes if cidr == NET else ((120, 38), (80, 24)):
                app = ui.Cartographer(cidr)
                async with app.run_test(size=size) as pilot:
                    for _ in range(200):
                        await pilot.pause(0.02)
                        if app.state == ui.DONE:
                            break
                    self.assertEqual(app.state, ui.DONE, (cidr, size))
                    m = app.query_one("#map")
                    if m.display and m.size.width >= 40:
                        self.assertIn("ANSWERED", self.words(app, "#map"))

    async def test_waiting_for_a_key_and_a_bad_network(self):
        app = ui.Cartographer("nonsense", autoscan=False)
        async with app.run_test(size=(120, 38)) as pilot:
            self.assertIn("NO SCAN YET", self.words(app, "#map"))
            await pilot.press("x")
            self.assertEqual(app.state, ui.IDLE)
            await pilot.press("s")
            await pilot.pause()
            self.assertIn("bad network", self.words(app, "#status"))
            self.assertEqual(self.asked, [])

    async def test_the_strip_says_who_and_when(self):
        self.gate.set()
        for size in ((120, 38), (100, 30), (80, 28), (64, 30), (80, 24)):
            app = ui.Cartographer(NET, autoscan=False)
            async with app.run_test(size=size) as pilot:
                await pilot.pause(0.3)
                self.assertNotIn("field-laptop", self.words(app, "#title"))
                await pilot.press("s")
                await self.settle(pilot, app, ui.DONE)
                await pilot.pause(0.3)
                lines = self.words(app, "#title").split("\n")
                self.assertTrue(all(len(line) == size[0] for line in lines), lines)
                self.assertEqual(app.query_one("#title").size.height, len(lines))
                if size[1] >= 28:
                    chars = [line[-code.COLS - 1:-1] for line in lines]
                    dots = [[" ▄▀█".index(c) >> half & 1 for c in line] for line in chars for half in (1, 0)]
                    got = code.decode(dots)
                    self.assertEqual((got["host"], got["ip"], got["mac"], got["when"]), ("field-la", TAKEN.ip, TAKEN.mac, TAKEN.when))
                else:
                    self.assertIn(TAKEN.text(33), lines[0])

    async def test_export(self):
        import csv
        import tempfile
        from pathlib import Path
        self.gate.set()
        app = ui.Cartographer(NET)
        with tempfile.TemporaryDirectory() as home, mock.patch.object(Path, "home", return_value=Path(home)):
            async with app.run_test(size=(120, 38)) as pilot:
                await self.settle(pilot, app, ui.DONE)
                await pilot.press("e")
                await pilot.pause()
            rows = list(csv.reader(next(Path(home).glob("*.csv")).read_text().splitlines()))
        self.assertEqual(rows[1], ["10.20.30.9", "nas.example", "02:4c:cd:00:00:09", "Synology Incorporated", "10.0 ms", "ssh,smb", *TAKEN.row()])
        self.assertEqual(len(rows), 4)


if __name__ == "__main__":
    unittest.main()
