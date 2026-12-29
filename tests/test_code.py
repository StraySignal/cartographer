import random
import unittest

from cartographer import code

WHO = ("t-laptop", "10.0.0.9", "02:cc:00:00:00:09", 1.8e9)


class Code(unittest.TestCase):
    def test_round_trip(self):
        for who in (WHO, ("X", "", "", code.EPOCH), ("unit-01_.", "255.255.255.255", "fe:ff:ff:ff:ff:ff", 2.0e9), ("Ünï", "10.8.0.2", "", 1.8e9)):
            dots = code.encode(*who)
            self.assertEqual((len(dots), {len(r) for r in dots}), (code.ROWS, {code.COLS}))
            got = code.decode(dots)
            self.assertEqual((got["ip"], got["mac"], got["when"], got["repaired"]), (who[1], who[2], int(who[3]), 0))
        self.assertEqual(code.decode(code.encode(*WHO))["host"], "t-laptop")
        self.assertEqual(code.decode(code.encode("Field Laptop", *WHO[1:]))["host"], "field-la")

    def test_repairs_five_bytes_and_never_invents(self):
        rng, good = random.Random(4), code.encode(*WHO)
        for bad in range(1, 16):
            for _ in range(30):
                dots = [list(r) for r in good]
                for byte in rng.sample(range(30), bad):
                    for bit in rng.sample(range(8), rng.randint(1, 8)):
                        at = byte * 8 + bit
                        dots[at % 6][1 + at // 6] ^= True
                got = code.decode(dots)
                if bad <= 5:
                    self.assertEqual((got["host"], got["ip"], got["mac"], got["repaired"]), (*WHO[:3], bad))
                else:
                    self.assertIsNone(got)

    def test_drawing(self):
        lines = code.draw(code.encode(*WHO))
        self.assertEqual([len(line) for line in lines], [code.COLS] * 3)
        self.assertEqual({line[0] for line in lines}, {"█"})
        self.assertEqual({line[-1] for line in lines}, {"▀"})


if __name__ == "__main__":
    unittest.main()
