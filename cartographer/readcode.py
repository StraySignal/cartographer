"""Read the dot code back from a photo or screenshot of Cartographer. Not part of the normal install:

    uv run --with opencv-python-headless python -m cartographer.readcode photo.jpg

If it cannot find the code by itself, give the rough corners of the dots in pixels, starting top
left and going clockwise:  --at 1200,40 1600,44 1599,80 1199,75"""
from __future__ import annotations

import argparse
import sys
import time

import cv2
import numpy as np

from . import code

DOT = 12                                            # pixels per dot row after straightening


def strips(img: np.ndarray):
    """Corners of the wide lime bands in the picture, biggest first. Only the right end has to be exact."""
    f = img.astype(np.float32)
    b, g, r = f[..., 0], f[..., 1], f[..., 2]
    lime = ((g > 90) & (g - b > 0.35 * g) & (r > 0.45 * g) & (r < 1.08 * g)).astype(np.uint8)
    for part in (90, 45, 25):
        w = max(3, img.shape[1] // part)
        solid = cv2.morphologyEx(lime, cv2.MORPH_CLOSE, np.ones((max(3, w // 4), w), np.uint8))
        found, _ = cv2.findContours(solid, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        for c in sorted(found, key=cv2.contourArea, reverse=True)[:4]:
            (_, (a, h), _) = cv2.minAreaRect(c)
            if min(a, h) < 8 or max(a, h) < 5 * min(a, h):
                continue
            hull = cv2.approxPolyDP(cv2.convexHull(c), 0.12 * min(a, h), True)[:, 0].astype(np.float32)
            n = len(hull)
            if n < 4:
                continue
            sides = sorted(range(n), key=lambda i: -np.linalg.norm(hull[(i + 1) % n] - hull[i]))[:2]
            lines = [sorted((hull[i], hull[(i + 1) % n]), key=lambda p: p[0]) for i in sides]
            top, bottom = sorted(lines, key=lambda l: l[0][1] + l[1][1])
            left = max(top[0][0], bottom[0][0])
            on = lambda l, x: l[0] + (l[1] - l[0]) * ((x - l[0][0]) / max(1e-3, l[1][0] - l[0][0]))
            yield np.float32([on(top, left), top[1], bottom[1], on(bottom, left)])


def flatten(img: np.ndarray, quad: np.ndarray, pad: float = 0.0) -> np.ndarray:
    """The four-cornered area as a level grey picture, code.ROWS * DOT high."""
    tl, tr, br, bl = quad
    long = (np.linalg.norm(tr - tl) + np.linalg.norm(br - bl)) / 2
    high = (np.linalg.norm(bl - tl) + np.linalg.norm(br - tr)) / 2
    h, extra = code.ROWS * DOT, int(pad * DOT)
    w = max(8, int(long / high * h))
    to = np.float32([[extra, extra], [extra + w, extra], [extra + w, extra + h], [extra, extra + h]])
    m = cv2.getPerspectiveTransform(quad, to)
    flat = cv2.warpPerspective(img, m, (w + 2 * extra, h + 2 * extra), flags=cv2.INTER_AREA, borderMode=cv2.BORDER_REPLICATE)
    return cv2.blur(flat[..., 1].astype(np.float32), (DOT // 3, DOT // 3))     # green: brightest in lime, black in ink


def search(flat: np.ndarray, starts, ends, tops, heights) -> dict | None:
    """Try every placing of the grid, the ones whose guide columns look right first."""
    tries = []
    for top in tops:
        for high in heights:
            ys = np.clip(top + (np.arange(code.ROWS) + .5) * high / code.ROWS, 0, flat.shape[0] - 1).astype(int)
            for e in ends:
                for s in starts(e):
                    step = (e - s) / code.COLS
                    xs = (s + (np.arange(code.COLS) + .5) * step).astype(int)
                    if xs[0] < 0 or xs[-1] >= flat.shape[1]:
                        continue
                    v = flat[np.ix_(ys, xs)]
                    # the solid column is dark, the last one alternates, both have lime outside
                    side = [min(max(int(x), 0), flat.shape[1] - 1) for x in (s - step / 2, e + step / 2)]
                    light = np.concatenate([v[1::2, -1], flat[ys, side[0]], flat[ys, side[1]]]).mean()
                    dark = np.concatenate([v[:, 0], v[::2, -1]]).mean()
                    if light - dark > 15:
                        tries.append((light - dark, len(tries), v, (light + dark) / 2))
    tries.sort(key=lambda t: (-t[0], t[1]))
    for _, _, v, middle in tries[:4000]:
        near = cv2.blur(v, (9, 5), borderType=cv2.BORDER_REFLECT)              # for glare and shadows
        for cut in (middle, near):
            if got := code.decode((v < cut).tolist()):
                return got
    return None


def read(img: np.ndarray, corners: np.ndarray | None = None) -> dict | None:
    if corners is not None:
        flat, pad = flatten(img, corners, 3), 3 * DOT
        w, h, near = flat.shape[1] - 2 * pad, flat.shape[0] - 2 * pad, np.arange(-1.5, 1.6, .25) * DOT
        return search(flat, lambda e: pad + near, pad + w + near, pad + np.arange(-1, 1.1, .25) * DOT, [h, h * .93, h * 1.07])
    for quad in strips(img):
        flat = flatten(img, quad)
        wide, h = flat.shape[1], flat.shape[0]
        # the code ends one character before the strip does, and a character is .35 to .65 as wide as high
        if got := search(flat, lambda e: e - np.arange(.68, 1.32, .012) * code.COLS * DOT,
                         wide - np.arange(-.2, 2.2, .3) * DOT, np.array([0, -.04, .04]) * h, [h, h * .95, h * 1.05]):
            return got
    return None


def main() -> int:
    ap = argparse.ArgumentParser(prog="readcode", description="Read who took a scan from a picture of Cartographer")
    ap.add_argument("picture")
    ap.add_argument("--at", nargs=4, metavar="X,Y", help="corners of the dots, clockwise from the top left")
    a = ap.parse_args()
    img = cv2.imread(a.picture)
    if img is None:
        ap.error(f"cannot open {a.picture}")
    got = read(img, np.float32([p.split(",") for p in a.at]) if a.at else None)
    if not got:
        print("No readable code found. Try a sharper or closer picture, or --at with its corners.", file=sys.stderr)
        return 1
    print(f"Computer  {got['host'] or '?'}\nIP        {got['ip'] or 'offline'}\nMAC       {got['mac'] or 'none'}")
    print(f"Started   {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(got['when']))}")
    print(f"Repaired  {got['repaired']} of {code.DATA + code.SPARE} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
