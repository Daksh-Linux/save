#!/usr/bin/env python3
"""Draws save's app icons. Standard library only - run it to rebuild icons/.

    python3 make_icons.py

The mark is a coin with a pause symbol knocked out of it, which is the whole
product in one shape: money, held. A wordmark would be unreadable at the 48px
a home screen actually renders, and a dollar sign would say "finance app"
rather than what this one does.

Everything is drawn 4x oversampled and averaged down, because these are round
shapes on a small canvas and hard pixel edges would look obviously homemade.
Icons are full-bleed rather than pre-rounded: `maskable` means the platform
applies its own mask (circle on Android, squircle on iOS), so the art has to
fill the square and keep anything important inside the middle 80%.
"""

import math
import os
import struct
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "icons")

BG = (0x16, 0x16, 0x1D)          # --ink, so the PWA splash matches the app
COIN = (0x98, 0xBB, 0x6C)        # --green, the colour money-kept is shown in
RING = (0x7E, 0x9C, 0xD8)        # --blue, a thin outer ring for a bit of depth

SS = 4                # supersampling factor per axis
COIN_R = 0.335        # coin radius as a fraction of the canvas
RING_R = 0.375        # outer ring radius
BAR_W = 0.072         # one pause bar's width
BAR_H = 0.300         # bar height, tip to tip
BAR_GAP = 0.070       # space between the two bars

# RING_R stays under 0.40, keeping the whole mark inside the middle 80% that a
# maskable icon is allowed to rely on.


def capsule(px, py, cx, cy, half_h, radius):
    """Distance from a point to a vertical capsule (a rounded-end bar)."""
    dy = abs(py - cy) - half_h
    dy = max(dy, 0.0)
    return math.hypot(px - cx, dy) - radius


def color_at(x, y, size):
    """Colour of the image at a point, in canvas coordinates."""
    cx = cy = size / 2.0
    dist = math.hypot(x - cx, y - cy)

    if dist > RING_R * size:
        return BG

    # The two pause bars are knocked straight out to the background, not drawn
    # in a darker green: on a small icon a hole reads as a shape far more
    # clearly than a low-contrast overlay does.
    half_h = BAR_H * size / 2.0
    radius = BAR_W * size / 2.0
    offset = (BAR_GAP + BAR_W) * size / 2.0
    for bar_cx in (cx - offset, cx + offset):
        if capsule(x, y, bar_cx, cy, half_h - radius, radius) <= 0:
            return BG

    return COIN if dist <= COIN_R * size else RING


def render(size):
    rows = []
    inv = 1.0 / (SS * SS)
    for py in range(size):
        row = bytearray()
        for px in range(size):
            r = g = b = 0
            for sy in range(SS):
                y = py + (sy + 0.5) / SS
                for sx in range(SS):
                    x = px + (sx + 0.5) / SS
                    c = color_at(x, y, size)
                    r += c[0]; g += c[1]; b += c[2]
            row += bytes((int(r * inv + 0.5), int(g * inv + 0.5), int(b * inv + 0.5)))
        rows.append(row)
    return rows


def write_png(path, size, rows):
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    # filter byte 0 (None) in front of every scanline - these are flat colour
    # fields, so a smarter filter would buy almost nothing
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)
    return len(png)


def main():
    os.makedirs(OUT, exist_ok=True)
    for size in (192, 512):
        path = os.path.join(OUT, "%d.png" % size)
        written = write_png(path, size, render(size))
        print("wrote %s (%d x %d, %d bytes)" % (path, size, size, written))


if __name__ == "__main__":
    main()
