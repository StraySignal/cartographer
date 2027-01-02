"""A turn on the spot, measured by a phone that lies on the laptop.

The laptop hears the device, the phone knows how far you turned. The body blocks what comes from behind, so
the loudest side is a rough direction. The phone app has the same sums, and both are tested with the same turns."""
from __future__ import annotations

import math
from bisect import bisect_left

SIDES = ("AHEAD", "AHEAD RIGHT", "RIGHT", "BEHIND RIGHT", "BEHIND", "BEHIND LEFT", "LEFT", "AHEAD LEFT")


def smooth(slices: list[list[int]]) -> list[float | None]:
    """Loudness of each slice of the turn, averaged with its neighbours."""
    out = []
    for i in range(len(slices)):
        near = [s for d in (-1, 0, 1) for s in slices[(i + d) % len(slices)]]
        out.append(sum(near) / len(near) if near else None)
    return out


def bearing(slices: list[list[int]]) -> tuple[str, float | None]:
    """Where it was loudest after a full turn: (words, angle clockwise from the start)."""
    if sum(bool(b) for b in slices) < len(slices) / 2:
        return "TOO QUIET", None
    around = smooth(slices)
    level = [v for v in around if v is not None]
    if max(level) - min(level) < 6:
        return "NOT CLEAR", None
    # the middle of everything nearly as loud as the loudest slice
    x = y = 0.0
    for i, v in enumerate(around):
        if v is not None and (w := max(0.0, v - max(level) + 6)):
            an = (i + 0.5) / len(slices) * math.tau
            x, y = x + w * math.cos(an), y + w * math.sin(an)
    if math.hypot(x, y) < 1:
        return "NOT CLEAR", None
    an = math.atan2(y, x) % math.tau
    return SIDES[round(an / math.tau * 8) % 8], an


class AngleTrack:
    """The phone's angle over time, in degrees clockwise."""
    GAP = 0.4                                      # readings further apart have a hole that must not be guessed over

    def __init__(self):
        self.times: list[float] = []
        self.turns: list[float] = []               # total turn, not wrapped at 360

    def add(self, when: float, degrees: float) -> None:
        if not (math.isfinite(when) and math.isfinite(degrees)) or self.times and when <= self.times[-1]:
            return
        before = self.turns[-1] if self.turns else degrees
        self.times.append(when)
        self.turns.append(before + math.remainder(degrees - before, 360))    # the short way round
        if len(self.times) > 12000:
            del self.times[:2000], self.turns[:2000]

    def turned(self, when: float) -> float | None:
        """Total turn at a moment. None unless there are close readings on both sides."""
        i = bisect_left(self.times, when)
        if i < len(self.times) and self.times[i] == when:
            return self.turns[i]
        if not 0 < i < len(self.times) or self.times[i] - self.times[i - 1] > self.GAP:
            return None
        part = (when - self.times[i - 1]) / (self.times[i] - self.times[i - 1])
        return self.turns[i - 1] + (self.turns[i] - self.turns[i - 1]) * part


class Turn:
    BINS, FULL = 24, 345                           # slices of the circle; degrees that count as all the way round
    PATIENCE = 3.0                                 # how long a signal waits for an angle that is still on its way

    def __init__(self, start: float):
        self.start, self.began, self.finished = start, None, None
        self.waiting: list[tuple[float, int]] = []
        self.slices: list[list[int]] = [[] for _ in range(self.BINS)]
        self.placed = self.lost = 0
        self.furthest = 0.0

    def heard(self, when: float, dbm: int) -> None:
        if when >= self.start and -127 < dbm < 0:
            self.waiting.append((when, dbm))

    @property
    def done(self) -> float:
        return min(1.0, self.furthest / self.FULL)

    def answer(self, track: AngleTrack, now: float) -> tuple[str, float | None] | None:
        """Gives every signal its angle, waits for late ones, and answers once the circle is closed. None until then."""
        newest = track.times[-1] if track.times else 0.0
        if self.began is None:
            self.began = track.turned(self.start)
            if self.began is None and newest > self.start:
                self.began = track.turns[-1]
        if self.began is not None and self.finished is None and newest > self.start:
            self.furthest = max(self.furthest, abs(track.turns[-1] - self.began))
            if self.furthest >= self.FULL:
                self.finished = newest
        still = []
        for when, dbm in self.waiting:
            if self.finished is not None and when > self.finished:
                continue
            at = track.turned(when) if self.began is not None else None
            if at is not None:
                self.slices[int((at - self.began) % 360 / 360 * self.BINS) % self.BINS].append(dbm)
                self.placed += 1
            elif now - when < self.PATIENCE:
                still.append((when, dbm))
            else:
                self.lost += 1
        self.waiting = still
        if self.finished is None or still:
            return None
        if self.lost * 4 > self.placed + self.lost:    # over a quarter without an angle: do not guess
            return "CAN'T TELL", None
        return bearing(self.slices)
