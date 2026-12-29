"""A small dot code that holds who took a scan: 42 by 6 dots, 42 by 3 characters.

20 bytes of data and 10 of Reed-Solomon, so up to 5 damaged bytes are repaired. Dots run down the
columns, which keeps a smudge or a glare spot inside a few bytes. The first column is solid and the
last one alternates, to line a photo up. `readcode.py` reads it back from a picture."""
from __future__ import annotations

import ipaddress
import re

ROWS, COLS = 6, 42                 # dots, the two guide columns included
DATA, SPARE = 20, 10               # bytes
VERSION = 1
EPOCH = 1767225600                 # 2026-01-01 UTC
LETTERS = " abcdefghijklmnopqrstuvwxyz0123456789-_."
FIELDS = ((4, "version"), (43, "host"), (32, "ip"), (48, "mac"), (30, "when"), (3, "zero"))
MASK = bytes((i * 73 + 41) * 29 % 251 for i in range(DATA + SPARE))   # breaks up long blank runs

EXP, LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    EXP[_i] = EXP[_i + 255] = _x
    LOG[_x] = _i
    _x = _x << 1 ^ (0x11D if _x & 128 else 0)


def _mul(a: int, b: int) -> int:
    return EXP[LOG[a] + LOG[b]] if a and b else 0


def _at(poly: list[int], x: int) -> int:
    y = 0
    for c in poly:                 # highest power first
        y = _mul(y, x) ^ c
    return y


def _protect(data: bytes) -> bytes:
    gen = [1]
    for i in range(SPARE):
        gen = [a ^ _mul(b, EXP[i]) for a, b in zip(gen + [0], [0] + gen)]
    rest = list(data) + [0] * SPARE
    for i in range(len(data)):
        if lead := rest[i]:
            for j, g in enumerate(gen):
                rest[i + j] ^= _mul(g, lead)
    return bytes(data) + bytes(rest[-SPARE:])


def _repair(word: bytes) -> tuple[bytes, int] | None:
    """The data and how many bytes were wrong, or None when it is beyond repair."""
    n, word = len(word), list(word)
    synd = [_at(word, EXP[i]) for i in range(SPARE)]
    if not any(synd):
        return bytes(word[:-SPARE]), 0
    loc, old, length, gap, last = [1], [1], 0, 1, 1        # Berlekamp-Massey, lowest power first
    for i in range(SPARE):
        d = synd[i]
        for j in range(1, length + 1):
            if j < len(loc):
                d ^= _mul(loc[j], synd[i - j])
        if not d:
            gap += 1
            continue
        k = _mul(d, EXP[255 - LOG[last]])
        shifted = [0] * gap + [_mul(k, c) for c in old]
        size = max(len(loc), len(shifted))
        new = [a ^ b for a, b in zip(loc + [0] * (size - len(loc)), shifted + [0] * (size - len(shifted)))]
        if 2 * length <= i:
            old, length, last, gap = loc, i + 1 - length, d, 1
        else:
            gap += 1
        loc = new
    while len(loc) > 1 and not loc[-1]:
        loc.pop()
    wrong = [p for p in range(n) if not _at(loc[::-1], EXP[(255 - p) % 255])]     # p counts from the end
    if length > SPARE // 2 or len(loc) - 1 != length or len(wrong) != length:
        return None
    omega = [0] * SPARE
    for i, a in enumerate(synd):
        for j, b in enumerate(loc):
            if i + j < SPARE:
                omega[i + j] ^= _mul(a, b)
    slope = [c if i % 2 else 0 for i, c in enumerate(loc)][1:]
    for p in wrong:
        inv = EXP[(255 - p) % 255]
        size = _mul(_mul(EXP[p], _at(omega[::-1], inv)), EXP[255 - LOG[_at(slope[::-1], inv)]])
        word[n - 1 - p] ^= size
    if any(_at(word, EXP[i]) for i in range(SPARE)):
        return None
    return bytes(word[:-SPARE]), length


def encode(host: str, ip: str, mac: str, when: float) -> list[list[bool]]:
    """Rows of dots, True is dark. The name is cut to 8 characters."""
    name = re.sub(r"[^a-z0-9_.-]", "-", host.lower())[:8].ljust(8)
    num = 0
    for c in name:
        num = num * len(LETTERS) + LETTERS.index(c)
    values = dict(version=VERSION, host=num, ip=int(ipaddress.IPv4Address(ip or "0.0.0.0")),
                  mac=int(mac.replace(":", "") or "0", 16), when=min(max(0, int(when) - EPOCH), 2 ** 30 - 1), zero=0)
    bits = 0
    for size, field in FIELDS:
        bits = bits << size | values[field]
    word = bytes(a ^ b for a, b in zip(_protect(bits.to_bytes(DATA, "big")), MASK))
    flat = [bool(b >> 7 - i & 1) for b in word for i in range(8)]
    cols = [[True] * ROWS] + [flat[i:i + ROWS] for i in range(0, len(flat), ROWS)] + [[r % 2 == 0 for r in range(ROWS)]]
    return [[c[r] for c in cols] for r in range(ROWS)]


def decode(dots: list[list[bool]]) -> dict | None:
    """What encode() was given, plus 'repaired' bytes. None unless every check agrees."""
    flat = [dots[r][c] for c in range(1, COLS - 1) for r in range(ROWS)]
    word = bytes(sum(bool(v) << 7 - i for i, v in enumerate(flat[k:k + 8])) for k in range(0, len(flat), 8))
    fixed = _repair(bytes(a ^ b for a, b in zip(word, MASK)))
    if not fixed:
        return None
    bits, out = int.from_bytes(fixed[0], "big"), {}
    for size, field in reversed(FIELDS):
        out[field], bits = bits & (1 << size) - 1, bits >> size
    if out["version"] != VERSION or out["zero"] or out["host"] >= len(LETTERS) ** 8:
        return None
    num, name = out["host"], ""
    for _ in range(8):
        num, i = divmod(num, len(LETTERS))
        name = LETTERS[i] + name
    mac = f"{out['mac']:012x}"
    return dict(host=name.strip(), ip=str(ipaddress.IPv4Address(out["ip"])) if out["ip"] else "",
                mac=":".join(mac[i:i + 2] for i in range(0, 12, 2)) if out["mac"] else "",
                when=out["when"] + EPOCH, repaired=fixed[1])


def draw(dots: list[list[bool]]) -> list[str]:
    """Two dots per character, one above the other, so they come out about square."""
    return ["".join(" ▄▀█"[2 * a + b] for a, b in zip(dots[r], dots[r + 1])) for r in range(0, ROWS, 2)]
