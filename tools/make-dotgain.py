#!/usr/bin/env python3
"""Build dot-gain compensation curves from measured tone responses.

Reads a raw measurement (tests/data/dotgain-*.json: mean scanner grey per
patch of 11-step ramps printed with each halftone at linear coverage) and
optionally a calibration scan made with earlier curves (tests/hw/
calibration.py measure) together with those curves' header. All points are
merged into one response per halftone (coverage -> printed darkness),
made monotone, fitted and inverted into src/dotgain.h: for every halftone
a 256-entry table mapping the wanted printed darkness to ink coverage.

Usage: make-dotgain.py RAW.json [CALIBRATION.json PREVIOUS_dotgain.h] > src/dotgain.h
"""
import bisect
import json
import sys

MODES = [("HT_PHOTO", "Photo"), ("HT_TEXT", "Text"),
         ("HT_GRAPHICS", "Graphics"), ("HT_DIFFUSION", "Diffusion")]


def pchip(xs, ys):
    """Monotone cubic (Fritsch-Carlson) interpolant of increasing data."""
    n = len(xs)
    h = [xs[i + 1] - xs[i] for i in range(n - 1)]
    d = [(ys[i + 1] - ys[i]) / h[i] for i in range(n - 1)]
    m = [0.0] * n
    m[0], m[-1] = d[0], d[-1]
    for i in range(1, n - 1):
        if d[i - 1] * d[i] <= 0:
            m[i] = 0.0
        else:
            w1, w2 = 2 * h[i] + h[i - 1], h[i] + 2 * h[i - 1]
            m[i] = (w1 + w2) / (w1 / d[i - 1] + w2 / d[i])

    def f(x):
        if x <= xs[0]:
            return ys[0]
        if x >= xs[-1]:
            return ys[-1]
        i = min(bisect.bisect_right(xs, x) - 1, n - 2)
        t = (x - xs[i]) / h[i]
        h00 = (1 + 2 * t) * (1 - t) ** 2
        h10 = t * (1 - t) ** 2
        h01 = t * t * (3 - 2 * t)
        h11 = t * t * (t - 1)
        return (h00 * ys[i] + h10 * h[i] * m[i] + h01 * ys[i + 1] +
                h11 * h[i] * m[i + 1])
    return f


def isotonic(points):
    """Pool-adjacent-violators: least-squares non-decreasing fit."""
    blocks = []  # [sum_x, sum_y, n]
    for x, y in sorted(points):
        blocks.append([x, y, 1])
        while len(blocks) > 1 and blocks[-2][1] / blocks[-2][2] > blocks[-1][1] / blocks[-1][2]:
            x2, y2, n2 = blocks.pop()
            blocks[-1][0] += x2
            blocks[-1][1] += y2
            blocks[-1][2] += n2
    return [(b[0] / b[2], b[1] / b[2]) for b in blocks]


def response(points):
    """Monotone response coverage -> darkness through (0,0) and (1,1)."""
    pts = [(c, min(1.0, max(0.0, d))) for c, d in points if 0 < c < 1]
    fit = isotonic(pts)
    merged = []  # merge points closer than 0.02 in coverage
    for c, d in fit:
        if merged and c - merged[-1][0] < 0.02:
            pc, pd, n = merged[-1]
            merged[-1] = ((pc * n + c) / (n + 1), (pd * n + d) / (n + 1), n + 1)
        else:
            merged.append((c, d, 1))
    xs = [0.0] + [m[0] for m in merged] + [1.0]
    ys = [0.0] + [m[1] for m in merged] + [1.0]
    for i in range(1, len(ys)):  # strictly increasing by a hair
        ys[i] = max(ys[i], ys[i - 1] + 1e-4)
    top = ys[-1]
    return pchip(xs, [y / top for y in ys])


def curve(points):
    f = response(points)
    table = []
    for i in range(256):
        want = i / 255
        lo, hi = 0.0, 1.0
        for _ in range(40):  # bisection: smallest coverage reaching `want`
            mid = (lo + hi) / 2
            if f(mid) < want:
                lo = mid
            else:
                hi = mid
        table.append(min(255, max(0, round(hi * 255))))
    table[0], table[255] = 0, 255
    for i in range(1, 256):
        table[i] = max(table[i], table[i - 1])
    return table


def darkness(white, black, grey):
    return [(white - g) / (white - black) for g in grey]


def read_header(path):
    import re
    text = open(path).read()
    tables = re.findall(r"\{\s*\n((?:\s+\d+,)+)\s*\n\s*\}", text)
    return [list(map(int, re.findall(r"\d+", t))) for t in tables]


def main():
    raw = json.load(open(sys.argv[1]))
    points = {name: [] for _, name in MODES}
    for _, name in MODES:  # raw ramps: coverage = input
        greys = raw["scan_grey"].get(name + " raw", raw["scan_grey"].get(name))
        if greys is None:
            sys.exit("%s: no ramp for %s" % (sys.argv[1], name))
        d = darkness(raw["paper_white"], raw["solid_black"], greys)
        n = len(d) - 1
        points[name] += [(k / n, v) for k, v in enumerate(d)]
    sources = [sys.argv[1].split("/")[-1]]
    if len(sys.argv) >= 4:
        cal = json.load(open(sys.argv[2]))
        prev = read_header(sys.argv[3])
        w, b = cal["paper_white"], cal["solid_black"]
        n = len(cal["input_percent"]) - 1
        for idx, (_, name) in enumerate(MODES):
            if name in cal["scan_grey"]:  # corrected rows: coverage = old curve
                for k, v in enumerate(darkness(w, b, cal["scan_grey"][name])):
                    t = round(255 * k / n)
                    points[name].append((prev[idx][t] / 255, v))
            if name + " raw" in cal["scan_grey"]:
                for k, v in enumerate(darkness(w, b, cal["scan_grey"][name + " raw"])):
                    points[name].append((k / n, v))
        sources.append(sys.argv[2].split("/")[-1])
    out = sys.stdout
    out.write("/*\n * Dot-gain compensation, generated by tools/make-dotgain.py from\n"
              " * %s.\n *\n * %s\n *\n * SPDX-License-Identifier: GPL-3.0-or-later\n */\n"
              % (" + ".join(sources), "Wanted printed darkness (0-255) -> ink "
                 "coverage handed to the halftone."))
    out.write("#ifndef RICOH_DOTGAIN_H\n#define RICOH_DOTGAIN_H\n\n#include <stdint.h>\n\n")
    out.write("/* Indexed by ht_kind_t (HT_PHOTO .. HT_DIFFUSION). */\n")
    out.write("static const uint8_t ricoh_dotgain[4][256] = {\n")
    for const, name in MODES:
        t = curve(points[name])
        out.write("    /* %s */\n    {" % const)
        for i, v in enumerate(t):
            if i % 16 == 0:
                out.write("\n     ")
            out.write(" %3d," % v)
        out.write("\n    },\n")
    out.write("};\n\n#endif\n")


if __name__ == "__main__":
    main()
