#!/usr/bin/env python3
"""Test suite for the Ricoh SP 1xx driver (run via `make test`).

Exercises the DDST encoder through build/ddst-encode with synthetic pages,
validates every stream with tests/ddst_decode.py, checks the PPDs with
cupstestppd and, when cupsfilter is available, runs the real CUPS chain.
"""
import http.client
import importlib.machinery
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(ROOT, "build")
ENCODER = os.path.join(BUILD, "ddst-encode")
FILTER = os.path.join(BUILD, "rastertoricohddst")
sys.path.insert(0, os.path.join(ROOT, "tests"))
import ddst_decode  # noqa: E402


def pgm(width, height, pixel):
    rows = bytearray()
    for y in range(height):
        rows += bytes(pixel(x, y) for x in range(width))
    return b"P5\n%d %d\n255\n" % (width, height) + bytes(rows)


def pbm(width, height, black):
    stride = (width + 7) // 8
    rows = bytearray(stride * height)
    for y in range(height):
        for x in range(width):
            if black(x, y):
                rows[y * stride + x // 8] |= 0x80 >> (x % 8)
    return b"P4\n%d %d\n" % (width, height) + bytes(rows)


def ppm(width, height, pixel):
    rows = bytearray()
    for y in range(height):
        for x in range(width):
            rows += bytes(pixel(x, y))
    return b"P6\n%d %d\n255\n" % (width, height) + bytes(rows)


# Small sheets keep the suite fast: A6 at 600 dpi is 2480 x 3496.
A6 = (int(105 / 25.4 * 600 + 0.5), int(148 / 25.4 * 600 + 0.5))


def a6_page(level):
    w, h = A6
    # A flat patch of `level` grey plus a black bar, rest white.
    def px(x, y):
        if 200 <= y < 260:
            return 0
        if 400 <= y < 1400 and 200 <= x < 2200:
            return level
        return 255
    return _fast_pgm(w, h, px)


def _fast_pgm(w, h, px):
    # Rows are constant along x outside a few spans: build row templates.
    cache = {}
    out = bytearray()
    for y in range(h):
        key = tuple(px(x, y) for x in (0, 200, 2199, 2200))
        if key not in cache:
            cache[key] = bytes(px(x, y) for x in range(w))
        out += cache[key]
    return b"P5\n%d %d\n255\n" % (w, h) + bytes(out)


def run_encoder(data, *args, env=None):
    r = subprocess.run([ENCODER, *args], input=data, capture_output=True,
                       env=env)
    if r.returncode != 0:
        raise AssertionError("ddst-encode failed: %s" % r.stderr.decode())
    return r.stdout


def decode(stream, pbm_dir=None):
    job, pages, _ = ddst_decode.parse(stream)
    problems = []
    with tempfile.TemporaryDirectory() as tmp:
        dots = []
        for i, page in enumerate(pages, 1):
            dots.append(ddst_decode.check_page(i, page, pbm_dir or tmp,
                                               problems))
    if problems:
        raise AssertionError("; ".join(problems))
    return job, pages, dots


class ToneCurve(unittest.TestCase):
    """Python model of rxeg2io.dll 0x40a05550 (see print-stream.md)."""

    @staticmethod
    def model(contrast, brightness):
        kb = (brightness + 50) / 100 * 2 - 1
        kb = kb / (1.001 - abs(kb))
        g = 1 / (kb + 1) if kb >= 0 else 1 - kb
        kc = (contrast + 50) / 100 * 2 - 1
        kc = kc / (1.001 - abs(kc))
        lut = [0] * 256
        lut[255] = 255
        for i in range(1, 255):
            x = math.pow(i / 255, g) * 2 - 1
            y = ((kc + 1) * x / (abs(x) * kc + 1)) if kc > 0 else \
                x / ((1 - abs(x)) * abs(kc) + 1)
            lut[i] = int((y + 1) * 255 * 0.5 + 0.5)
        return lut

    def test_identity_at_defaults(self):
        self.assertEqual(self.model(0, 0), list(range(256)))

    def test_c_matches_vendor_model(self):
        for c in range(-50, 51, 10):
            for b in range(-50, 51, 10):
                r = subprocess.run([ENCODER, "-L", "%d,%d" % (c, b)],
                                   capture_output=True, text=True, check=True)
                got = [int(v) for v in r.stdout.split()]
                self.assertEqual(got, self.model(c, b), (c, b))

    def test_brightness_changes_density(self):
        page = a6_page(128)
        _, _, normal = decode(run_encoder(page, "-s", "297.6x419.5", "-N"))
        _, _, light = decode(run_encoder(page, "-s", "297.6x419.5", "-N", "-b", "30"))
        _, _, dark = decode(run_encoder(page, "-s", "297.6x419.5", "-N", "-b", "-30"))
        self.assertLess(light[0], normal[0])
        self.assertGreater(dark[0], normal[0])


class Stream(unittest.TestCase):
    def test_a6_structure_and_l0(self):
        job, pages, dots = decode(run_encoder(a6_page(128), "-T", "t", "-U", "u"))
        self.assertEqual(job["COMPRESS"], "JBIG")
        self.assertEqual(job["USERNAME"], "u")
        f = pages[0]["fields"]
        self.assertEqual(f["PAPER"], "A6")
        self.assertEqual((f["PAPERWIDTH"], f["PAPERLENGTH"]), ("2480", "3496"))
        self.assertEqual(f["MEDIATYPE"], "PLAINRECYCLE")
        self.assertEqual(f["MEDIASOURCE"], "TRAY1")
        self.assertGreater(dots[0], 0)

    def test_media_and_source_names(self):
        for media, pjl in (("Plain", "PAPER"), ("Recycle", "RECYCLE"),
                           ("Thick", "CARDSTOCK"), ("Thin", "THIN")):
            _, pages, _ = decode(run_encoder(a6_page(255), "-m", media,
                                             "-i", "Manual"))
            self.assertEqual(pages[0]["fields"]["MEDIATYPE"], pjl)
            self.assertEqual(pages[0]["fields"]["MEDIASOURCE"], "MANUALFEED")

    def test_custom_size(self):
        # Hagaki 100 x 148 mm is not in the vendor table -> CUSTOM.
        w, h = round(100 / 25.4 * 600), round(148 / 25.4 * 600)
        data = _fast_pgm(w, h, lambda x, y: 0 if y < 100 else 255)
        _, pages, _ = decode(run_encoder(data))
        self.assertEqual(pages[0]["fields"]["PAPER"], "CUSTOM")
        self.assertEqual(pages[0]["fields"]["PAPERWIDTH"], str(round(100000 / 25.4 * 0.6)))

    def test_rejects_oversize(self):
        w, h = round(230 / 25.4 * 600), round(300 / 25.4 * 600)
        r = subprocess.run([ENCODER], input=_fast_pgm(w, h, lambda x, y: 255),
                           capture_output=True)
        self.assertNotEqual(r.returncode, 0)

    def test_1200x600(self):
        w, h = A6[0] * 2, A6[1]
        data = _fast_pgm(w, h, lambda x, y: 100 if 400 <= y < 600 else 255)
        _, pages, _ = decode(run_encoder(data, "-r", "1200"))
        f = pages[0]["fields"]
        self.assertEqual(f["RESOLUTION"], "1200")
        self.assertEqual(f["PAPERWIDTH"], str((4134 * 1200 + 500) // 1000))

    def test_bilevel_and_rgb_input(self):
        w, h = A6
        _, _, dots = decode(run_encoder(pbm(w, h, lambda x, y: y < 10)))
        self.assertEqual(dots[0], 10 * w)
        data = ppm(w // 8, h // 8, lambda x, y: (0, 0, 0))
        # A tiny RGB page is padded onto a custom-size sheet? No: too small.
        r = subprocess.run([ENCODER], input=data, capture_output=True)
        self.assertNotEqual(r.returncode, 0)
        rgb = ppm(w, 50, lambda x, y: (0, 0, 0))
        _, pages, dots = decode(run_encoder(rgb, "-s", "297.6x419.5"))
        self.assertEqual(dots[0], 50 * w)

    def test_toner_save_halves_dots(self):
        _, _, normal = decode(run_encoder(a6_page(0)))
        _, _, saved = decode(run_encoder(a6_page(0), "-t"))
        self.assertAlmostEqual(saved[0] / normal[0], 0.53, delta=0.05)

    def test_halftones_are_tone_accurate(self):
        # Without tone correction every halftone reproduces the ink level.
        patch = (2200 - 200) * (1400 - 400)
        for kind in ("Photo", "Text", "Graphics", "Diffusion"):
            _, _, base = decode(run_encoder(a6_page(255), "-h", kind, "-N"))
            _, _, half = decode(run_encoder(a6_page(128), "-h", kind, "-N"))
            coverage = (half[0] - base[0]) / patch
            self.assertAlmostEqual(coverage, 127 / 255, delta=0.02, msg=kind)

    def test_tone_correction_follows_measured_curve(self):
        # 50 % grey is printed with less coverage to offset dot gain
        # (src/dotgain.h, measured on an SP 112SU); solids stay solid.
        patch = (2200 - 200) * (1400 - 400)
        _, _, base = decode(run_encoder(a6_page(255)))
        _, _, half = decode(run_encoder(a6_page(128)))
        _, _, solid = decode(run_encoder(a6_page(0)))
        self.assertAlmostEqual((half[0] - base[0]) / patch, 0.43, delta=0.03)
        self.assertEqual(solid[0] - base[0], patch)
        # Black-and-white mode takes no curve: ink 140 stays above the 50 %
        # threshold (the Photo curve would pull it below).
        _, _, bw = decode(run_encoder(a6_page(115), "-h", "Threshold"))
        self.assertEqual(bw[0] - base[0], patch)

    def test_chunking(self):
        w, h = A6
        noise = _noise_pgm(w, h)
        _, pages, _ = decode(run_encoder(noise, "-h", "Diffusion"))
        sizes = [len(c) for c in pages[0]["chunks"]]
        self.assertGreater(len(sizes), 2)
        self.assertEqual(sizes[0], 65556)
        self.assertTrue(all(s == 65536 for s in sizes[1:-1]))


def _noise_pgm(w, h):
    import random
    rnd = random.Random(1)
    row = bytes(rnd.randrange(256) for _ in range(w * 8))
    out = bytearray()
    for y in range(h):
        out += row[(y % 8) * w:(y % 8 + 1) * w]
    return b"P5\n%d %d\n255\n" % (w, h) + bytes(out)


class Jobs(unittest.TestCase):
    def pages(self, n):
        return b"".join(a6_page(255 - 40 * i) for i in range(n))

    def test_blank_pages_skipped(self):
        blank = _fast_pgm(*A6, lambda x, y: 255)
        data = a6_page(128) + blank + a6_page(128)
        _, pages, _ = decode(run_encoder(data, "-B"))
        self.assertEqual(len(pages), 2)

    def test_all_blank_prints_nothing(self):
        blank = _fast_pgm(*A6, lambda x, y: 255)
        out = run_encoder(blank, "-B")
        self.assertEqual(out, b"")

    def test_hardware_copies_uncollated(self):
        _, pages, _ = decode(run_encoder(self.pages(2), "-n", "3", "-u"))
        self.assertEqual([p["fields"]["COPIES"] for p in pages], ["3", "3"])

    def test_collated_copies_replayed(self):
        _, pages, dots = decode(run_encoder(self.pages(2), "-n", "2"))
        self.assertEqual(len(pages), 4)
        self.assertEqual(dots[:2], dots[2:])

    def test_cut_stream_is_ended_cleanly(self):
        # A job cut anywhere (cancel, cable) is ended by pjl_finish so the
        # printer does not read the next job as image data.
        tool = os.path.join(BUILD, "test", "pjlfinish")
        stream = run_encoder(a6_page(64) + a6_page(200))
        header_end = stream.index(b"@PJL SET IMAGELEN=")
        chunk_start = stream.index(b"\n", header_end) + 1
        cuts = [5, header_end + 7, chunk_start + 100,
                stream.index(b"PAGESTATUS=END") + 20,  # between the pages
                len(stream) - 3, len(stream)]
        for cut in cuts:
            r = subprocess.run([tool, str(cut)], input=stream,
                               capture_output=True)
            self.assertEqual(r.returncode, 0, cut)
            out = r.stdout
            self.assertTrue(out.startswith(stream[:cut]), cut)
            if cut < stream.index(b"\n") + 1:  # the job never started
                self.assertEqual(out, stream[:cut] + b"\r\n")
                continue
            before_eoj = cut <= stream.index(b"@PJL EOJ")
            self.assertEqual(out.count(b"@PJL EOJ"), 1, cut)
            self.assertEqual(out.count(b"PAGESTATUS=START"),
                             out.count(b"PAGESTATUS=END"), cut)
            # Framing: every IMAGELEN chunk complete, the job closed last.
            pos, lines = 0, []
            while pos < len(out):
                end = out.index(b"\n", pos) + 1
                line = out[pos:end]
                lines.append(line.strip())
                pos = end
                if line.startswith(b"@PJL SET IMAGELEN="):
                    pos += int(line[18:].strip())
            self.assertEqual(pos, len(out), cut)
            if before_eoj:  # (after EOJ the printer has closed the job)
                self.assertEqual(lines[-2:], [b"@PJL EOJ", b"\x1b%-12345X"], cut)

    def test_cut_stream_finish_resumes(self):
        # A printer that stops taking data leaves the end of a cut job half
        # sent; pjl_finish carries on later, and the printer gets the same
        # bytes as from one uninterrupted finish.
        tool = os.path.join(BUILD, "test", "pjlfinish")
        stream = run_encoder(a6_page(64) + a6_page(200))

        def finish(cut, *step):
            r = subprocess.run([tool, str(cut)] + [str(s) for s in step],
                               input=stream, capture_output=True)
            self.assertEqual(r.returncode, 0, (cut, step))
            self.assertTrue(r.stdout.startswith(stream[:cut]), (cut, step))
            return r.stdout

        eoj = stream.index(b"@PJL EOJ")
        uel = stream.index(b"\x1b%-12345X\r\n", eoj)
        cuts = set(range(0, 400)) | set(range(eoj - 120, len(stream) + 1))
        for mark in (stream.index(b"PAGESTATUS=END"),
                     stream.index(b"PAGESTATUS=START", stream.index(b"PAGESTATUS=END"))):
            cuts |= set(range(mark - 80, mark + 80))
        cuts |= set(range(0, len(stream), 997))
        for cut in sorted(cuts):
            whole = finish(cut)
            for step in (1, 7):
                self.assertEqual(finish(cut, step), whole, (cut, step))
        # Cut after EOJ: the closing UEL still goes out, completed if split.
        for cut in (uel, uel + 4, len(stream) - 1, len(stream)):
            self.assertEqual(finish(cut), stream, cut)

    def test_cut_stream_odd_lines(self):
        tool = os.path.join(BUILD, "test", "pjlfinish")

        def finish(data, *step):
            r = subprocess.run([tool, str(len(data))] + [str(s) for s in step],
                               input=data, capture_output=True)
            self.assertEqual(r.returncode, 0, step)
            return r.stdout[len(data):]

        # A title holding a page marker opens no page: only the job ends.
        header = (b"\x1b%-12345X@PJL\r\n@PJL SET TIMESTAMP=2026/11/27 10:00:00\r\n"
                  b"@PJL SET FILENAME=PAGESTATUS=START list\r\n")
        self.assertEqual(finish(header), b"@PJL EOJ\r\n\x1b%-12345X\r\n")
        # A line longer than the tracker keeps, cut after its CR: resuming
        # must not send the CR twice.
        long_line = header + b"@PJL COMMENT " + b"x" * 300 + b"\r"
        self.assertEqual(finish(long_line, 1), finish(long_line))
        self.assertTrue(finish(long_line).startswith(b"\n@PJL EOJ"))

    def test_manual_duplex_odd(self):
        _, pages, dots = decode(run_encoder(self.pages(3), "-d", "long"))
        self.assertEqual(len(pages), 4)
        self.assertEqual([p["flip"] for p in pages], [False, False, True, False])
        self.assertEqual(pages[3]["fields"].get("PURPOSE"),
                         "MANUALDUPLEXEMPTYPAPER")
        self.assertEqual(dots[3], 0)
        _, _, simplex = decode(run_encoder(self.pages(3)))
        self.assertEqual([dots[0], dots[2], dots[1]], simplex)

    def test_manual_duplex_copies(self):
        _, pages, _ = decode(run_encoder(self.pages(2), "-d", "long", "-n", "2"))
        self.assertEqual(len(pages), 4)
        self.assertEqual([p["flip"] for p in pages], [False, False, True, False])

    def test_single_page_duplex_is_simplex(self):
        _, pages, _ = decode(run_encoder(self.pages(1), "-d", "long"))
        self.assertEqual(len(pages), 1)
        self.assertFalse(pages[0]["flip"])

    def test_short_edge_back_rotated(self):
        w, h = A6
        top = _fast_pgm(w, h, lambda x, y: 0 if y < 100 else 255)
        _, pages, _ = decode(run_encoder(top + top, "-d", "short"),
                             pbm_dir=None)
        with tempfile.TemporaryDirectory() as tmp:
            decode(run_encoder(top + top, "-d", "short"), pbm_dir=tmp)
            back = open(os.path.join(tmp, "page-002.pbm"), "rb").read()
            pw, ph, bits = ddst_decode.parse_pbm(back)
            stride = (pw + 7) // 8
            self.assertEqual(bits[0], 0)  # top row white
            self.assertEqual(bits[(ph - 1) * stride], 0xFF)  # bottom row black


# "Scanned text" (RicohScanText, ddst-encode -S): synthetic scanned pages.
# A 5 x 7 stroke font: enough for glyph-like text without PIL.
_GLYPHS = {
    "C": (".####", "#....", "#....", "#....", "#....", "#....", ".####"),
    "D": ("####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."),
    "E": ("#####", "#....", "#....", "####.", "#....", "#....", "#####"),
    "H": ("#...#", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "L": ("#....", "#....", "#....", "#....", "#....", "#....", "#####"),
    "O": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "T": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."),
    "U": ("#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
}
_WORDS = "THE CODE HELD OUT TO CLOUDED HOTEL LET COLD DUET LODE".split()
A6_PT = "297.6x419.5"  # small pages are placed on an A6 sheet


class _Page:
    """A grey page (255 = white) built from rectangles and stroke text."""

    def __init__(self, w, h, bg=255, grain=0):
        self.w, self.h = w, h
        if grain:
            import random
            rnd = random.Random(7)
            row = bytes(max(0, min(255, bg + rnd.randint(-grain, grain)))
                        for _ in range(w * 7))
            self.px = bytearray()
            for y in range(h):
                o = (y % 7) * w
                self.px += row[o + (y * 13) % w:o + w] + row[o:o + (y * 13) % w]
        else:
            self.px = bytearray([bg]) * (w * h)
        self.cores = []  # stroke interiors: (x0, y0, x1, y1)

    def rect(self, x0, y0, x1, y1, v):
        x0, x1 = max(0, x0), min(self.w, x1)
        for y in range(max(0, y0), min(self.h, y1)):
            self.px[y * self.w + x0:y * self.w + x1] = bytes([v]) * (x1 - x0)

    def text(self, x0, y0, x1, y1, v, scale=6, pitch=None):
        """Lines of words in (x0, y0)-(x1, y1); returns the line tops."""
        pitch = pitch or 14 * scale
        tops, y, i = [], y0, 0
        while y + 7 * scale <= y1:
            x = x0
            while True:
                word = _WORDS[i % len(_WORDS)]
                width = len(word) * 6 * scale
                if x + width > x1:
                    break
                for c in word:
                    for gy, row in enumerate(_GLYPHS[c]):
                        for gx, bit in enumerate(row):
                            if bit == "#":
                                cx, cy = x + gx * scale, y + gy * scale
                                self.rect(cx, cy, cx + scale, cy + scale, v)
                                self.cores.append((cx + 1, cy + 1, cx + scale - 1,
                                                   cy + scale - 1))
                    x += 6 * scale
                x += 4 * scale
                i += 1
            tops.append(y)
            y += pitch
        return tops

    def pgm(self):
        return b"P5\n%d %d\n255\n" % (self.w, self.h) + bytes(self.px)

    def ppm(self):
        """The page in colour with the vendor grey (74 R + 155 G + 27 B) >> 8
        of the grey page but another green: (v + 40, v - 25, v + 40) up to
        215, (v + 3, v - 1, v) up to 252; the rest stays neutral."""
        tint = {v: bytes((v + 40, v - 25, v + 40) if 25 <= v <= 215 else
                         (v + 3, v - 1, v) if 215 < v <= 252 else (v, v, v))
                for v in range(256)}
        return (b"P6\n%d %d\n255\n" % (self.w, self.h) +
                b"".join(tint[v] for v in self.px))


class _Dots:
    """A decoded page: the printed dots (1 = toner)."""

    def __init__(self, pbm):
        self.w, self.h, self.bits = ddst_decode.parse_pbm(pbm)
        self.stride = (self.w + 7) // 8

    def count(self, x0, y0, x1, y1):
        b0, b1 = x0 // 8, (x1 + 7) // 8
        mask = ((1 << (x1 - x0)) - 1) << (b1 * 8 - x1)
        n = 0
        for y in range(y0, y1):
            o = y * self.stride
            v = int.from_bytes(self.bits[o + b0:o + b1], "big")
            n += (v & mask).bit_count()
        return n

    def share(self, rects):
        area = sum((x1 - x0) * (y1 - y0) for x0, y0, x1, y1 in rects)
        return sum(self.count(*r) for r in rects) / area

    def run(self, y, x0, x1):
        """Width of the printed run(s) on row y between x0 and x1."""
        return self.count(x0, y, x1, y + 1)

    def row_bits(self, y):
        o = y * self.stride
        return int.from_bytes(self.bits[o:o + self.stride], "big")


def scan_print(data, *args):
    """Encode `data` on an A6 sheet; the printed pages as _Dots."""
    stream = run_encoder(data, "-s", A6_PT, *args)
    with tempfile.TemporaryDirectory() as tmp:
        _, pages, dots = decode(stream, pbm_dir=tmp)
        out = []
        for i in range(len(pages)):
            with open(os.path.join(tmp, "page-%03d.pbm" % (i + 1)), "rb") as f:
                out.append(_Dots(f.read()))
    return pages, dots, out


def _no_stamp(stream):
    return re.sub(rb"@PJL SET TIMESTAMP=[^\r]*\r\n", b"", stream)


SCAN_LEVELS = ("Darker", "Bold", "Bolder")


class ScanText(unittest.TestCase):
    """RicohScanText: scanned pages print darker and bolder (src/scantext.c)."""

    @classmethod
    def setUpClass(cls):
        # Faded scan: grey 175 strokes on grainy 246 paper.
        p = _Page(1000, 700, 246, grain=4)
        cls.faded_tops = p.text(60, 60, 940, 640, 175)
        cls.faded = p

    def test_off_is_unchanged(self):
        page = a6_page(128) + self.faded.pgm()
        plain = run_encoder(page, "-s", A6_PT)
        for off in ("Off", "off", "OFF"):
            self.assertEqual(_no_stamp(run_encoder(page, "-s", A6_PT, "-S", off)),
                             _no_stamp(plain))
        for bad in ("On", "2", "Boldest", "darkest"):
            r = subprocess.run([ENCODER, "-S", bad], input=page,
                               capture_output=True)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertEqual(r.stdout, b"", bad)
        self.assertIn(b"-S LEVEL", r.stderr)

    def test_faded_text_prints_solid_on_white(self):
        p = self.faded
        # Paper: the gaps between the lines, 8+ px from any stroke.
        paper = [(40, t + 7 * 6 + 8, 960, t + 14 * 6 - 8)
                 for t in self.faded_tops[:-1]]
        paper.append((0, 0, 1000, 50))
        _, _, (off,) = scan_print(p.pgm())
        self.assertGreater(off.share(paper), 0.01)  # grey paper prints dots
        self.assertLess(off.share(p.cores), 0.75)  # grey strokes are screened
        for level in SCAN_LEVELS:
            _, _, (dots,) = scan_print(p.pgm(), "-S", level)
            self.assertGreater(dots.share(p.cores), 0.97, level)
            self.assertEqual(dots.share(paper), 0, level)

    def test_band_with_text_and_white_text_on_dark(self):
        p = _Page(1000, 900, 246, grain=3)
        p.rect(40, 80, 960, 360, 150)  # a mid-grey band ...
        p.text(80, 190, 920, 260, 30)  # ... with dark text
        band_cores = list(p.cores)
        p.cores = []
        p.rect(40, 480, 960, 780, 40)  # a dark box ...
        p.text(80, 590, 920, 660, 255)  # ... with white text
        white_cores = list(p.cores)
        band = [(60, 100, 940, 170), (60, 280, 940, 340)]
        box = [(60, 500, 940, 570), (60, 690, 940, 760)]
        for level in SCAN_LEVELS:
            _, _, (dots,) = scan_print(p.pgm(), "-S", level)
            self.assertTrue(0.25 <= dots.share(band) <= 0.70,
                            (level, dots.share(band)))
            self.assertGreater(dots.share(band_cores), 0.95, level)
            self.assertLess(dots.share(white_cores), 0.03, level)
            self.assertGreater(dots.share(box), 0.80, level)

    def test_blank_black_and_uniform_pages(self):
        w, h = 1000, 700
        blank = pgm(w, h, lambda x, y: 255)
        paper = _Page(w, h, 246, grain=4).pgm()  # an empty scanned page
        black = pgm(w, h, lambda x, y: 0)
        grey = pgm(w, h, lambda x, y: 128)
        _, base, _ = scan_print(paper + black + grey)
        self.assertGreater(base[0], 0)
        for level in SCAN_LEVELS:
            _, dots, _ = scan_print(blank + paper + black + grey, "-S", level)
            self.assertEqual(dots[:2], [0, 0], level)
            self.assertEqual(dots[2], w * h, level)
            # Mid-grey is not turned white or black wholesale.
            self.assertTrue(0.25 < dots[3] / (w * h) < 0.75, (level, dots[3]))
            self.assertEqual(dots[2:], base[1:], level)
            pages, _, _ = scan_print(blank + paper + black, "-S", level, "-B")
            self.assertEqual(len(pages), 1, level)
            self.assertEqual(run_encoder(paper, "-s", A6_PT, "-S", level, "-B"),
                             b"", level)

    def test_growth(self):
        for xres, k in ((600, 1), (1200, 2)):
            p = _Page(400 * k, 400)
            p.rect(200 * k, 50, 200 * k + 4 * k, 350, 0)  # 4 px at 600 dpi
            p.rect(60 * k, 200, 60 * k + 1, 201, 0)  # a lone speck
            widths = []
            for level in SCAN_LEVELS:
                _, _, (dots,) = scan_print(p.pgm(), "-r", str(xres), "-S", level)
                # (the median row: a near-white edge may print a stray dot)
                runs = sorted(dots.run(y, 150 * k, 250 * k)
                              for y in range(100, 300))
                widths.append(runs[len(runs) // 2])
                self.assertLessEqual(dots.count(50 * k, 190, 70 * k, 211), 1,
                                     (xres, level))
            # Darker keeps it, Bold adds 1 px a side, Bolder 2 (x2 at 1200).
            self.assertEqual(widths, [4 * k, 4 * k + 2 * k, 4 * k + 4 * k], xres)

    def test_levels_only_add_ink(self):
        # Bold and Bolder print a superset of Darker's dots (the Photo screen
        # is a threshold screen), and Darker adds none on the paper.
        p = _Page(900, 700, 240, grain=5)
        p.text(40, 40, 860, 300, 120)
        for i, v in enumerate((200, 160, 110, 60)):
            p.rect(40 + i * 210, 380, 220 + i * 210, 660, v)
        prints = [scan_print(p.pgm(), "-S", lvl)[2][0] for lvl in SCAN_LEVELS]
        _, _, (off,) = scan_print(p.pgm())
        for y in range(0, 700, 3):
            a, b, c = (d.row_bits(y) for d in prints)
            self.assertEqual(a & ~b, 0, y)
            self.assertEqual(b & ~c, 0, y)
        paper = [(0, 320, 900, 360), (0, 680, 900, 700)]
        self.assertEqual(prints[0].share(paper), 0)
        # Fills are never printed lighter than they are.
        for i in range(4):
            box = [(60 + i * 210, 400, 200 + i * 210, 640)]
            self.assertGreaterEqual(prints[0].share(box) + 0.02, off.share(box), i)

    def test_tiny_and_odd_sizes(self):
        for w, h in ((1, 1), (3, 2), (15, 15), (17, 9), (61, 61), (63, 65),
                     (65, 67), (129, 7), (500, 1), (1, 500), (333, 251)):
            page = pgm(w, h, lambda x, y: (x * 7 + y * 13) % 256)
            for xres in ("600", "1200"):
                _, off, _ = scan_print(page, "-r", xres)
                for level in SCAN_LEVELS:
                    _, dots, _ = scan_print(page, "-r", xres, "-S", level)
                    if w <= 60 * int(xres) // 600 or h <= 60:
                        self.assertEqual(dots, off, (w, h, xres, level))

    def test_1200_prints_like_600(self):
        # The same page at 1200 x 600 dpi (pixels twice as wide) gives the
        # same ink coverage within a fraction of a percentage point.
        p = self.faded
        wide = bytearray()
        for y in range(p.h):
            row = p.px[y * p.w:(y + 1) * p.w]
            pair = bytearray(2 * p.w)
            pair[0::2] = row
            pair[1::2] = row
            wide += pair
        wide = b"P5\n%d %d\n255\n" % (2 * p.w, p.h) + bytes(wide)
        for level in SCAN_LEVELS:
            _, (d600,), _ = scan_print(p.pgm(), "-S", level)
            _, (d1200,), _ = scan_print(wide, "-r", "1200", "-S", level)
            self.assertAlmostEqual(d1200 / 2 / (p.w * p.h), d600 / (p.w * p.h),
                                   delta=0.005, msg=level)

    def test_deterministic_and_rgb_equals_grey(self):
        # RGB holding the grey page's vendor grey prints exactly the same.
        # A page this dark (grey <= 135) is left as it is by the step, so a
        # wrong RGB conversion shows there.
        dark = _Page(1000, 700, 120, grain=10)
        dark.text(60, 60, 940, 640, 40)
        for p in (self.faded, dark):
            for level in SCAN_LEVELS:
                a = run_encoder(p.pgm(), "-s", A6_PT, "-S", level)
                b = run_encoder(p.pgm(), "-s", A6_PT, "-S", level)
                self.assertEqual(_no_stamp(a), _no_stamp(b), level)
                rgb = run_encoder(p.ppm(), "-s", A6_PT, "-S", level)
                self.assertEqual(_no_stamp(rgb), _no_stamp(a), level)

    def test_job_options_keep_working(self):
        # Skip blank pages, toner save, duplex, copies, landscape rotation.
        p = self.faded.pgm()
        blank = pgm(1000, 700, lambda x, y: 255)
        _, solid, _ = scan_print(p, "-S", "Bold")
        _, saved, _ = scan_print(p, "-S", "Bold", "-t")
        self.assertAlmostEqual(saved[0] / solid[0], 0.53, delta=0.06)
        pages, dots, _ = scan_print(p + blank + p, "-S", "Bold", "-B")
        self.assertEqual(dots, solid * 2)
        pages, dots, out = scan_print(p + p + p, "-S", "Bold", "-d", "short")
        self.assertEqual([pg["flip"] for pg in pages], [False, False, True, False])
        self.assertEqual(dots[:3], solid * 3)
        back = out[2]  # turned: the page lands in the bottom right corner
        self.assertEqual(back.count(back.w - 1000, back.h - 700, back.w, back.h),
                         solid[0])
        pages, dots, _ = scan_print(p, "-S", "Bold", "-n", "2", "-u")
        self.assertEqual(pages[0]["fields"]["COPIES"], "2")
        # A landscape sheet: the page is processed, then turned onto the
        # portrait sheet (its top edge on the left).
        _, dots, (land,) = scan_print(p, "-s", "419.5x297.6", "-S", "Bold")
        self.assertEqual(dots, solid)
        self.assertEqual(land.count(0, land.h - 1000, 700, land.h), solid[0])


FAKE_TOOL = os.path.join(BUILD, "test", "ricoh-sp1xx")
FAKE_BACKEND = os.path.join(BUILD, "test", "ricohsp")


@unittest.skipUnless(os.path.exists(FAKE_TOOL), "make fake first")
class FakePrinter(unittest.TestCase):
    """ricoh-sp1xx and the ricohsp backend against tests/fakeusb.c."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.env = dict(os.environ, FAKEUSB_STATE=os.path.join(t, "state"),
                        FAKEUSB_LOG=os.path.join(t, "log"),
                        FAKEUSB_PRINT=os.path.join(t, "print"))
        self.env.pop("RICOH_DISABLE_WRITES", None)

    def tearDown(self):
        self.tmp.cleanup()

    def tool(self, *args, ok=True, **env):
        e = dict(self.env, **env)
        r = subprocess.run([FAKE_TOOL, "--json", *args], capture_output=True,
                           text=True, env=e)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def tool_text(self, *args, **env):
        r = subprocess.run([FAKE_TOOL, *args], capture_output=True, text=True,
                           env=dict(self.env, **env))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def log(self):
        p = self.env["FAKEUSB_LOG"]
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return fh.read().splitlines()

    def test_list_and_identity(self):
        printers = self.tool("list")["printers"]
        self.assertEqual(len(printers), 1)
        self.assertEqual(printers[0]["model"], "SP 112SU")
        self.assertEqual(printers[0]["serial"], "X000T000000")

    def test_command_library_matches_cli(self):
        # The Android app opens the printer from an fd (ricoh_usb_wrap) and
        # runs the same commands through ricoh_tool_json.
        lib = os.path.join(BUILD, "test", "toollib")
        if subprocess.run([lib, "status"], env=self.env).returncode == 77:
            self.skipTest("libusb older than 1.0.23")
        for cmd in (["status"], ["info"], ["counters"], ["joblog"],
                    ["schema"], ["get"], ["get", "low_humidity"]):
            r = subprocess.run([lib, *cmd], capture_output=True, text=True,
                               env=self.env)
            self.assertEqual(r.returncode, 0, cmd)
            self.assertEqual(json.loads(r.stdout), self.tool(*cmd), cmd)
        r = subprocess.run([lib, "watch"], capture_output=True, text=True,
                           env=self.env)
        self.assertIn("unknown command", json.loads(r.stdout)["error"])
        self.assertIn("WRAP 42", self.log())

    def test_status(self):
        st = self.tool("status")
        self.assertEqual(st["code"], 100001)
        self.assertEqual(st["severity"], "ok")
        self.assertEqual(st["toner"]["percent"], 35)
        self.assertEqual(st["paper"]["size"], "A4 (210 x 297 mm)")
        self.assertEqual(st["counters"]["total"], 1337)
        st = self.tool("status", FAKEUSB_CODE="102036")
        self.assertEqual(st["severity"], "warning")
        self.assertIn("turn-stack-over", st["reasons"])
        st = self.tool("status", FAKEUSB_CODE="102016")
        self.assertEqual(st["toner"]["state"], "empty")

    def test_no_interface_claims(self):
        # Vendor requests must not claim interfaces (usblp/CUPS/SANE).
        self.tool("status")
        self.tool("get")
        self.assertFalse([l for l in self.log() if l.startswith("CLAIM")])

    def test_writes_can_be_disabled(self):
        r = self.tool("set", "low_humidity=on", ok=False,
                      RICOH_DISABLE_WRITES="1")
        self.assertIn("disabled", r["error"])
        self.assertFalse([l for l in self.log() if l.startswith("CTRL 41")])

    def test_set_read_modify_write(self):
        self.tool("set", "registration_horizontal=-3", "image_density=2",
                  "io_timeout=300 sec", "paper_size=Letter")
        v = self.tool("get")["values"]
        self.assertEqual(v["registration_horizontal"], -3)
        self.assertEqual(v["registration_vertical"], 1)  # neighbour kept
        self.assertEqual(v["image_density"], 2)
        self.assertEqual(v["io_timeout"], 3)
        self.assertEqual(v["paper_size"], 12)
        self.assertFalse([l for l in self.log() if "BAD" in l])

    def test_set_validation_is_atomic(self):
        r = self.tool("set", "low_humidity=on", "energy_saver_2_timer=999",
                      ok=False)
        self.assertIn("out of range", r["error"])
        self.assertFalse([l for l in self.log() if l.startswith("CTRL 41")])

    def test_model_specific_settings(self):
        r = self.tool("set", "fax_own_name=X", ok=False)
        self.assertIn("not available", r["error"])
        names = [s["name"] for s in self.tool("schema")["settings"]]
        self.assertNotIn("fax_own_name", names)  # the connected SU's schema
        names = [s["name"] for s in
                 self.tool("schema", FAKEUSB_ABSENT="1")["settings"]]
        self.assertIn("fax_own_name", names)  # full schema without a printer
        text = self.tool_text("schema")  # text mode: same filtering
        self.assertNotIn("fax_own_name", text)
        self.assertIn("copy_ratio", text)
        self.assertIn("Half Letter", text)  # the fake is NA: inch ratios
        self.assertNotIn("A5 -> A4", text)

    def test_job_log(self):
        jobs = self.tool("joblog")["jobs"]
        self.assertEqual([j["file"] for j in jobs], ["testpage.pdf", "Report Q3"])
        self.assertEqual(jobs[1]["status"], "Cancelled")

    def test_report(self):
        self.tool("report", "test")
        self.assertIn("ACTION a2 0", self.log())

    def test_settings_written_as_windows_group(self):
        self.tool("set", "low_humidity=on")
        sets = [l.split()[2] for l in self.log() if l.startswith("CTRL 41")]
        # System tab group, in the vendor utility's order.
        self.assertEqual(sets, ["a6", "bc", "ab", "ac", "ad", "bd", "be", "af"])
        self.assertEqual(self.tool("get")["values"]["low_humidity"], 1)

    def test_group_read_completely_before_any_write(self):
        # 0xAF is the last register of the System group: a failing read of
        # it must leave the printer untouched.
        r = self.tool("set", "registration_horizontal=2", ok=False,
                      FAKEUSB_FAIL_GET="af")
        self.assertIn("did not answer", r["error"])
        self.assertNotIn("Do not repeat", r["error"])  # nothing was sent
        self.assertFalse([l for l in self.log() if l.startswith("CTRL 41")])

    def test_ready_check_only_for_engine_registers(self):
        def d2_reads():
            return [i for i, l in enumerate(self.log())
                    if l.startswith("CTRL c1 d2")]
        self.tool("set", "paper_size=A5")  # tray group: no engine register
        self.tool("set", "energy_saver_1=off")  # System, but not BC/BD/BE
        self.assertEqual(d2_reads(), [])
        self.tool("set", "low_humidity=on")  # 0xBD: the vendor checks D2
        reads = d2_reads()
        sets = [i for i, l in enumerate(self.log()) if l.startswith("CTRL 41")]
        self.assertEqual(len(reads), 1)
        self.assertTrue(max(i for i in sets if i < reads[0]) <
                        reads[0] < min(i for i in sets if i > reads[0]))

    def test_read_timeout_advice(self):
        r = self.tool("counters", ok=False, FAKEUSB_FAIL_GET="c1")
        self.assertIn("did not answer", r["error"])
        self.assertNotIn("Do not repeat", r["error"])

    def test_writes_refused_while_busy(self):
        for code in ("100013", "100029", "100041"):
            r = self.tool("set", "low_humidity=on", ok=False,
                          FAKEUSB_CODE=code)
            self.assertIn("busy", r["error"])
        r = self.tool("report", "test", ok=False, FAKEUSB_CODE="102016")
        self.assertIn("busy", r["error"])
        self.assertFalse([l for l in self.log() if l.startswith("CTRL 41")])

    def test_copy_ratio_follows_destination(self):
        # The fake reports destination NA (inch list): 141% A5->A4 is metric.
        r = self.tool("set", "copy_ratio=2", ok=False)
        self.assertIn("out of range", r["error"])
        choices = [c[0] for s in self.tool("schema")["settings"]
                   if s["name"] == "copy_ratio" for c in s["choices"]]
        self.assertIn(0, choices)

    def test_toner_hidden_without_cartridge(self):
        env = dict(self.env, DEVICE_URI="ricohsp://RICOH/SP%20112SU?serial=X000T000000",
                   FAKEUSB_CODE="102035")
        r = subprocess.run([FAKE_BACKEND, "1", "u", "t", "1", ""], input=b"x",
                           capture_output=True, env=env)
        err = r.stderr.decode()
        self.assertIn("marker-levels=-1", err)
        self.assertNotIn("+toner-low-warning", err)
        self.assertIn("+marker-supply-missing-error", err)

    def test_raw_get_allowlist(self):
        r = self.tool("raw-get", "0xCC", "1", ok=False)
        self.assertIn("not a known read request", r["error"])
        self.assertFalse([l for l in self.log() if " cc " in l])

    def test_backend_claims_only_the_printer_interface(self):
        env = dict(self.env, DEVICE_URI="ricohsp://RICOH/SP%20112SU?serial=X000T000000")
        r = subprocess.run([FAKE_BACKEND, "1", "u", "t", "1", ""], input=b"x",
                           capture_output=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        claims = [l for l in self.log() if l.startswith("CLAIM")]
        self.assertEqual(claims, ["CLAIM 1"])  # never the scanner (0)

    def test_backend_raw_file_copies(self):
        path = os.path.join(self.tmp.name, "job.prn")
        with open(path, "wb") as fh:
            fh.write(b"\x1b%-12345X@PJL\r\n@PJL EOJ\r\n\x1b%-12345X\r\n")
        env = dict(self.env, DEVICE_URI="ricohsp://RICOH/SP%20112SU?serial=X000T000000")
        r = subprocess.run([FAKE_BACKEND, "1", "u", "t", "3", "", path],
                           capture_output=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.env["FAKEUSB_PRINT"], "rb") as fh, open(path, "rb") as src:
            self.assertEqual(fh.read(), src.read() * 3)

    def test_backend_follows_job_until_printer_reports_it(self):
        stream = run_encoder(a6_page(128), "-T", "follow me", "-U", "u")
        env = dict(self.env, DEVICE_URI="ricohsp://RICOH/SP%20112SU?serial=X000T000000")
        r = subprocess.run([FAKE_BACKEND, "1", "u", "t", "1", ""], input=stream,
                           capture_output=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("INFO: Printed.", r.stderr.decode())
        env["FAKEUSB_JOB_STATUS"] = "1"
        r = subprocess.run([FAKE_BACKEND, "1", "u", "t", "1", ""], input=stream,
                           capture_output=True, env=env, timeout=60)
        # a warning, so CUPS keeps it as the job's message after the job
        self.assertIn("WARNING: The printer reports the job as cancelled.", r.stderr.decode())
        self.assertEqual(r.returncode, 5, r.stderr)  # CUPS_BACKEND_CANCEL: canceled at device

    def test_backend_keeps_following_after_a_misfeed(self):
        # Seen on hardware: after a misfeed the job log says "Error" while
        # the job goes on (page printed, then the flip prompt). The job only
        # ends once the printer is idle.
        stream = run_encoder(a6_page(128), "-T", "misfeed", "-U", "u")
        env = dict(self.env, DEVICE_URI="ricohsp://RICOH/SP%20112SU?serial=X000T000000",
                   FAKEUSB_CODE="100013x4,101015x3,100013x3,102036x6,"
                                "100013x3,100001",
                   FAKEUSB_JOB_STATUS="3x2,2x40,0")
        r = subprocess.run([FAKE_BACKEND, "1", "u", "t", "1", ""], input=stream,
                           capture_output=True, env=env, timeout=60)
        err = r.stderr.decode()
        self.assertEqual(r.returncode, 0, err)
        self.assertIn("STATE: +media-empty-error", err)
        self.assertIn("INFO: Front sides printed", err)
        self.assertIn("STATE: -com.ricoh-flip-stack-report", err)  # cleared
        self.assertTrue(err.rstrip().endswith(
            ("INFO: Printed.", "WARNING: The printer reports the job as failed.")),
            err[-300:])
        self.assertIn("STATE: +com.ricoh-flip-stack-report", err)
        # still following after the prompt: the reason is cleared later
        self.assertLess(err.index("INFO: Front sides printed"),
                        err.rindex("STATE: -com.ricoh-flip-stack-report"))

    # -- a job cut off while the printer takes no data (out of paper) --

    def _cut_job(self, cut, title="cut job"):
        """Runs a job the fake printer stops taking after `cut` bytes and
        cancels it: returns the stream, its finisher tail and the env."""
        stream = run_encoder(a6_page(200) + a6_page(64), "-T", title, "-U", "u")
        cache = os.path.join(self.tmp.name, "cache")
        os.makedirs(cache, exist_ok=True)
        env = dict(self.env, DEVICE_URI="ricohsp://RICOH/SP%20112SU?serial=X000T000000",
                   CUPS_CACHEDIR=cache, FAKEUSB_STALL_AFTER=str(cut))
        p = subprocess.Popen([FAKE_BACKEND, "1", "u", "t", "1", ""], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
        self.addCleanup(p.kill)
        p.stdin.write(stream)
        p.stdin.close()
        time.sleep(0.5)
        p.send_signal(signal.SIGTERM)
        err = p.stderr.read().decode()
        p.stderr.close()
        self.assertEqual(p.wait(timeout=30), 0, err)
        self.assertIn("Part of the canceled job is still on the printer", err)
        with open(self.env["FAKEUSB_PRINT"], "rb") as fh:
            self.assertEqual(fh.read(), stream[:cut])
        r = subprocess.run([os.path.join(BUILD, "test", "pjlfinish"), str(cut)],
                           input=stream, capture_output=True)
        stamp = re.search(rb"@PJL SET TIMESTAMP=([^\r]*)", stream).group(1).decode()
        del env["FAKEUSB_STALL_AFTER"]
        env["FAKEUSB_HELD_JOB"] = title + "|" + stamp  # (the log trims it)
        return stream, r.stdout[cut:], env, os.path.join(cache, "ricohsp-X000T000000.cut")

    def _next_job(self, env, *, cancel=False):
        job = run_encoder(a6_page(128), "-T", "next job", "-U", "u")
        p = subprocess.Popen([FAKE_BACKEND, "1", "u", "t", "1", ""], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
        self.addCleanup(p.kill)
        p.stdin.write(job)
        p.stdin.close()
        if cancel:
            time.sleep(0.5)
            p.send_signal(signal.SIGTERM)
        err = p.stderr.read().decode()
        p.stderr.close()
        self.assertEqual(p.wait(timeout=60), 0, err)
        return job, err

    def test_backend_ends_a_cut_job_before_the_next(self):
        stream = run_encoder(a6_page(200) + a6_page(64), "-T", "cut job", "-U", "u")
        chunk = stream.index(b"\n", stream.index(b"@PJL SET IMAGELEN=")) + 1
        for cut in (chunk + 300, stream.index(b"@PJL SET IMAGELEN=") + 9):
            with open(self.env["FAKEUSB_PRINT"], "wb"):
                pass
            stream, tail, env, saved = self._cut_job(cut)
            self.assertTrue(os.path.exists(saved), cut)
            job, err = self._next_job(env)  # printer holds it: Processing
            self.assertIn("Ended the earlier canceled job", err)
            self.assertFalse(os.path.exists(saved))
            with open(self.env["FAKEUSB_PRINT"], "rb") as fh:
                self.assertEqual(fh.read(), stream[:cut] + tail + job, cut)

    def test_backend_drops_a_cut_job_the_printer_ended(self):
        stream = run_encoder(a6_page(200) + a6_page(64), "-T", "cut job", "-U", "u")
        cut = stream.index(b"\n", stream.index(b"@PJL SET IMAGELEN=")) + 300
        # Cancelled (Stop and Start), not listed (power cycle), Error with
        # the printer idle: nothing may go out before the next job.
        for extra in ({"FAKEUSB_HELD_STATUS": "1"}, {"FAKEUSB_HELD_JOB": ""},
                      {"FAKEUSB_HELD_STATUS": "2", "FAKEUSB_CODE": "100001"}):
            with open(self.env["FAKEUSB_PRINT"], "wb"):
                pass
            stream, tail, env, saved = self._cut_job(cut)
            env.update(extra)
            job, err = self._next_job(env)
            self.assertNotIn("Ended the earlier", err, extra)
            self.assertFalse(os.path.exists(saved), extra)
            with open(self.env["FAKEUSB_PRINT"], "rb") as fh:
                self.assertEqual(fh.read(), stream[:cut] + job, extra)
        # "Error" while the printer is in an error state: a misfeed, the
        # printer still holds the job, so its end goes out first.
        with open(self.env["FAKEUSB_PRINT"], "wb"):
            pass
        stream, tail, env, saved = self._cut_job(cut)
        env.update(FAKEUSB_HELD_STATUS="2", FAKEUSB_CODE="101015x2,100001")
        job, err = self._next_job(env)
        with open(self.env["FAKEUSB_PRINT"], "rb") as fh:
            self.assertEqual(fh.read(), stream[:cut] + tail + job)

    def test_backend_keeps_a_cut_job_while_the_printer_takes_no_data(self):
        stream = run_encoder(a6_page(200) + a6_page(64), "-T", "cut job", "-U", "u")
        cut = stream.index(b"\n", stream.index(b"@PJL SET IMAGELEN=")) + 300
        stream, tail, env, saved = self._cut_job(cut)
        env["FAKEUSB_STALL_AFTER"] = "0"
        job, err = self._next_job(env, cancel=True)
        self.assertIn("Part of an earlier canceled job is still on the printer", err)
        self.assertIn("Job canceled before it was sent", err)
        self.assertTrue(os.path.exists(saved))
        with open(self.env["FAKEUSB_PRINT"], "rb") as fh:
            self.assertEqual(fh.read(), stream[:cut])

    def test_backend_cut_job_with_odd_title_and_planted_files(self):
        stream = run_encoder(a6_page(200) + a6_page(64), "-T", "cut job ", "-U", "u")
        cut = stream.index(b"\n", stream.index(b"@PJL SET IMAGELEN=")) + 300
        victim = os.path.join(self.tmp.name, "victim")
        with open(victim, "w") as fh:
            fh.write("keep")
        cache = os.path.join(self.tmp.name, "cache")
        os.makedirs(cache, exist_ok=True)
        saved = os.path.join(cache, "ricohsp-X000T000000.cut")
        os.symlink(victim, saved + ".new")  # never written through
        # A title ending in a space: the job log keeps it trimmed.
        stream, tail, env, saved = self._cut_job(cut, "cut job ")
        with open(victim) as fh:
            self.assertEqual(fh.read(), "keep")
        self.assertFalse(os.path.islink(saved))
        job, err = self._next_job(env)
        self.assertIn("Ended the earlier canceled job", err)
        with open(self.env["FAKEUSB_PRINT"], "rb") as fh:
            self.assertEqual(fh.read(), stream[:cut] + tail + job)
        # A link in place of the cut file is not followed, only removed.
        os.symlink(victim, saved)
        job2, err = self._next_job(env)
        self.assertFalse(os.path.lexists(saved))
        with open(victim) as fh:
            self.assertEqual(fh.read(), "keep")

    def test_backend_cut_job_survives_a_disconnect(self):
        stream = run_encoder(a6_page(200) + a6_page(64), "-T", "cut job", "-U", "u")
        cut = stream.index(b"\n", stream.index(b"@PJL SET IMAGELEN=")) + 300
        stream, tail, env, saved = self._cut_job(cut)
        gone = os.path.join(self.tmp.name, "gone")
        env.update(FAKEUSB_STALL_AFTER="0", FAKEUSB_GONE=gone)
        # Unplugged while the next job waits: it is retried, the file kept.
        p = subprocess.Popen([FAKE_BACKEND, "1", "u", "t", "1", ""], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
        self.addCleanup(p.kill)
        p.stdin.write(run_encoder(a6_page(128)))
        p.stdin.close()
        time.sleep(0.5)
        open(gone, "w").close()
        err = p.stderr.read().decode()
        p.stderr.close()
        self.assertEqual(p.wait(timeout=30), 7, err)  # CUPS_BACKEND_RETRY_CURRENT
        self.assertIn("Printer was disconnected", err)
        self.assertTrue(os.path.exists(saved))
        # Unplugged while a job is being sent: its open stream is kept too.
        os.unlink(gone)
        os.unlink(saved)
        env.pop("FAKEUSB_HELD_JOB")
        env["FAKEUSB_STALL_AFTER"] = str(cut)
        p = subprocess.Popen([FAKE_BACKEND, "1", "u", "t", "1", ""], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
        self.addCleanup(p.kill)
        p.stdin.write(stream)
        p.stdin.close()
        time.sleep(0.5)
        open(gone, "w").close()
        err = p.stderr.read().decode()
        p.stderr.close()
        self.assertEqual(p.wait(timeout=30), 7, err)
        self.assertTrue(os.path.exists(saved), err)

    def test_backend_discovery_and_job(self):
        r = subprocess.run([FAKE_BACKEND], capture_output=True, text=True,
                           env=self.env)
        self.assertIn("ricohsp://RICOH/SP%20112SU?serial=X000T000000",
                      r.stdout)
        self.assertIn("MDL:SP 112SU DDST", r.stdout)
        data = b"\x1b%-12345X@PJL\r\n" + bytes(range(256)) * 1000
        env = dict(self.env, DEVICE_URI="ricohsp://RICOH/SP%20112SU?serial=X000T000000",
                   FAKEUSB_CODE="102012")
        r = subprocess.run([FAKE_BACKEND, "1", "u", "t", "1", ""], input=data,
                           capture_output=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.env["FAKEUSB_PRINT"], "rb") as fh:
            self.assertEqual(fh.read(), data)
        err = r.stderr.decode()
        self.assertIn("marker-levels=35", err)
        self.assertIn("STATE: +toner-low-warning", err)


SERVER = os.path.join(ROOT, "server", "ricoh-sp1xx-server")


def _server_module():
    # The program has no .py suffix: load it by path.
    loader = importlib.machinery.SourceFileLoader("ricoh_sp1xx_server", SERVER)
    mod = types.ModuleType(loader.name)
    loader.exec_module(mod)
    return mod


@unittest.skipUnless(os.path.exists(FAKE_TOOL), "make fake first")
class NetBackend(unittest.TestCase):
    """build/ricohnet: a print server's queue, rendered here. It runs CUPS's
    ipp backend (here a stand-in that records what it gets) with the stream
    named raw, so the server passes it on instead of running the driver."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.tmp.name, "backend"))
        self.record = os.path.join(self.tmp.name, "record")
        ipp = os.path.join(self.tmp.name, "backend", "ipp")
        with open(ipp, "w") as fh:
            fh.write('#!/bin/sh\n{ printf "%%s\\n" "$DEVICE_URI" "$FINAL_CONTENT_TYPE" '
                     '"$#" "$@"; cat; } > "%s"\n' % self.record)
        os.chmod(ipp, 0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def run_backend(self, uri, *args, data=b""):
        env = {"PATH": os.environ.get("PATH", ""), "CUPS_SERVERBIN": self.tmp.name,
               "DEVICE_URI": uri, "FINAL_CONTENT_TYPE": "application/vnd.cups-raster"}
        return subprocess.run([os.path.join(BUILD, "ricohnet")] + list(args),
                              input=data, capture_output=True, env=env)

    def test_runs_ipp_with_the_stream_named_raw(self):
        r = self.run_backend("ricohnet://192.168.88.7:631/printers/RICOH_SP_112SU_DDST",
                             "7", "hwang", "a title", "2", "x=y", data=b"\x1b%-12345X@PJL")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.record, "rb") as fh:
            lines = fh.read().split(b"\n", 8)
        self.assertEqual(lines[:8], [b"ipp://192.168.88.7:631/printers/RICOH_SP_112SU_DDST",
                                     b"application/vnd.cups-raw", b"5", b"7", b"hwang",
                                     b"a title", b"2", b"x=y"])
        self.assertEqual(lines[8], b"\x1b%-12345X@PJL")  # stdin passed on unchanged
        r = self.run_backend("ricohnet://[fd00::7]:631/printers/Q", "1", "u", "t", "1", "",
                             os.path.join(self.tmp.name, "record"))
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.record, "rb") as fh:
            self.assertTrue(fh.read().startswith(b"ipp://[fd00::7]:631/printers/Q\n"))

    def test_refuses_other_uris_and_lists_itself(self):
        for uri in ("ipp://h/printers/Q", "ricohnet://", "ricohnet:///printers/Q"):
            r = self.run_backend(uri, "1", "u", "t", "1", "")
            self.assertEqual(r.returncode, 1, uri)
            self.assertIn(b"Not a ricohnet:// device URI", r.stderr)
        self.assertFalse(os.path.exists(self.record))
        r = subprocess.run([os.path.join(BUILD, "ricohnet")], capture_output=True)
        self.assertEqual(r.stdout.strip(), b'network ricohnet "Unknown" '
                                           b'"Ricoh SP 1xx through a print server"')


class StatusServer(unittest.TestCase):
    """server/ricoh-sp1xx-server, the Android app's live status, on the fake tool."""

    PIN = "pin-4711"  # never part of a port number in the log

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.conf = os.path.join(t, "server.conf")
        self.sysfs = os.path.join(t, "sys")
        self.devices = os.path.join(self.sysfs, "bus", "usb", "devices")
        os.makedirs(self.devices)
        self.env = dict(os.environ, FAKEUSB_STATE=os.path.join(t, "state"),
                        FAKEUSB_LOG=os.path.join(t, "log"))
        self.env.pop("RICOH_DISABLE_WRITES", None)
        self.proc = None

    def tearDown(self):
        self.stop()
        self.tmp.cleanup()

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait()
            self.proc = None

    def start(self, conf=None, **env):
        self.stop()
        if conf is not None:
            with open(self.conf, "w") as fh:
                fh.write(conf)
        port_file = os.path.join(self.tmp.name, "port")
        if os.path.exists(port_file):
            os.remove(port_file)
        with open(os.path.join(self.tmp.name, "server.log"), "a") as err:
            self.proc = subprocess.Popen(
                [sys.executable, "-I", SERVER, "--tool", FAKE_TOOL,
                 "--port", "0", "--port-file", port_file,
                 "--bind", "127.0.0.1", "--config", self.conf,
                 "--sysfs", self.sysfs],
                env=dict(self.env, **env), stderr=err)
        deadline = time.monotonic() + 10
        while not os.path.exists(port_file):
            self.assertIsNone(self.proc.poll(), "the server exited")
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        with open(port_file) as fh:
            self.port = int(fh.read())

    def call(self, method, path, body=None, pin=None, raw=None, port=None):
        c = http.client.HTTPConnection("127.0.0.1", port or self.port,
                                       timeout=30)
        headers = {} if pin is None else {"X-Ricoh-PIN": pin}
        if body is not None:
            raw = json.dumps(body).encode()
        c.request(method, path if path.startswith("/") else "/api/v1/" + path,
                  body=raw, headers=headers)
        r = c.getresponse()
        self.headers = r.headers
        obj = json.loads(r.read())
        c.close()
        return r.status, obj

    def raw(self, data):
        """The whole answer to bytes sent as they are. The server closes the
        connection after logging the request."""
        with socket.create_connection(("127.0.0.1", self.port), 30) as s:
            s.sendall(data)
            answer = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    return answer
                answer += chunk

    def server_log(self):
        with open(os.path.join(self.tmp.name, "server.log")) as fh:
            return fh.read()

    def get(self, path):
        status, obj = self.call("GET", path)
        self.assertEqual(status, 200, obj)
        return obj

    def refused(self, want, code, method, path, body=None, **kw):
        status, obj = self.call(method, path, body, **kw)
        self.assertEqual((status, obj.get("code")), (want, code), obj)
        return obj

    def tool(self, *args, **env):
        r = subprocess.run([FAKE_TOOL, "--json", *args], capture_output=True,
                           text=True, env=dict(self.env, **env))
        return json.loads(r.stdout)

    def log(self):
        p = self.env["FAKEUSB_LOG"]
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return fh.read().splitlines()

    def writes_sent(self):
        return [l for l in self.log() if l.startswith("CTRL 41")]

    def set_pin(self, pin=PIN):
        return subprocess.run([sys.executable, "-I", SERVER, "set-pin",
                               "--config", self.conf], input=pin + "\n",
                              capture_output=True, text=True)

    def plug(self, printing=False, scanning=False):
        """The fake printer in sysfs; usbfs holds an interface while busy."""
        dev = os.path.join(self.devices, "1-1")
        os.makedirs(dev, exist_ok=True)
        for name, value in (("idVendor", "05ca"), ("idProduct", "0448"),
                            ("serial", "X000T000000"), ("devnum", "5")):
            with open(os.path.join(dev, name), "w") as fh:
                fh.write(value + "\n")
        for n, cls, held, driver in ((0, "ff", scanning, None),
                                     (1, "07", printing, "usblp")):
            iface = os.path.join(self.devices, "1-1:1.%d" % n)
            os.makedirs(iface, exist_ok=True)
            with open(os.path.join(iface, "bInterfaceClass"), "w") as fh:
                fh.write(cls + "\n")
            link = os.path.join(iface, "driver")
            if os.path.lexists(link):
                os.remove(link)
            if held or driver:
                os.symlink("../../../../bus/usb/drivers/" +
                           ("usbfs" if held else driver), link)

    def test_hello_and_http_errors(self):
        self.assertTrue(os.access(SERVER, os.X_OK))
        self.start()
        self.assertEqual(self.get("hello"), {
            "service": "ricoh-sp1xx", "api": 1, "version": "1.0.0",
            "writes": False, "writes_note":
                "No PIN is set on the server: run server-setup.sh --pin there."})
        self.assertEqual(self.headers["Content-Type"], "application/json")
        self.assertEqual(self.headers["Connection"], "close")
        self.refused(404, "not_found", "GET", "nope")
        self.refused(404, "not_found", "GET", "/")
        self.refused(404, "not_found", "GET", "state/")
        for method, path, allow in (("POST", "state", "GET"),
                                    ("GET", "report", "POST"),
                                    ("DELETE", "settings", "GET, POST"),
                                    ("BREW", "hello", "GET")):
            self.refused(405, "bad_method", method, path)
            self.assertEqual(self.headers["Allow"], allow)
        # Terminal escapes and backspaces stay out of the log.
        for method in (b"GET\x1b]0;owned\x07\x1b[2J", b"GET\x9b31m",
                       b"GET\x08\x08\x08POST"):
            answer = self.raw(method + b" /api/v1/hello\x1b[2J HTTP/1.1\r\n\r\n")
            self.assertTrue(answer.startswith(b"HTTP/1.1 404 "), answer)
        text = self.server_log()
        for line in ("GET?]0;owned??[2J /api/v1/hello?[2J 127.0.0.1 404 ",
                     "GET?31m /api/v1/hello?[2J 127.0.0.1 404 ",
                     "GET???POST /api/v1/hello?[2J 127.0.0.1 404 "):
            self.assertIn("\n" + line, text)
        self.assertEqual(self.log(), [])  # none of it reached the printer

    def test_bad_port(self):
        for args, conf in ((["--port", "70000"], ""), (["--port", "-1"], ""),
                           ([], "port=70000\n")):
            with open(self.conf, "w") as fh:
                fh.write(conf)
            r = subprocess.run(
                [sys.executable, "-I", SERVER, "--tool", FAKE_TOOL,
                 "--bind", "127.0.0.1", "--config", self.conf,
                 "--sysfs", self.sysfs, *args],
                capture_output=True, text=True, env=self.env, timeout=30)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            self.assertIn("port must be 0-65535", r.stderr.splitlines()[-1])

    def test_reads_are_the_tools_json(self):
        self.start()
        state = self.get("state")
        self.assertEqual(state["status"], self.tool("status"))
        self.assertIsNone(state["busy"])
        self.assertIs(state["writes"], False)
        self.assertIsInstance(state["age"], float)
        for path, cmd in (("info", "info"), ("counters", "counters"),
                          ("joblog", "joblog"), ("settings", "get"),
                          ("schema", "schema")):
            r = self.get(path)
            want = self.tool(cmd)
            if path == "schema":  # the server's say, not the tool's
                self.assertIs(want["writes_enabled"], True)
                want["writes_enabled"] = False
            self.assertEqual(r["data"], want, path)
            self.assertIsNone(r["busy"])
            self.assertIsInstance(r["age"], float)
        self.start(FAKEUSB_ABSENT="1")  # the tool's errors pass through too
        self.assertEqual(self.get("state")["status"],
                         self.tool("status", FAKEUSB_ABSENT="1"))
        self.assertIn("not found", self.get("info")["data"]["error"])

    def test_readings_are_cached(self):
        self.start()
        paths = ("state", "info", "counters", "joblog", "settings", "schema")
        for path in paths:
            self.get(path)
        n = len(self.log())
        for path in paths + ("info?fresh=1",):  # fresh: but not twice in 2 s
            self.get(path)
        self.assertEqual(len(self.log()), n)
        time.sleep(2.1)
        self.assertEqual(self.get("info?fresh=1")["age"], 0.0)
        self.assertGreater(len(self.log()), n)
        n = len(self.log())
        self.get("info")
        self.assertEqual(len(self.log()), n)

    def test_busy_from_sysfs(self):
        self.assertEqual(self.set_pin().returncode, 0)
        self.plug()
        self.start()
        status = self.get("state")
        self.assertIsNone(status["busy"])
        self.get("info")
        self.plug(printing=True)
        n = len(self.log())
        state = self.get("state")  # status read moments ago: still good
        self.assertEqual((state["busy"], state["status"]),
                         ("printing", status["status"]))
        self.assertEqual(self.get("info?fresh=1")["busy"], "printing")
        self.assertEqual(len(self.log()), n)  # printing: cache if present
        self.assertEqual(self.get("counters")["data"]["counters"][0]["value"],
                         1337)  # else read
        self.assertGreater(len(self.log()), n)
        for path, body in (("settings", {"values": {"low_humidity": 1}}),
                           ("report", {"kind": "test"})):
            obj = self.refused(409, "busy", "POST", path, body, pin=self.PIN)
            self.assertIn("printing", obj["error"])

        self.plug(scanning=True)
        n = len(self.log())
        state = self.get("state?fresh=1")
        self.assertEqual((state["busy"], state["status"]),
                         ("scanning", status["status"]))
        self.assertEqual(self.get("counters?fresh=1")["data"]["counters"][0]
                         ["value"], 1337)
        for path in ("joblog", "settings", "schema"):  # never read
            r = self.get(path)
            self.assertEqual(r["busy"], "scanning")
            self.assertIn("scanner is in use", r["data"]["error"])
        for path, body in (("settings", {"values": {"low_humidity": 1}}),
                           ("report", {"kind": "test"})):
            obj = self.refused(409, "busy", "POST", path, body, pin=self.PIN)
            self.assertIn("scanner", obj["error"])
        self.assertEqual(len(self.log()), n)  # not one USB request
        self.assertEqual(self.writes_sent(), [])

        # Another printer's interfaces are not this one's.
        with open(self.conf, "a") as fh:
            fh.write("serial=X999\n")
        self.start()
        state = self.get("state")
        self.assertIsNone(state["busy"])
        self.assertIn("X999", state["status"]["error"])  # passed as --serial

    def test_failed_readings_while_printing(self):
        mod = _server_module()
        mod.log = lambda msg: None
        svc = mod.Service({}, FAKE_TOOL, self.sysfs)

        def kept(kind, busy, age, data=None, fresh=False):
            svc.cache[kind] = (data or {"error": "x"}, time.monotonic() - age)
            return svc.lookup(kind, busy, fresh) is not None
        for kind in ("status", "info"):
            self.assertTrue(kept(kind, None, 3.5), kind)
            self.assertFalse(kept(kind, None, 4.5), kind)  # idle: soon again
            self.assertTrue(kept(kind, "printing", 9.5), kind)  # 10 s
            self.assertFalse(kept(kind, "printing", 10.5), kind)
            self.assertFalse(kept(kind, "printing", 2.5, fresh=True), kind)
        self.assertTrue(kept("status", "printing", 9.5, {"state": "x"}))
        self.assertFalse(kept("status", "printing", 10.5, {"state": "x"}))
        self.assertTrue(kept("info", "printing", 7200, {"model": "x"},
                             fresh=True))  # a good one: kept while printing

    def test_writes_need_a_pin(self):
        self.start()
        for path, body in (("settings", {"values": {"low_humidity": 1}}),
                           ("report", {"kind": "test"})):
            obj = self.refused(403, "no_pin", "POST", path, body, pin=self.PIN)
            self.assertIn("server-setup.sh --pin", obj["error"])
        self.assertFalse([l for l in self.log() if "SET" in l or "ACTION" in l])

    def test_set_pin_and_writes(self):
        with open(self.conf, "w") as fh:
            fh.write("# kept\nport=7000\nallow=10.0.0.0/8\npin=old\n")
        for bad in ("123", "x" * 33, " 1234", "1234\t5", "pïn-1234"):
            r = self.set_pin(bad)
            self.assertNotEqual(r.returncode, 0, bad)
        with open(self.conf) as fh:
            self.assertIn("pin=old", fh.read())
        r = self.set_pin()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Set the PIN", r.stdout)
        with open(self.conf) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[:3], ["# kept", "port=7000", "allow=10.0.0.0/8"])
        self.assertRegex(lines[3], r"^pin=pbkdf2_sha256\$100000\$[0-9a-f]{32}"
                                   r"\$[0-9a-f]{64}$")
        self.assertEqual(len(lines), 4)
        self.assertEqual(os.stat(self.conf).st_mode & 0o777, 0o640)

        self.start()
        hello = self.get("hello")
        self.assertEqual((hello["writes"], hello["writes_note"]), (True, ""))
        self.assertIs(self.get("schema")["data"]["writes_enabled"], True)
        body = {"values": {"low_humidity": True, "image_density": 2}}
        self.refused(401, "pin_required", "POST", "settings", body)
        self.assertIn("WWW-Authenticate", self.headers)
        self.refused(401, "pin_required", "POST", "settings", body, pin="")
        self.refused(403, "pin_wrong", "POST", "settings", body, pin="pin-4712")
        self.assertEqual(self.writes_sent(), [])
        self.assertEqual(self.get("settings")["data"]["values"]["low_humidity"], 0)
        status, obj = self.call("POST", "settings", body, pin=self.PIN)
        self.assertEqual((status, obj), (200, {"ok": True}))
        self.assertIn("SET bd ok", self.log())
        values = self.get("settings")["data"]["values"]  # the cache is gone
        self.assertEqual((values["low_humidity"], values["image_density"]), (1, 2))
        status, obj = self.call("POST", "settings",
                                {"values": {"energy_saver_2_timer": 999}},
                                pin=self.PIN)  # the tool's refusal
        self.assertEqual(status, 200)
        self.assertIn("out of range", obj["error"])
        status, obj = self.call("POST", "report", {"kind": "test"},
                                pin="\t%s \t" % self.PIN)  # not the value's
        self.assertEqual((status, obj), (200, {"ok": True}))
        self.assertIn("ACTION a2 0", self.log())
        self.stop()
        with open(os.path.join(self.tmp.name, "server.log")) as fh:
            text = fh.read()
        self.assertIn("POST /api/v1/settings 127.0.0.1 200", text)
        self.assertNotIn(self.PIN, text)

        clear = [sys.executable, "-I", SERVER, "clear-pin", "--config", self.conf]
        r = subprocess.run(clear, capture_output=True, text=True)
        self.assertIn("Removed the PIN", r.stdout)
        with open(self.conf) as fh:
            self.assertEqual(fh.read().splitlines(), lines[:3])
        r = subprocess.run(clear, capture_output=True, text=True)
        self.assertIn("No PIN", r.stdout)

    def test_wrong_pins_lock_the_client_out(self):
        self.set_pin()
        self.start()
        body = {"kind": "test"}
        for _ in range(5):
            self.refused(403, "pin_wrong", "POST", "report", body, pin="wrong")
        self.refused(429, "pin_locked", "POST", "report", body, pin=self.PIN)
        self.assertTrue(0 < int(self.headers["Retry-After"]) <= 300)
        self.assertFalse([l for l in self.log() if "ACTION" in l])

    def test_lockout_is_per_client_and_ends(self):
        mod = _server_module()
        mod.log = lambda msg: None
        salt = b"s" * 16
        svc = mod.Service({"pin": "pbkdf2_sha256$1000$%s$%s" % (
            salt.hex(), mod.hash_pin("1234", salt, 1000).hex())},
            FAKE_TOOL, self.sysfs)

        def check(client, pin):
            try:
                svc.check_pin(client, pin)
                return "ok"
            except mod.Refused as e:
                return e.code
        for _ in range(5):
            self.assertEqual(check("10.0.0.1", "0000"), "pin_wrong")
        self.assertEqual(check("10.0.0.1", "1234"), "pin_locked")
        self.assertEqual(check("::ffff:10.0.0.1", "1234"), "pin_locked")
        self.assertEqual(check("10.0.0.2", "0000"), "pin_wrong")
        self.assertEqual(check("10.0.0.2", "1234"), "ok")
        svc.locked = {ip: 0 for ip in svc.locked}  # five minutes later
        self.assertEqual(check("10.0.0.1", "0000"), "pin_wrong")
        self.assertEqual(check("10.0.0.1", "1234"), "ok")

    def test_bad_bodies(self):
        self.set_pin()
        self.start()
        for raw in (b"", b"{", b"[]", b'"x"', b"\xff", b"[" * 10000):
            self.refused(400, "bad_request", "POST", "settings", raw=raw,
                         pin=self.PIN)
        many = {"n%d" % i: 1 for i in range(65)}
        for values in ({}, [], "x", many, {"Low_humidity": 1}, {"a" * 41: 1},
                       {"low-humidity": 1}, {"x=1 y": 1}, {"": 1},
                       {"low_humidity": 1.5}, {"low_humidity": None},
                       {"low_humidity": [1]}, {"fax_own_name": "x" * 65},
                       {"fax_own_name": "a\nb"}, {"fax_own_name": "\x1b[2J"}):
            self.refused(400, "bad_request", "POST", "settings",
                         {"values": values}, pin=self.PIN)
        for body in ({}, {"kind": "registration"}, {"kind": ["test"]}):
            self.refused(400, "bad_request", "POST", "report", body, pin=self.PIN)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.putrequest("POST", "/api/v1/settings")  # announces 70 KB, sends none
        c.putheader("Content-Length", "70000")
        c.putheader("X-Ricoh-PIN", self.PIN)
        c.endheaders()
        r = c.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["code"]),
                         (400, "bad_request"))
        c.close()
        self.assertEqual(self.writes_sent(), [])
        self.assertFalse([l for l in self.log() if "ACTION" in l])

    def test_writes_can_be_disabled(self):
        self.set_pin()
        self.start(RICOH_DISABLE_WRITES="1")
        hello = self.get("hello")
        self.assertIs(hello["writes"], False)
        self.assertIn("RICOH_DISABLE_WRITES", hello["writes_note"])
        self.assertIs(self.get("state")["writes"], False)
        self.assertIs(self.get("schema")["data"]["writes_enabled"], False)
        self.refused(403, "writes_disabled", "POST", "settings",
                     {"values": {"low_humidity": 1}}, pin=self.PIN)
        self.assertEqual(self.writes_sent(), [])

    def test_allow_list(self):
        mod = _server_module()
        mod.log = lambda msg: None
        nets, names = mod.parse_allow("192.168.88.0/24 [fd00::]/64 10.1.2.3 "
                                      "tablet.lan 10.0.0.0/33")
        self.assertEqual(names, ["tablet.lan"])
        for addr in ("192.168.88.8", "::ffff:192.168.88.8", "fd00::5",
                     "10.1.2.3", "127.0.0.1", "127.8.9.10", "::1"):
            self.assertTrue(mod.allowed(nets, addr), addr)
        for addr in ("192.168.89.8", "::ffff:10.1.2.4", "fd01::5", "10.1.2.4",
                     "::ffff:8.8.8.8", "2001:db8::1"):
            self.assertFalse(mod.allowed(nets, addr), addr)
        # The refusal itself, from a server whose client is not allowed.
        svc = mod.Service({}, FAKE_TOOL, self.sysfs)
        svc.allowed = lambda addr: False
        server = mod.Server("127.0.0.1", 0, svc)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            obj = self.refused(403, "forbidden_network", "GET", "hello",
                               port=server.server_address[1])
            self.assertIn("allow=", obj["error"])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(self.log(), [])

    def test_allowed_host_names_are_looked_up_when_needed(self):
        mod = _server_module()
        mod.log = lambda msg: None
        answer, lookups = [], []

        def getaddrinfo(host, port):
            lookups.append(host)
            if not answer:
                raise OSError("Temporary failure in name resolution")
            return [(0, 0, 0, "", (a, 0)) for a in answer]
        mod.socket = types.SimpleNamespace(getaddrinfo=getaddrinfo)
        svc = mod.Service({"allow": "10.1.0.0/16 tablet.lan"}, FAKE_TOOL,
                          self.sysfs)
        self.assertTrue(svc.allowed("10.1.2.3"))
        self.assertEqual(lookups, [])  # not at start: at boot it may fail
        for _ in range(3):  # (name resolution does not work yet)
            self.assertFalse(svc.allowed("192.168.88.8"))
        self.assertEqual(lookups, ["tablet.lan"])  # once a minute at most
        answer.append("192.168.88.8")
        svc.named_at -= mod.NAME_TTL  # a minute later
        self.assertTrue(svc.allowed("::ffff:192.168.88.8"))
        self.assertTrue(svc.allowed("192.168.88.8"))
        self.assertFalse(svc.allowed("192.168.88.9"))
        self.assertEqual(lookups, ["tablet.lan"] * 2)


def _remote_module():
    sys.path.insert(0, os.path.join(ROOT, "gui"))
    try:
        from ricoh_monitor import remote  # no Qt needed
        return remote
    finally:
        sys.path.pop(0)


MODEL = "Ricoh SP 112SU DDST, ricoh-sp1xx 1.0.0"

# lpinfo, lpadmin and pkexec for remote.create_queue; each logs its argv.
FAKE_ADMIN = r'''
import json, os, sys
name = os.path.basename(sys.argv[0])
with open(os.environ["FAKEADMIN_LOG"], "a") as fh:
    fh.write(json.dumps([name] + sys.argv[1:]) + "\n")
if name == "lpinfo":
    print(os.environ.get("FAKE_LPINFO", ""))
elif name == "pkexec":
    if os.environ.get("FAKE_PKEXEC") == "fail":
        print("Error executing command as another user: Not authorized",
              file=sys.stderr)
        sys.exit(127)
    os.environ["FAKE_ROOT"] = "1"
    os.execv(sys.argv[1], sys.argv[1:])
else:
    if "-m" in sys.argv or "-P" in sys.argv:  # as CUPS 2.4's says
        print("lpadmin: Printer drivers are deprecated and will stop working "
              "in a future version of CUPS.", file=sys.stderr)
    err = os.environ.get("FAKE_LPADMIN", "")
    if err == "deny":
        err = "" if os.environ.get("FAKE_ROOT") else "lpadmin: Forbidden"
    if err:
        sys.exit(err)
'''


class FakeCups:
    """A pycups Connection to a CUPS that has `printers`."""

    def __init__(self, printers):
        self.printers = printers

    def getPrinters(self):  # noqa: N802 - pycups naming
        return dict(self.printers)

    def getPrinterAttributes(self, name, requested_attributes=None):  # noqa: N802
        for n, a in self.printers.items():
            if n.lower() == name.lower():  # CUPS names ignore case
                return dict(a, **{"printer-name": n})
        raise _remote_module().cups.IPPError(
            1030, "The printer or class does not exist.")


class Remote(unittest.TestCase):
    """gui/ricoh_monitor/remote.py: addresses, a print server's queues and
    the local queue (fake pycups, lpinfo, lpadmin and pkexec)."""

    rm = _remote_module()
    PRINTERS = {
        "RICOH_SP_112SU_DDST": {"printer-make-and-model": MODEL,
                                "printer-is-shared": True},
        "Unshared": {"printer-make-and-model": MODEL,
                     "printer-is-shared": False},
        "HP": {"printer-make-and-model": "HP LaserJet, driverless 2.0",
               "printer-is-shared": True}}
    SERVER = {"host": "192.168.88.7", "port": 631, "model": MODEL,
              "queue": "RICOH_SP_112SU_DDST"}
    NAME = "Ricoh_SP_112SU_on_192_168_88_7"
    # ricohnet://: CUPS's ipp backend would label the driver's output as
    # CUPS raster, and the server would run the driver on it again.
    ARGS = ["-p", NAME, "-E", "-v",
            "ricohnet://192.168.88.7:631/printers/RICOH_SP_112SU_DDST",
            "-m", "lsb/usr/ricoh-sp1xx/Ricoh-SP_112SU.ppd",
            "-D", "Ricoh SP 112SU on 192.168.88.7 (print server)",
            "-L", "Print server 192.168.88.7", "-o", "printer-is-shared=false"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = os.path.join(tmp.name, "bin")
        os.makedirs(self.bin)
        for name in ("lpinfo", "lpadmin", "pkexec"):
            path = os.path.join(self.bin, name)
            with open(path, "w") as fh:
                fh.write("#!%s -I\n%s" % (sys.executable, FAKE_ADMIN))
            os.chmod(path, 0o755)
        self.admin_log = os.path.join(tmp.name, "admin.log")
        # Only the fakes on PATH: never the real lpadmin or pkexec.
        env = {k: v for k, v in os.environ.items() if not k.startswith("FAKE_")}
        env.update(PATH=self.bin, FAKEADMIN_LOG=self.admin_log)
        for patch in (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(self.rm, "PPD_DIR",
                                        os.path.join(tmp.name, "ppd"))):
            patch.start()
            self.addCleanup(patch.stop)
        self.made = []

    def calls(self):
        if not os.path.exists(self.admin_log):
            return []
        with open(self.admin_log) as fh:
            return [json.loads(line) for line in fh]

    def error(self, fn, *args, **kw):
        with self.assertRaises(self.rm.RemoteError) as cm:
            fn(*args, **kw)
        return str(cm.exception)

    def find(self, address, printers=None, fail=None):
        """find_queues on a FakeCups; self.made: the connections made."""
        def connect(host, port, timeout):
            self.made.append((host, port, timeout))
            if fail:
                raise fail
            return FakeCups(self.PRINTERS if printers is None else printers)
        return self.rm.find_queues(address, connect=connect)

    def test_addresses(self):
        rm = self.rm
        for text, want in (
                ("192.168.88.7", ("192.168.88.7", 631, None)),
                (" 192.168.88.7:8631 ", ("192.168.88.7", 8631, None)),
                ("PrintServer.local", ("printserver.local", 631, None)),
                ("[fd00::1]:8631", ("fd00::1", 8631, None)),
                ("fd00::1", ("fd00::1", 631, None)),
                ("ipp://192.168.88.7:631/printers/RICOH_SP_112SU_DDST",
                 ("192.168.88.7", 631, "RICOH_SP_112SU_DDST")),
                ("ipp://[fd00::1]/printers/Q", ("fd00::1", 631, "Q")),
                ("http://192.168.88.7:631/printers/Q/",  # from a browser
                 ("192.168.88.7", 631, "Q")),
                ("192.168.88.7/printers/Q", ("192.168.88.7", 631, "Q")),
                ("ipp://192.168.88.7/", ("192.168.88.7", 631, None)),
                ("ipp://192.168.88.7/printers/a%2Fb",
                 ("192.168.88.7", 631, None))):
            self.assertEqual(rm.parse_address(text), want, text)
        self.assertEqual(self.error(rm.parse_address, " "),
                         "Enter the print server's address.")
        for text in ("host:abc", "host:70000", "a b", "ipp://", "[nope]",
                     "ipp://:631/printers/Q"):
            self.assertEqual(self.error(rm.parse_address, text),
                             '"%s" is not an address.' % text)
        for uri, want in (
                ("ricohnet://192.168.88.7:631/printers/RICOH_SP_112SU_DDST",
                 ("192.168.88.7", 631, "RICOH_SP_112SU_DDST")),
                ("RicohNet://[fd00::1]:8631/printers/Q",
                 ("fd00::1", 8631, "Q")),
                ("ipp://192.168.88.7:631/printers/RICOH_SP_112SU_DDST",
                 ("192.168.88.7", 631, "RICOH_SP_112SU_DDST")),
                ("ipps://[fd00::1]/printers/Q?waitjob=false",
                 ("fd00::1", 631, "Q")),
                ("ricohsp://RICOH/SP%20112SU?serial=X", None),
                ("usb://RICOH/SP%20112SU?serial=X", None),
                ("ipp://192.168.88.7/ipp/print", None),  # driverless
                ("http://192.168.88.7:631/printers/Q", None),
                ("ipp://192.168.88.7:x/printers/Q", None), ("", None),
                (None, None)):
            self.assertEqual(rm.server_of_uri(uri), want, uri)
        self.assertEqual(rm.StatusService("fd00::1").where, "[fd00::1]:6631")
        for cls in (rm.Unavailable, rm.Refused):
            self.assertTrue(issubclass(cls, rm.RemoteError))
        self.assertTrue(issubclass(rm.RemoteError, rm.DeviceError))

    def test_names(self):
        rm = self.rm
        self.assertEqual(rm.local_queue_name(self.SERVER), self.NAME)
        v6 = dict(self.SERVER, host="fd00::1", port=8631)
        self.assertEqual(rm.local_queue_name(v6), "Ricoh_SP_112SU_on_fd00_1_8631")
        self.assertEqual(rm.label(v6), "Ricoh SP 112SU on [fd00::1]:8631 "
                                       "(print server)")
        # Another queue of that server has the name: its own, with the
        # queue in it (CUPS names ignore case).
        annex = dict(self.SERVER, queue="Annex")
        self.assertEqual(rm.local_queue_name(annex, ["x", self.NAME.lower()]),
                         self.NAME + "_Annex")
        self.assertEqual(rm.local_queue_name(annex, ["x", None, ""]),
                         self.NAME)
        self.assertEqual(rm.label(annex, True), "Ricoh SP 112SU on "
                         "192.168.88.7 (print server, queue Annex)")
        self.assertEqual(rm.printer_uri("fd00::1", 8631, "Q"),
                         "ipp://[fd00::1]:8631/printers/Q")
        self.assertEqual(rm.printer_uri("h", 631, "a b", "ricohnet"),
                         "ricohnet://h:631/printers/a%20b")
        for model, ppd in ((MODEL, "Ricoh-SP_112SU.ppd"),
                           ("Ricoh SP 111 DDST, ricoh-sp1xx 1.0.0",
                            "Ricoh-SP_111.ppd"),
                           ("Ricoh SP 110SF DDST, ricoh-sp1xx 1.0.0",
                            "Ricoh-SP_110SF.ppd"),
                           ("", "Ricoh-SP_112.ppd"),
                           ("Ricoh SP 150SU, ricoh-sp1xx", "Ricoh-SP_112.ppd")):
            self.assertEqual(rm.model_ppd(model),
                             ("lsb/usr/ricoh-sp1xx/" + ppd,
                              os.path.join(rm.PPD_DIR, ppd)), model)
        self.assertEqual(rm.model_name(""), "Ricoh SP 1xx")

    def test_find_queues(self):
        want = {"host": "192.168.88.7", "port": 631, "model": MODEL,
                "queue": "RICOH_SP_112SU_DDST",
                "uri": "ipp://192.168.88.7:631/printers/RICOH_SP_112SU_DDST"}
        self.assertEqual(self.find("192.168.88.7"), [want])
        self.assertEqual(self.made, [("192.168.88.7", 631, 5)])
        found = self.find("ipp://[fd00::1]:8631/printers/ricoh_sp_112su_ddst")
        self.assertEqual(found, [dict(
            want, host="fd00::1", port=8631,
            uri="ipp://[fd00::1]:8631/printers/RICOH_SP_112SU_DDST")])
        self.assertEqual(self.made[-1], ("fd00::1", 8631, 5))
        two = dict(self.PRINTERS, Annex=self.PRINTERS["RICOH_SP_112SU_DDST"])
        self.assertEqual([q["queue"] for q in self.find("h", two)],
                         ["Annex", "RICOH_SP_112SU_DDST"])

        hp = {"HP": self.PRINTERS["HP"], "U": self.PRINTERS["Unshared"]}
        self.assertEqual(self.error(self.find, "192.168.88.7", hp),
                         "The print server at 192.168.88.7:631 shares no "
                         "printer with the Ricoh SP 1xx driver (found: HP).")
        self.assertIn("(found: HP)",
                      self.error(self.find, "ipp://192.168.88.7/printers/hp"))
        self.assertEqual(self.error(self.find, "192.168.88.7", {}),
                         "The print server at 192.168.88.7:631 shares no "
                         "printers. Run server-setup.sh there.")
        for fail in (RuntimeError("failed to connect to server"),
                     ConnectionRefusedError(), TimeoutError()):
            self.assertEqual(self.error(self.find, "192.168.88.7", fail=fail),
                             "Cannot connect to the print server at "
                             "192.168.88.7:631. Is it on and on this network?")
        self.assertEqual(self.error(self.find, "nowhere.lan",
                                    fail=socket.gaierror()),
                         "Unknown print server address: nowhere.lan.")
        n = len(self.made)
        self.assertIn("not an address", self.error(self.find, "h:x"))
        self.assertEqual(len(self.made), n)  # never tried
        cups = self.rm.cups
        if cups is None:
            return
        self.assertEqual(self.error(self.find, "h/printers/Nope"),
                         "The print server at h:631 has no printer Nope.")
        self.assertIn("refuses this computer (Forbidden)", self.error(
            self.find, "h", fail=cups.IPPError(1025, "Forbidden")))
        with socket.socket() as s:  # a port nothing listens on
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.assertIn("Cannot connect", self.error(
            self.rm.find_queues, "127.0.0.1:%d" % port, timeout=2))

    def test_create_queue(self):
        rm = self.rm
        os.environ["FAKE_LPINFO"] = (
            "drv:///sample.drv/generic.ppd Generic PostScript Printer\n"
            "lsb/usr/ricoh-sp1xx/Ricoh-SP_112SU.ppd.orig Old copy\n"
            "lsb/usr/ricoh-sp1xx/Ricoh-SP_112SU.ppd " + MODEL)
        self.assertEqual(rm.create_queue(self.SERVER), self.NAME)
        self.assertEqual(self.calls(), [["lpinfo", "-m"],
                                        ["lpadmin"] + self.ARGS])
        # CUPS does not list it yet: the PPD file, if there is one.
        os.environ["FAKE_LPINFO"] = ""
        os.remove(self.admin_log)
        self.assertIn("run ./install.sh first",
                      self.error(rm.create_queue, self.SERVER))
        self.assertEqual(self.calls(), [["lpinfo", "-m"]])
        ppd = os.path.join(rm.PPD_DIR, "Ricoh-SP_112SU.ppd")
        os.makedirs(rm.PPD_DIR)
        open(ppd, "w").close()
        os.remove(self.admin_log)
        rm.create_queue(self.SERVER)
        self.assertEqual(self.calls()[1], ["lpadmin"] + self.ARGS[:5] +
                         ["-P", ppd] + self.ARGS[7:])
        # A second queue of the server: never lpadmin -p on the first's.
        os.remove(self.admin_log)
        annex = dict(self.SERVER, queue="Annex")
        self.assertEqual(rm.create_queue(annex, taken=[self.NAME]),
                         self.NAME + "_Annex")
        self.assertEqual(self.calls()[1], [
            "lpadmin", "-p", self.NAME + "_Annex", "-E", "-v",
            "ricohnet://192.168.88.7:631/printers/Annex", "-P", ppd,
            "-D", "Ricoh SP 112SU on 192.168.88.7 (print server, queue "
            "Annex)"] + self.ARGS[9:])

    def test_tools_in_sbin(self):
        # Debian and openSUSE have lpinfo and lpadmin in /usr/sbin, which a
        # user's PATH does not have.
        rm = self.rm
        sbin = os.path.join(os.path.dirname(self.bin), "sbin")
        os.makedirs(sbin)
        for name in ("lpinfo", "lpadmin"):
            os.rename(os.path.join(self.bin, name), os.path.join(sbin, name))
        os.environ["FAKE_LPINFO"] = "lsb/usr/ricoh-sp1xx/Ricoh-SP_112SU.ppd x"
        os.environ["FAKE_LPADMIN"] = "deny"
        with mock.patch.object(rm, "SBIN", sbin):
            self.assertEqual(rm.create_queue(self.SERVER), self.NAME)
            rm.remove_queue(self.NAME)
        lpadmin = os.path.join(sbin, "lpadmin")
        self.assertEqual(self.calls(), [
            ["lpinfo", "-m"], ["lpadmin"] + self.ARGS,
            ["pkexec", lpadmin] + self.ARGS, ["lpadmin"] + self.ARGS,
            ["lpadmin", "-x", self.NAME], ["pkexec", lpadmin, "-x", self.NAME],
            ["lpadmin", "-x", self.NAME]])

    def test_create_queue_as_administrator(self):
        rm = self.rm
        os.environ["FAKE_LPINFO"] = "lsb/usr/ricoh-sp1xx/Ricoh-SP_112SU.ppd x"
        os.environ["FAKE_LPADMIN"] = "deny"
        lpadmin = os.path.join(self.bin, "lpadmin")
        self.assertEqual(rm.create_queue(self.SERVER), self.NAME)
        self.assertEqual(self.calls()[1:], [["lpadmin"] + self.ARGS,
                                            ["pkexec", lpadmin] + self.ARGS,
                                            ["lpadmin"] + self.ARGS])
        sudo = shlex.join(["sudo", "lpadmin"] + self.ARGS)
        os.environ["FAKE_PKEXEC"] = "fail"
        msg = self.error(rm.create_queue, self.SERVER)
        self.assertIn("(Error executing command as another user: Not "
                      "authorized). Run this in a terminal:\n  " + sudo, msg)
        # Another failure: no administrator would help.
        os.environ["FAKE_LPADMIN"] = 'lpadmin: Bad device-uri "ipp".'
        os.remove(self.admin_log)
        msg = self.error(rm.create_queue, self.SERVER)
        self.assertEqual(msg, 'lpadmin failed (lpadmin: Bad device-uri '
                              '"ipp".). Run this in a terminal to try again:'
                              '\n  ' + sudo)
        self.assertEqual(len(self.calls()), 2)  # lpinfo, lpadmin
        # Installed before the ricohnet backend came.
        os.environ["FAKE_LPADMIN"] = ('lpadmin: Bad device-uri scheme '
                                      '"ricohnet".')
        self.assertIn("no ricohnet backend yet: run ./install.sh again",
                      self.error(rm.create_queue, self.SERVER))
        os.environ["FAKE_LPADMIN"] = "deny"
        os.remove(os.path.join(self.bin, "pkexec"))
        os.remove(self.admin_log)
        msg = self.error(rm.create_queue, self.SERVER)
        self.assertEqual(msg, "Changing printers needs an administrator on "
                              "this computer (lpadmin: Forbidden). Run this "
                              "in a terminal:\n  " + sudo)
        self.assertEqual(len(self.calls()), 2)

    def test_remove_queue(self):
        rm = self.rm
        rm.remove_queue(self.NAME)
        os.environ["FAKE_LPADMIN"] = ("lpadmin: The printer or class does "
                                      "not exist.")
        rm.remove_queue(self.NAME)  # gone already
        os.environ["FAKE_LPADMIN"] = "deny"
        rm.remove_queue(self.NAME)
        x = ["-x", self.NAME]
        self.assertEqual(self.calls(), [
            ["lpadmin"] + x, ["lpadmin"] + x, ["lpadmin"] + x,
            ["pkexec", os.path.join(self.bin, "lpadmin")] + x,
            ["lpadmin"] + x])
        os.environ["FAKE_LPADMIN"] = "lpadmin: Unable to connect to server"
        self.assertIn("sudo lpadmin -x " + self.NAME,
                      self.error(rm.remove_queue, self.NAME))


def _http_answer(status, body, kind="application/json"):
    return (b"HTTP/1.1 %d X\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
            b"Connection: close\r\n\r\n%s" % (status, kind.encode(),
                                              len(body), body))


@unittest.skipUnless(os.path.exists(FAKE_TOOL), "make fake first")
class RemoteStatus(unittest.TestCase):
    """remote.StatusService against server/ricoh-sp1xx-server on the fake
    tool."""

    rm = _remote_module()
    PIN = StatusServer.PIN
    # StatusServer's fixture: the server on 127.0.0.1 with the fake tool.
    setUp, tearDown, stop, start, set_pin, plug, tool = (
        StatusServer.setUp, StatusServer.tearDown, StatusServer.stop,
        StatusServer.start, StatusServer.set_pin, StatusServer.plug,
        StatusServer.tool)

    def service(self):
        return self.rm.StatusService("127.0.0.1", self.port)

    def refused(self, code, fn, *args):
        with self.assertRaises(self.rm.Refused) as cm:
            fn(*args)
        self.assertEqual(cm.exception.code, code, str(cm.exception))
        return str(cm.exception)

    def answering(self, answer, delay=0):
        """A port that answers every request with `answer` (None: never)
        after `delay` s; returns it and the list of connections taken."""
        srv = socket.create_server(("127.0.0.1", 0))
        srv.settimeout(0.05)
        conns, done = [], threading.Event()

        def serve():
            while not done.is_set():
                try:
                    c, _ = srv.accept()
                except TimeoutError:
                    continue
                conns.append(c)
                c.recv(65536)
                time.sleep(delay)
                if answer is not None:
                    c.sendall(answer)
                    c.close()
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()

        def end():
            done.set()
            thread.join()
            srv.close()
            for c in conns:
                c.close()
        self.addCleanup(end)
        return srv.getsockname()[1], conns

    def test_reads(self):
        self.start()
        svc = self.service()
        hello = svc.hello()
        self.assertEqual((hello["service"], hello["api"], hello["writes"]),
                         ("ricoh-sp1xx", 1, False))
        # Never through a proxy: the print server is on this network.
        r = subprocess.run(
            [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r); "
             "from ricoh_monitor import remote; print(remote.StatusService("
             "'127.0.0.1', %d).hello()['service'])"
             % (os.path.join(ROOT, "gui"), self.port)],
            env=dict(os.environ, http_proxy="http://127.0.0.1:9", no_proxy=""),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout, "ricoh-sp1xx\n", r.stderr)
        state = svc.state()
        self.assertEqual((state["busy"], state["status"]),
                         (None, self.tool("status")))
        for kind, cmd in (("info", "info"), ("counters", "counters"),
                          ("joblog", "joblog"), ("settings", "get")):
            self.assertEqual(svc.read(kind), self.tool(cmd), kind)
            self.assertEqual(svc.read(kind, fresh=True), self.tool(cmd), kind)
        self.assertIs(svc.read("schema", fresh=True)["writes_enabled"], False)
        self.refused("not_found", svc.read, "nope")
        self.start(FAKEUSB_ABSENT="1")  # the tool's errors are data
        self.assertIn("not found", self.service().read("info")["error"])

    def test_writes(self):
        self.start()
        values = {"low_humidity": True, "image_density": 2}
        self.assertIn("server-setup.sh --pin", self.refused(
            "no_pin", self.service().set, values, self.PIN))
        self.set_pin()
        self.start()
        svc = self.service()
        self.refused("pin_required", svc.set, values, "")
        self.assertEqual(self.refused("pin_wrong", svc.set, values,
                                      "pin-4712"), "Wrong PIN.")
        self.refused("pin_wrong", svc.set, values, "pïn-4711")  # unsendable
        self.assertEqual(svc.set(values, self.PIN), {"ok": True})
        got = svc.read("settings")["values"]
        self.assertEqual((got["low_humidity"], got["image_density"]), (1, 2))
        self.assertIn("out of range", svc.set({"energy_saver_2_timer": 999},
                                              self.PIN)["error"])
        self.assertEqual(svc.report("test", self.PIN), {"ok": True})
        self.refused("bad_request", svc.report, "registration", self.PIN)
        self.plug(printing=True)
        self.assertIn("printing", self.refused("busy", svc.report, "test",
                                               self.PIN))
        for _ in range(5):
            self.refused("pin_wrong", svc.report, "test", "wrong")
        self.assertIn("Too many wrong PINs", self.refused(
            "pin_locked", svc.report, "test", self.PIN))
        self.start(RICOH_DISABLE_WRITES="1")
        self.assertIn("RICOH_DISABLE_WRITES", self.refused(
            "writes_disabled", self.service().set, values, self.PIN))

    def test_no_service(self):
        rm = self.rm
        with socket.socket() as s:  # a port nothing listens on
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with self.assertRaises(rm.Unavailable) as cm:
            rm.StatusService("127.0.0.1", port).state()
        self.assertEqual(str(cm.exception), (
            "No live status from the print server at 127.0.0.1 (port %d): "
            "run server-setup.sh there again to add it, or check that it is "
            "on." % port))
        # Something else on that port.
        port, _ = self.answering(_http_answer(404, b"<h1>Not Found</h1>",
                                              "text/html"))
        with self.assertRaises(rm.Unavailable):
            rm.StatusService("127.0.0.1", port).hello()
        for answer in (_http_answer(200, b"<html>"), b"garbage\r\n\r\n"):
            port, _ = self.answering(answer)
            with self.assertRaises(rm.RemoteError) as cm:
                rm.StatusService("127.0.0.1", port).hello()
            self.assertNotIsInstance(cm.exception, rm.Unavailable)
        port, _ = self.answering(_http_answer(500, b'{"error": "Oops."}'))
        self.assertEqual(self.refused("", rm.StatusService("127.0.0.1",
                                                           port).hello),
                         "Oops.")
        # Taken, never answered: a plain error, and the write is not sent
        # again.
        port, conns = self.answering(None)
        with mock.patch.object(rm, "READ_TIMEOUT", 0.3):
            with self.assertRaises(rm.RemoteError) as cm:
                rm.StatusService("127.0.0.1", port).set({"x": 1}, self.PIN)
        self.assertEqual(str(cm.exception), "The print server's status "
                         "service at 127.0.0.1:%d does not answer." % port)
        time.sleep(0.2)
        self.assertEqual(len(conns), 1)

    def test_timeouts(self):
        rm = self.rm
        # Connected within CONNECT_TIMEOUT, the answer is waited for up to
        # READ_TIMEOUT: the server waits for the printer (up to 45 s).
        port, _ = self.answering(_http_answer(200, b'{"service": "x"}'),
                                 delay=0.8)
        with mock.patch.object(rm, "CONNECT_TIMEOUT", 0.2), \
                mock.patch.object(rm, "READ_TIMEOUT", 10):
            self.assertEqual(rm.StatusService("127.0.0.1", port).hello(),
                             {"service": "x"})
        # A connection that times out: a firewall drops the port where
        # the service is not set up (postmarketOS's does).
        with mock.patch("socket.create_connection",
                        side_effect=TimeoutError("timed out")):
            with self.assertRaises(rm.Unavailable):
                rm.StatusService("192.0.2.1").state()
        # The app quits: abort() ends a wait at once.
        port, conns = self.answering(None)
        failed = []

        def ask():
            try:
                rm.StatusService("127.0.0.1", port).state()
            except rm.RemoteError as e:
                failed.append(e)
        with mock.patch.object(rm, "READ_TIMEOUT", 30):
            t = threading.Thread(target=ask, daemon=True)
            t.start()
            end = time.monotonic() + 10
            while not conns and time.monotonic() < end:
                time.sleep(0.01)
            time.sleep(0.2)  # sent, waiting for the answer
            begun = time.monotonic()
            rm.abort()
            t.join(10)
        self.assertLess(time.monotonic() - begun, 3)
        self.assertEqual(len(failed), 1)
        self.assertNotIsInstance(failed[0], rm.Unavailable)


@unittest.skipUnless(shutil.which("cupstestppd"), "cupstestppd not available")
class Ppd(unittest.TestCase):
    def test_ppds_pass(self):
        out = os.path.join(ROOT, "ppd", "out")
        files = sorted(f for f in os.listdir(out) if f.endswith(".ppd"))
        self.assertEqual(len(files), 9)
        r = subprocess.run(["cupstestppd", "-I", "filters", "-W", "all"] +
                           [os.path.join(out, f) for f in files],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("WARN", r.stdout)

    def test_scan_text_option(self):
        with open(os.path.join(ROOT, "ppd", "out", "Ricoh-SP_112SU.ppd"),
                  encoding="latin-1") as f:
            text = f.read()
        quality = text[text.index("*OpenGroup: RicohQuality"):
                       text.index("*CloseGroup: RicohQuality")]
        self.assertIn("*OpenUI *RicohScanText/Scanned text (darker, bolder): "
                      "PickOne\n*OrderDependency: 40 AnySetup *RicohScanText\n"
                      "*DefaultRicohScanText: Off\n", quality)
        self.assertEqual(re.findall(r"^\*RicohScanText (\w+)/", quality, re.M),
                         ["Off", "Darker", "Bold", "Bolder"])


INSTALL = os.path.join(ROOT, "install.sh")

# lpstat, lpoptions, sudo, doas and cupsctl for install.sh's queue
# migration (FAKE_ADMIN is lpinfo and lpadmin); each logs its argv. The
# CUPS queues are FAKE_QUEUES: [[name, device URI, printer-make-and-model
# or None]]. sudo runs only the fakes; the other names (building,
# installing, restarting) must never run here: they fail.
FAKE_INSTALL = r'''
import json, os, sys
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
with open(os.environ["FAKEADMIN_LOG"], "a") as fh:
    fh.write(json.dumps([name] + args) + "\n")
queues = json.loads(os.environ["FAKE_QUEUES"])
if name == "lpstat":
    if args == ["-r"]:
        print("scheduler is running")
    elif args == ["-v"]:
        for q, uri, _ in queues:
            print("device for %s: %s" % (q, uri))
    elif len(args) == 2 and args[0] == "-p":
        print("printer %s is idle.  enabled since Mon Nov 30 10:00:00 2026"
              % args[1])
    else:
        sys.exit("lpstat: unexpected %s" % args)
elif name == "lpoptions":
    if len(args) != 2 or args[0] != "-p":
        sys.exit("lpoptions: only reading is allowed here")
    for q, uri, model in queues:
        if q == args[1]:
            # As lpoptions lists them: sorted, a value with spaces quoted.
            # printer-info names another model: only the PPD's counts.
            opts = ["copies=1", "device-uri=" + uri,
                    "printer-info='Ricoh SP 110 on h (print server)'"]
            if model is not None:
                opts.append("printer-make-and-model=" +
                            ("'%s'" % model if " " in model else model))
            print(" ".join(opts + ["printer-state=3"]))
            break
    else:
        sys.exit("lpoptions: The printer or class does not exist.")
elif name in ("sudo", "doas"):
    cmd = args
    while cmd and (cmd[0] == "env" or "=" in cmd[0]):
        cmd = cmd[1:]
    here = os.path.dirname(os.path.abspath(sys.argv[0]))
    if not cmd or os.sep in cmd[0] or \
            not os.path.exists(os.path.join(here, cmd[0])):
        sys.exit("%s: refusing to run %s" % (name, args))
    os.execvp(args[0], args)
elif name != "cupsctl":
    sys.exit("%s must not run in this test" % name)
'''


class Install(unittest.TestCase):
    """install.sh's queue migration, run alone (RICOH_SP1XX_TEST_PPDDIR:
    nothing is built or installed) with fake CUPS tools and sudo: Ricoh SP
    1xx queues get the new PPD by model name, which keeps their option
    defaults; print server queues (ricohnet://) keep their URI and take
    the model from their current PPD's printer-make-and-model."""

    TRAPS = ("make", "pkg-config", "dnf", "udevadm", "systemctl",
             "rc-service", "cupsenable")

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        # The PPDs ppd/generate.py makes, as make install installs them.
        cls.ppddir = os.path.join(cls.tmp.name, "ppd")
        subprocess.run([sys.executable, "-I",
                        os.path.join(ROOT, "ppd", "generate.py"), cls.ppddir],
                       check=True, capture_output=True)
        listed = []
        for f in sorted(os.listdir(cls.ppddir)):
            with open(os.path.join(cls.ppddir, f), encoding="latin-1") as fh:
                nick = re.search(r'^\*NickName: "(.*)"', fh.read(), re.M)
            listed.append("lsb/usr/ricoh-sp1xx/%s %s" % (f, nick.group(1)))
        cls.listed = "\n".join(listed)
        cls.bin = os.path.join(cls.tmp.name, "bin")
        os.makedirs(cls.bin)
        fakes = [("lpinfo", FAKE_ADMIN), ("lpadmin", FAKE_ADMIN)]
        fakes += [(n, FAKE_INSTALL) for n in ("lpstat", "lpoptions", "sudo",
                                              "doas", "cupsctl") + cls.TRAPS]
        for name, script in fakes:
            path = os.path.join(cls.bin, name)
            with open(path, "w") as fh:
                fh.write("#!%s -I\n%s" % (sys.executable, script))
            os.chmod(path, 0o755)
        cls.log = os.path.join(cls.tmp.name, "admin.log")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def install(self, queues, *args, listed=True):
        """Run install.sh on these queues: (its output, the lpadmin calls,
        the queues lpoptions was asked about)."""
        if os.path.exists(self.log):
            os.remove(self.log)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FAKE_", "RICOH_"))}
        env.update(PATH=self.bin + os.pathsep + env.get("PATH", os.defpath),
                   FAKEADMIN_LOG=self.log, FAKE_QUEUES=json.dumps(queues),
                   FAKE_LPINFO=self.listed if listed else "",
                   RICOH_SP1XX_TEST_PPDDIR=self.ppddir)
        r = subprocess.run(["sh", INSTALL, *args], env=env, text=True,
                           capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.log) as fh:
            calls = [json.loads(line) for line in fh]
        names = [c[0] for c in calls]
        for trap in self.TRAPS:
            self.assertNotIn(trap, names)
        lpadmin = [c[1:] for c in calls if c[0] == "lpadmin"]
        if os.getuid() != 0:  # every change through sudo
            self.assertEqual([c[2:] for c in calls
                              if c[:2] == ["sudo", "lpadmin"]], lpadmin)
        return (r.stdout, lpadmin,
                [c[2] for c in calls if c[0] == "lpoptions"])

    @staticmethod
    def by_model(queue, ppd):
        return [["-p", queue, "-m", "lsb/usr/ricoh-sp1xx/" + ppd]] * 2

    def test_print_server_queues_keep_their_uri(self):
        queues = [
            # As ricoh-monitor's Print server... adds it.
            ["Ricoh_SP_112SU_on_192_168_88_7",
             "ricohnet://192.168.88.7:631/printers/RICOH_SP_112SU_DDST",
             MODEL],
            # By hand as in README.md; an older driver's PPD.
            ["Annex", "ricohnet://[fd00::7]:8631/printers/Annex",
             "Ricoh SP 111SF DDST, ricoh-sp1xx 0.9.0"],
            ["Small", "ricohnet://printserver.lan/printers/Q",
             "Ricoh SP 110 DDST, ricoh-sp1xx 1.0.0"],
            # Looks like a USB queue's URI to a careless match: never
            # turned into ricohsp://.
            ["Odd", "ricohnet://h/printers/RICOH%20SP%20111SU?serial=X1",
             "Ricoh-SP_111SU"]]
        for args in ((), ("--keep-usb",)):
            out, lpadmin, asked = self.install(queues, *args)
            self.assertEqual(lpadmin, (
                self.by_model("Ricoh_SP_112SU_on_192_168_88_7",
                              "Ricoh-SP_112SU.ppd") +
                self.by_model("Annex", "Ricoh-SP_111SF.ppd") +
                self.by_model("Small", "Ricoh-SP_110.ppd") +
                self.by_model("Odd", "Ricoh-SP_111SU.ppd")))
            self.assertEqual(asked, [q[0] for q in queues])
            self.assertIn("  Annex: ricohnet://[fd00::7]:8631/printers/Annex"
                          "\n    -> lsb/usr/ricoh-sp1xx/Ricoh-SP_111SF.ppd\n",
                          out)
            self.assertNotIn("No existing queue found", out)
        # CUPS does not list the PPDs yet: the file.
        out, lpadmin, _ = self.install(queues[1:2], listed=False)
        self.assertEqual(lpadmin, [["-p", "Annex", "-P", os.path.join(
            self.ppddir, "Ricoh-SP_111SF.ppd")]])
        self.assertIn("warning: CUPS does not list "
                      "lsb/usr/ricoh-sp1xx/Ricoh-SP_111SF.ppd yet", out)

    def test_usb_queues_migrate_as_before(self):
        queues = [["RICOH_SP_112SU_DDST",
                   "usb://RICOH/SP%20112SU%20DDST?serial=X004M531945", None],
                  ["SP-111", "ricohsp://RICOH/SP%20111?serial=Y1", None]]
        _, lpadmin, asked = self.install(queues)
        self.assertEqual(lpadmin, (
            [["-p", "RICOH_SP_112SU_DDST", "-v",
              "ricohsp://RICOH/SP%20112SU?serial=X004M531945"]] +
            self.by_model("RICOH_SP_112SU_DDST", "Ricoh-SP_112SU.ppd") +
            self.by_model("SP-111", "Ricoh-SP_111.ppd")))
        self.assertEqual(asked, [])  # their URI names the model
        _, lpadmin, _ = self.install(queues, "--keep-usb")
        self.assertEqual(lpadmin, (
            self.by_model("RICOH_SP_112SU_DDST", "Ricoh-SP_112SU.ppd") +
            self.by_model("SP-111", "Ricoh-SP_111.ppd")))

    def test_unknown_model_falls_back_to_sp_112(self):
        uri = "ricohnet://192.168.88.7:631/printers/Q%d"
        models = [None, "Unknown", "Local Raw Printer",
                  "Ricoh SP 150SU DDST, ricoh-sp1xx 1.0.0",
                  "Ricoh SP 112E DDST, ricoh-sp1xx 1.0.0"]  # no such PPD
        queues = [["Q%d" % i, uri % i, m] for i, m in enumerate(models)]
        _, lpadmin, _ = self.install(queues)
        self.assertEqual(lpadmin, sum((self.by_model(q[0], "Ricoh-SP_112.ppd")
                                       for q in queues), []))

    def test_other_queues_are_left_alone(self):
        others = [
            ["HP", "usb://HP/LaserJet%201020?serial=00CNBW1",
             "HP LaserJet 1020"],
            # The print server's queue found by itself (driverless IPP).
            ["RICOH_SP_112SU_DDST_192_168_88_7",
             "ipp://192.168.88.7:631/printers/RICOH_SP_112SU_DDST",
             "RICOH SP 112SU DDST, driverless 2.0"],
            ["Browsed", "implicitclass://RICOH_SP_112SU_DDST/", MODEL]]
        for queues in (others, []):
            out, lpadmin, asked = self.install(queues)
            self.assertEqual((lpadmin, asked), ([], []))
            self.assertIn("No existing queue found.", out)
        net = ["Net", "ricohnet://192.168.88.7:631/printers/Q", MODEL]
        out, lpadmin, asked = self.install(others + [net])
        self.assertEqual(lpadmin, self.by_model("Net", "Ricoh-SP_112SU.ppd"))
        self.assertEqual(asked, ["Net"])
        self.assertNotIn("No existing queue found.", out)


def _pdf_modules():
    sys.path.insert(0, os.path.join(ROOT, "gui"))
    try:
        from ricoh_monitor import pdfbold, pdffile, pdfsecurity, pdfsyntax  # no Qt needed
        return pdfbold, pdffile, pdfsecurity, pdfsyntax
    finally:
        sys.path.pop(0)


PDF_CORPUS = os.path.join(ROOT, "android", "app", "src", "test", "resources", "pdf")


class PdfBold(unittest.TestCase):
    """The PDF "Bold text" rewrite and decryptor (gui/ricoh_monitor/pdf*.py),
    ported from the Android app with its tests (PdfBoldTest.kt, and the
    corpus checks of PdfDecryptorTest.kt)."""

    pdfbold, pdffile, pdfsecurity, syn = _pdf_modules()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pdfbold-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ PDFs

    @staticmethod
    def pdf(content, resources="", more=(), filter=None, encode=None, page=""):
        """A one-page PDF: [content] streams, page [resources] (a dictionary
        body), [more] objects from number 6."""
        def latin1(s):
            return s.encode("latin-1")
        encode = encode or latin1
        objs = []
        nums = [6 + len(more) + i for i in range(len(content))]
        objs.append(latin1("<< /Type /Catalog /Pages 2 0 R >>"))
        objs.append(latin1("<< /Type /Pages /Kids [3 0 R] /Count 1 >>"))
        objs.append(latin1(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Contents [%s] "
            "/Resources << /Font << /F1 5 0 R >> %s >> %s>>"
            % (" ".join("%d 0 R" % n for n in nums), resources, page)))
        objs.append(latin1("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"))  # 4: unused
        objs.append(latin1("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"))  # 5
        objs += [latin1(m) for m in more]
        for c in content:
            data = encode(c)
            head = "<< /Length %d%s >>\nstream\n" % (len(data), " /Filter " + filter if filter else "")
            objs.append(latin1(head) + data + b"\nendstream")
        out = bytearray(b"%PDF-1.7\n")
        offs = []
        for i, o in enumerate(objs):
            offs.append(len(out))
            out += b"%d 0 obj\n" % (i + 1) + o + b"\nendobj\n"
        x = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
        for o in offs:
            out += b"%010d 00000 n \n" % o
        out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)
        return bytes(out)

    @staticmethod
    def form(content):
        """A form XObject's object body with [content]."""
        return ("<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] /Resources << /Font << "
                "/F1 5 0 R >> >> /Length %d >>\nstream\n%s\nendstream" % (len(content), content))

    def bold(self, data, strength=0.04):
        """(the page's content, stats, the copy as a PdfFile)."""
        out = os.path.join(self.tmp, "bold.pdf")
        stats = self.pdfbold.make_bytes(data, strength, out)
        with open(out, "rb") as f:
            pdf = self.pdffile.PdfFile(f.read())
        pdf.open(None)
        self.assertFalse(pdf.repaired, "the copy's xref is broken")
        root = pdf.resolve(pdf.trailer.get("Root"))
        page = pdf.resolve(pdf.resolve(pdf.resolve(root.get("Pages")).get("Kids")).items[0])
        c = pdf.resolve(page.get("Contents"))
        if type(c) is self.syn.PdfStream:
            streams = [c]
        elif type(c) is self.syn.PdfArray:
            streams = [pdf.resolve(it) for it in c.items]
        else:
            streams = []
        return "\n".join(pdf.decode(s).decode("latin-1") for s in streams), stats, pdf

    def form_text(self, pdf, num):
        return self.ops(pdf.decode(pdf.resolve(self.syn.PdfRef(num, 0))).decode("latin-1"))

    @staticmethod
    def ops(s):
        """The operators of [s], white space collapsed (for "contains" checks)."""
        return re.sub(r"[ \t\n\x0b\x0c\r]+", " ", s).strip(" \t\n\x0b\x0c\r")

    # ----------------------------------------------------------- tests

    def test_plain_text_is_filled_and_stroked_in_its_colour(self):
        content, stats, _ = self.bold(self.pdf(["BT /F1 12 Tf 0 0 1 rg 10 10 Td (Hello) Tj ET"]))
        c = self.ops(content)
        self.assertTrue(c.startswith("q BT"), c)
        self.assertIn("2 Tr [] 0 d 1 j 0 0 1 RG 0.48 w (Hello) Tj ET Q", c)
        self.assertEqual(stats.shows, 1)

    def test_state_used_after_the_text_object_is_kept(self):
        # a font, a fill colour and a line width set inside BT and used after it (all legal)
        content, stats, _ = self.bold(self.pdf(
            ["BT /F1 12 Tf 1 0 0 rg 3 w (a) Tj ET 0 0 10 10 re f 0 0 m 5 5 l S BT (b) Tj ET"]))
        c = self.ops(content)
        # after the first Q the document's own state comes back before the drawing
        after_q = c[c.index("Q") + 1:c.index("re f")]
        self.assertTrue("/F1 12 Tf" in after_q and "1 0 0 rg" in after_q and "3 w" in after_q, after_q)
        # the second text object uses the font set in the first: still bold
        self.assertEqual(stats.shows, 2)

    def test_the_leading_set_by_TD_is_kept(self):
        # TD sets the leading that T* uses later
        content, _, _ = self.bold(self.pdf(
            ["BT /F1 12 Tf 10 700 Td (a) Tj 0 -14 TD (b) Tj ET BT 10 600 Td (c) Tj T* (d) Tj ET"]))
        c = self.ops(content)
        after_q = c[c.index("ET Q") + 4:c.index("BT 10 600")]
        self.assertIn("14 TL", after_q)

    def test_invisible_translucent_and_stroked_text_stay_as_they_are(self):
        content, stats, _ = self.bold(self.pdf(
            ["BT /F1 12 Tf 3 Tr (ocr) Tj ET "              # invisible (OCR layer)
             "BT /F1 12 Tf 1 Tr (outline) Tj ET "         # stroked
             "BT /F1 12 Tf 2 Tr 0.5 w (both) Tj ET "      # already filled and stroked
             "/GS1 gs BT /F1 40 Tf (WATERMARK) Tj ET"],   # translucent
            resources="/ExtGState << /GS1 << /ca 0.3 /CA 0.3 >> >>"))
        self.assertEqual(stats.shows, 0)
        self.assertFalse("2 Tr\n" in content and "q\nBT" in content, content)

    def test_text_objects_that_outline_or_clip_stay_as_they_are(self):
        content, stats, _ = self.bold(self.pdf(
            ["0 0 1 RG 0.2 w BT /F1 12 Tf (a) Tj 1 Tr (b) Tj ET "   # filled, then outlined
             "BT /F1 12 Tf 4 Tr (clip) Tj ET 0 0 50 50 re f "       # a clip (a Q would undo it)
             "BT /F1 12 Tf 7 Tr (clip only) Tj ET"]))
        self.assertEqual(stats.shows, 0)
        self.assertNotIn("2 Tr", content)

    def test_text_objects_holding_other_operators_stay_as_they_are(self):
        # renderers draw these, but a q/Q around them would change what they mean
        content, stats, _ = self.bold(self.pdf(
            ["BT /F1 12 Tf (a) Tj 0 0 5 5 re f ET "
             "BT q (b) Tj Q ET "
             "BT 2 0 0 2 0 0 cm (c) Tj ET "
             "BT (d) Tj BT (e) Tj ET "
             "BT /F1 12 Tf (plain) Tj ET"]))
        self.assertEqual(stats.shows, 1)
        self.assertEqual(content.count("2 Tr"), 1)
        self.assertIn("[] 0 d 1 j 0 G 0.48 w (plain) Tj ET Q", self.ops(content))

    def test_pattern_filled_text_stays_as_it_is(self):
        content, stats, _ = self.bold(self.pdf(
            ["/Pattern cs /P1 scn BT /F1 12 Tf (a) Tj ET "
             "/CS0 cs /P1 scn BT /F1 12 Tf (b) Tj ET "
             "0 g BT /F1 12 Tf (c) Tj ET"],
            resources="/ColorSpace << /CS0 [/Pattern /DeviceRGB] >> /Pattern << /P1 << >> >>"))
        self.assertEqual(stats.shows, 1)
        self.assertIn("0 G 0.48 w (c) Tj", self.ops(content))

    def test_type3_text_stays_as_it_is(self):
        # its glyphs are drawn by their own content, which would take up our stroke
        t3 = ("<< /Type /Font /Subtype /Type3 /FontBBox [0 0 1 1] /FontMatrix [0.001 0 0 0.001 0 0] "
              "/CharProcs << >> /Encoding << /Differences [] >> /FirstChar 0 /LastChar 0 "
              "/Widths [0] >>")
        content, stats, _ = self.bold(self.pdf(
            ["BT /F3 12 Tf (a) Tj ET "
             "BT /F1 12 Tf (b) Tj /F3 12 Tf (c) Tj ET "    # after bold text: the object stays
             "BT /F3 12 Tf (d) Tj /F1 12 Tf (e) Tj ET "    # before it: fine
             "/GS1 gs BT (f) Tj ET"],                      # set by gs
            resources="/Font << /F1 5 0 R /F3 6 0 R >> /ExtGState << /GS1 << /Font [6 0 R 12] >> >>",
            more=[t3]))
        self.assertEqual(stats.shows, 1)
        self.assertIn("0.48 w (e) Tj ET Q", self.ops(content))

    def test_translucent_strokes_and_blend_modes_stay_as_they_are(self):
        content, stats, _ = self.bold(self.pdf(
            ["/GS1 gs BT /F1 12 Tf (a) Tj ET "
             "/GS2 gs BT /F1 12 Tf (b) Tj ET "
             "/GS3 gs BT /F1 12 Tf (c) Tj ET"],
            resources="/ExtGState << /GS1 << /CA 0.5 >> /GS2 << /CA 1 /BM /Multiply >> "
                      "/GS3 << /BM [/Normal] >> >>"))
        self.assertEqual(stats.shows, 1)
        self.assertIn("0.48 w (c) Tj", self.ops(content))

    def test_forms_drawn_in_several_colours_are_bold_only_if_they_come_out_the_same(self):
        # Fm1 takes its colour from where it is drawn (red and blue); Fm2 sets its own
        _, stats, pdf = self.bold(self.pdf(
            ["1 0 0 rg /Fm1 Do /Fm2 Do 0 0 1 rg /Fm1 Do /Fm2 Do"],
            resources="/XObject << /Fm1 6 0 R /Fm2 7 0 R >>",
            more=[self.form("BT /F1 10 Tf (inherits) Tj ET"),
                  self.form("0 g BT /F1 10 Tf (own) Tj ET")]))
        self.assertEqual(self.form_text(pdf, 6), "BT /F1 10 Tf (inherits) Tj ET")
        self.assertIn("0 G 0.4 w (own) Tj", self.form_text(pdf, 7))
        self.assertEqual(stats.shows, 1)

    def test_forms_in_forms_get_the_colour_they_are_drawn_in(self):
        outer = ("<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] "
                 "/Resources << /Font << /F1 5 0 R >> /XObject << /In 7 0 R >> >> /Length 15 >>\n"
                 "stream\n0 1 0 rg /In Do\nendstream")
        _, stats, pdf = self.bold(self.pdf(
            ["1 0 0 rg /Out Do /Out Do"], resources="/XObject << /Out 6 0 R >>",
            more=[outer, self.form("BT /F1 10 Tf (inner) Tj ET")]))
        self.assertIn("0 1 0 RG 0.4 w (inner) Tj", self.form_text(pdf, 7))
        self.assertEqual(stats.shows, 1)

    def test_forms_with_their_own_resources_do_not_take_colour_spaces_by_name(self):
        # /CS0 is not in Fm1's own colour spaces: its text stays as it is. Fm3 has no colour
        # spaces at all: pdfium finds /CS0 in the page's, so it can be bold.
        content, stats, pdf = self.bold(self.pdf(
            ["/CS0 cs 0.5 sc /Fm1 Do /Fm3 Do 0 0 1 rg BT /F1 10 Tf (x) Tj /Fm2 Do ET"],
            resources="/ColorSpace << /CS0 [/Separation /Spot /DeviceGray << /FunctionType 2 "
                      "/Domain [0 1] /C0 [0] /C1 [1] /N 1 >>] >> "
                      "/XObject << /Fm1 6 0 R /Fm2 7 0 R /Fm3 8 0 R >>",
            more=[self.form("BT /F1 10 Tf (spot) Tj ET").replace(
                      "/Resources << ", "/Resources << /ColorSpace << /Other /DeviceRGB >> "),
                  self.form("BT /F1 10 Tf (in text) Tj ET"), self.form("BT /F1 10 Tf (page's) Tj ET")]))
        self.assertEqual(self.form_text(pdf, 6), "BT /F1 10 Tf (spot) Tj ET")
        self.assertIn("/CS0 CS 0.5 SC 0.4 w (page's) Tj", self.form_text(pdf, 8))
        # a form drawn inside a text object: that object stays, the form is bold
        self.assertIn("BT /F1 10 Tf (x) Tj /Fm2 Do ET", self.ops(content))
        self.assertNotIn("2 Tr", content)
        self.assertIn("0 0 1 RG 0.4 w (in text) Tj", self.form_text(pdf, 7))
        self.assertEqual(stats.shows, 2)

    def test_forms_inside_forms_learn_every_state_they_are_drawn_in(self):
        # F is drawn red at size 12, red at 10, then blue: its copies differ after the first two,
        # and G (drawn by F) is drawn red and blue, so it stays as it is
        f = ("<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] /Resources << /Font << /F1 5 0 R >> "
             "/XObject << /G 7 0 R >> >> /Length 28 >>\n"
             "stream\nBT 200 10 Td (x) Tj ET /G Do\nendstream")
        _, _, pdf = self.bold(self.pdf(
            ["1 0 0 rg BT /F1 12 Tf ET /F Do BT /F1 10 Tf ET /F Do 0 0 1 rg /F Do"],
            resources="/XObject << /F 6 0 R >>", more=[f, self.form("BT /F1 48 Tf (Gg) Tj ET")]))
        self.assertEqual(self.form_text(pdf, 7), "BT /F1 48 Tf (Gg) Tj ET")

    def test_forms_drawn_from_unreadable_content_stay_as_they_are(self):
        # F (drawn red, then blue) cannot be parsed to its end: the states G is drawn in through
        # it are not all known, so G stays as it is
        f = ("<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] /Resources << /Font << /F1 5 0 R >> "
             "/XObject << /G 7 0 R >> >> /Length 26 >>\nstream\n/G Do BT /F1 10 Tf [(trunc\nendstream")
        _, _, pdf = self.bold(self.pdf(
            ["1 0 0 rg /F Do 0 0 1 rg /F Do"],
            resources="/XObject << /F 6 0 R >>", more=[f, self.form("BT /F1 48 Tf (Gg) Tj ET")]))
        self.assertEqual(self.form_text(pdf, 7), "BT /F1 48 Tf (Gg) Tj ET")

    def test_content_streams_are_joined_with_a_space(self):
        # pdfium joins a page's streams with a space: a comment at the end of one runs on into the next
        content, _, _ = self.bold(self.pdf(["BT /F1 12 Tf (a) Tj ET % note", "0 0 300 300 re f"]))
        self.assertIn("% note 0 0 300 300 re f", content)

    def test_new_objects_do_not_take_the_numbers_of_missing_ones(self):
        # the page refers to object 20, which does not exist: the new content stream must not become it
        _, _, pdf = self.bold(self.pdf(["BT /F1 12 Tf (a) Tj ET"],
                                       resources="/Properties << /P 20 0 R >>"))
        root = pdf.resolve(pdf.trailer.get("Root"))
        page = pdf.resolve(pdf.resolve(pdf.resolve(root.get("Pages")).get("Kids")).items[0])
        self.assertGreater(page.get("Contents").num, 20)
        self.assertIsNone(pdf.resolve(self.syn.PdfRef(20, 0)))

    def test_colour_spaces_found_twice_are_compared_as_the_kotlin_does(self):
        # a form's colour space by name is its caller's only if both lookups give the same
        # object: a reference to the same one, or one object (the Kotlin compares identity,
        # and a dictionary read twice gives new objects); else the form stays as it is
        form = ("<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] /Resources << /Font << "
                "/F1 5 0 R >> /ColorSpace %s >> /Length 22 >>\nstream\nBT /F1 10 Tf (x) Tj ET\n"
                "endstream")
        cases = [  # the form's and the page's /ColorSpace, object 7, expected shows
            ("7 0 R", "7 0 R", "<< /CS0 /DeviceRGB >>", 1),
            ("7 0 R", "7 0 R", "<< /CS0 8 0 R >>", 2),
            ("<< /CS0 /DeviceRGB >>", "<< /CS0 /DeviceRGB >>", "<< >>", 1),
            ("7 0 R", "7 0 R", "<< /CS0 [/CalRGB << /WhitePoint [1 1 1] >>] >>", 1),
        ]
        for mine, page, seven, shows in cases:
            more = [form % mine, seven, "[/ICCBased 9 0 R]",
                    "<< /N 3 /Length 0 >>\nstream\n\nendstream"]
            _, stats, _ = self.bold(self.pdf(
                ["/CS0 cs 1 0 0 sc /Fm1 Do BT /F1 10 Tf (p) Tj ET"],
                resources="/ColorSpace %s /XObject << /Fm1 6 0 R >>" % page, more=more))
            self.assertEqual(stats.shows, shows, seven)

    def test_a_bare_sc_is_repeated_in_the_colour_space_it_works_in(self):
        # sc with no cs: in the colour space rg (or the initial gray) chose, whatever the stroke's is
        content, _, _ = self.bold(self.pdf(
            ["1 0 0 RG 0.5 sc BT /F1 12 Tf (a) Tj ET 0 G 1 0 0 rg 0 1 0 sc BT /F1 12 Tf (b) Tj ET"]))
        c = self.ops(content)
        self.assertIn("/DeviceGray CS 0.5 SC 0.48 w (a) Tj", c)
        self.assertIn("/DeviceRGB CS 0 1 0 SC 0.48 w (b) Tj", c)

    def test_translucent_groups_and_annotations_stay_as_they_are(self):
        # a group drawn at 30 % and an annotation at 30 %: an opaque gs inside does not make them opaque
        def opaque_inside(f):
            return f.replace("/Resources << ", "/Resources << /ExtGState << /O << /ca 1 >> >> ")
        group = opaque_inside(self.form("/O gs BT /F1 9 Tf (g) Tj ET")).replace(
            "/BBox", "/Group << /S /Transparency >> /BBox")

        def page(alpha):
            return self.bold(self.pdf(
                ["/T gs /G Do"],
                resources="/ExtGState << /T << /ca %s /CA %s >> >> /XObject << /G 6 0 R >>"
                          % (alpha, alpha),
                more=[group, "<< /Type /Annot /Subtype /Stamp /Rect [0 0 100 100] /CA %s "
                             "/AP << /N 8 0 R >> >>" % alpha,
                      opaque_inside(self.form("/O gs BT /F1 9 Tf (a) Tj ET"))],
                page="/Annots [7 0 R] "))[1]
        self.assertEqual(page("0.3").shows, 0)
        self.assertEqual(page("1").shows, 2)

    def test_the_outline_has_no_dashes_and_round_joins(self):
        content, _, _ = self.bold(self.pdf(["[3 1] 0 d 0 j BT /F1 12 Tf (a) Tj [2 2] 0 d (b) Tj ET"]))
        c = self.ops(content)
        self.assertIn("[] 0 d 1 j 0 G 0.48 w (a) Tj [2 2] 0 d [] 0 d 1 j (b) Tj ET Q", c)
        # and the document's own dash is back after the text
        self.assertIn("[2 2] 0 d", c[c.index("ET Q"):])

    def test_inline_image_data_is_not_read(self):
        # binary data containing "EI", "BT" and "Tj" between spaces
        img = "BI /W 4 /H 1 /BPC 8 /CS /G ID \u00ff EI BT \u0001\u00fe EI Q"
        content, stats, _ = self.bold(self.pdf(["q 4 0 0 1 0 0 cm %s BT /F1 9 Tf (x) Tj ET" % img]))
        self.assertIn(img, content)
        self.assertEqual(stats.shows, 1)

    def test_inline_images_end_where_their_data_ends(self):
        # data that holds " EI " followed by text: found by its size, or by decoding it
        import zlib
        raw = "a EI BT "
        stored = zlib.compress((raw * 3).encode(), 0)  # stored: bytes as they are
        images = [
            "BI /W 8 /H 1 /BPC 8 /CS /G ID %s\nEI" % raw,
            "BI /W 3 /H 1 /BPC 8 /CS /CS0 ID %s1\nEI" % raw,
            ("BI /W 8 /H 1 /IM true ID %s\nEI" % raw).replace("/W 8", "/W 64"),
            "BI /W 8 /H 3 /BPC 8 /CS /G /F /Fl ID " + stored.decode("latin-1") + "\nEI",
        ]
        for img in images:
            content, stats, _ = self.bold(self.pdf(["q %s Q BT /F1 9 Tf (x) Tj ET" % img],
                                                   resources="/ColorSpace << /CS0 /DeviceRGB >>"))
            self.assertIn(img, content)
            self.assertEqual(stats.shows, 1, img)

    def test_width_follows_the_text_matrix(self):
        content, _, _ = self.bold(self.pdf(["BT /F1 1 Tf 20 0 0 20 10 10 Tm (big) Tj ET"]))
        self.assertIn("0.8 w (big) Tj", self.ops(content))

    def test_forms_are_bold_in_the_colour_they_are_drawn_in(self):
        _, stats, pdf = self.bold(self.pdf(["1 0 0 rg /Fm1 Do"], resources="/XObject << /Fm1 6 0 R >>",
                                           more=[self.form("BT /F1 10 Tf (in a form) Tj ET")]))
        self.assertIn("2 Tr [] 0 d 1 j 1 0 0 RG 0.4 w (in a form) Tj", self.form_text(pdf, 6))
        self.assertEqual(stats.shows, 1)

    def test_a_text_object_may_span_content_streams(self):
        content, _, _ = self.bold(self.pdf(["BT /F1 10 Tf", "(split) Tj ET"]))
        self.assertIn("q BT /F1 10 Tf 2 Tr [] 0 d 1 j 0 G 0.4 w (split) Tj ET Q", self.ops(content))

    def test_every_filter_is_read(self):
        import zlib
        text = "BT /F1 10 Tf (filtered) Tj ET"

        def flate(s):
            return zlib.compress(s if isinstance(s, bytes) else s.encode())

        def a85(b):
            out = []
            for i in range(0, len(b), 4):
                n = min(4, len(b) - i)
                v = int.from_bytes(b[i:i + n] + bytes(4 - n), "big")
                c = []
                for _ in range(5):
                    c.append(chr(33 + v % 85))
                    v //= 85
                c = "".join(reversed(c))
                out.append("z" if n == 4 and c == "!!!!!" else c[:n + 1])
            return ("".join(out) + "~>").encode()

        def lzw(data):
            """LZW with EarlyChange 1, as PDF has it."""
            out = bytearray()
            buf = bits = 0
            width = 9

            def put(code):
                nonlocal buf, bits
                buf = (buf << width) | code
                bits += width
                while bits >= 8:
                    out.append((buf >> (bits - 8)) & 0xFF)
                    bits -= 8
            table = {bytes((c,)): c for c in range(256)}
            nxt = 258
            put(256)
            w = b""
            for byte in data:
                wc = w + bytes((byte,))
                if wc in table:
                    w = wc
                    continue
                put(table[w])
                table[wc] = nxt
                nxt += 1
                if nxt + 1 >= (1 << width) and width < 12:
                    width += 1
                w = bytes((byte,))
            if w:
                put(table[w])
            put(257)
            if bits > 0:
                out.append((buf << (8 - bits)) & 0xFF)
            return bytes(out)

        cases = {
            "/FlateDecode": flate,
            "/ASCIIHexDecode": lambda s: (s.encode().hex().upper() + ">").encode(),
            "/RunLengthDecode": lambda s: bytes((len(s) - 1,)) + s.encode() + bytes((128,)),
            "/ASCII85Decode": lambda s: a85(s.encode()),
            "[/ASCII85Decode /FlateDecode]": lambda s: a85(flate(s)),
            "/LZWDecode": lambda s: lzw(s.encode()),
        }
        for flt, enc in cases.items():
            content, stats, _ = self.bold(self.pdf([text], filter=flt, encode=enc))
            self.assertEqual(stats.shows, 1, flt)
            self.assertIn("(filtered) Tj ET Q", self.ops(content), flt)

    def test_an_object_whose_xref_offset_is_wrong_is_found_by_its_header(self):
        # the page tree's entry points past the end of the file (readers find it by scanning)
        good = self.pdf(["BT /F1 12 Tf (a) Tj ET"]).decode("latin-1")
        entry = list(re.finditer(r"(?m)^\d{10} 00000 n \r?\n", good))[1]  # object 2
        broken = (good[:entry.start()] + "4294967295 00000 n \n" + good[entry.end():]).encode("latin-1")
        _, stats, _ = self.bold(broken)
        self.assertEqual(stats.pages, 1)
        self.assertEqual(stats.shows, 1)

    def test_numbers_missing_from_the_copy_are_listed_as_free(self):
        # object 4 is free but referred to: the copy's table lists it as free too (a null), not missing
        good = self.pdf(["BT /F1 12 Tf (a) Tj ET"],
                        resources="/Properties << /P 4 0 R >>").decode("latin-1")
        entry = list(re.finditer(r"(?m)^\d{10} 00000 n \r?\n", good))[3]  # object 4
        freed = (good[:entry.start()] + "0000000000 00001 f \n" + good[entry.end():]).encode("latin-1")
        out = os.path.join(self.tmp, "freed.pdf")
        stats = self.pdfbold.make_bytes(freed, 0.04, out)
        self.assertEqual(stats.shows, 1)
        with open(out, "rb") as f:
            text = f.read().decode("latin-1")
        table = text[text.rindex("\nxref") + 1:text.rindex("trailer")]
        size = int(re.search(r"xref\s+0 (\d+)", table).group(1))
        rows = re.findall(r"(\d{10}) (\d{5}) ([nf])", table)
        self.assertEqual(len(rows), size)
        # the free ones are linked from entry 0
        free = int(rows[0][0])
        seen = set()
        while free != 0 and free not in seen:
            seen.add(free)
            self.assertEqual(rows[free][2], "f")
            free = int(rows[free][0])
        self.assertEqual(seen, {4})
        self.assertEqual(sum(1 for r in rows if r[2] == "f") - 1, len(seen))

    # ---------------------------------------------- the port's own API

    def test_strengths_encryption_and_notes(self):
        self.assertEqual(self.pdfbold.BOLD_STRENGTHS, [0.0, 0.02, 0.035, 0.055])
        self.assertEqual(len(self.pdfbold.BOLD_LABELS), 4)
        src = os.path.join(PDF_CORPUS, "q_r4_owner_only.pdf")  # encrypted, empty user password
        out = os.path.join(self.tmp, "b.pdf")
        with self.assertRaises(self.pdfbold.Encrypted):
            self.pdfbold.make(src, 0.035, out)
        stats = self.pdfbold.make(src, 0.035, out, password="")
        self.assertGreater(stats.shows, 0)
        self.assertEqual(sorted(os.listdir(self.tmp)), ["b.pdf"])  # no .plain or .part left
        with self.assertRaises(self.pdfbold.DecryptFailed) as cm:
            self.pdfbold.make(os.path.join(PDF_CORPUS, "q_r4_aes128_meta.pdf"), 0.035, out,
                              password="x")
        self.assertIs(cm.exception.result, self.pdfbold.WRONG_PASSWORD)
        plain = os.path.join(self.tmp, "plain.pdf")
        self.assertIs(self.pdfbold.decrypt(src, "", plain), self.pdfbold.DECRYPTED)
        self.assertGreater(self.pdfbold.make(plain, 0.035, out).shows, 0)
        # a scanned page (an image, no text): nothing to make bold, nothing unreadable
        stats = self.pdfbold.make_bytes(
            self.pdf(["q 10 0 0 10 0 0 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \x80 EI Q"]),
                                        0.035, out)
        self.assertEqual((stats.shows, stats.unreadable), (0, 0))
        # a filter we cannot read: an unreadable part
        stats = self.pdfbold.make_bytes(self.pdf(["BT (a) Tj ET"], filter="/JBIG2Decode"), 0.035, out)
        self.assertEqual((stats.shows, stats.unreadable), (0, 1))
        with self.assertRaises(self.pdfbold.PdfError):
            self.pdfbold.make_bytes(b"%PDF-1.7\nnothing here\n", 0.035, out)

    def test_number_format_is_the_jvm_one(self):
        fmt = self.pdfbold.fmt
        self.assertEqual([fmt(v) for v in (0.48, 0.42000000000000004, 1.0, 0.0, -0.0, 0.00005,
                                           1.00005, 0.12345, 12.5, float("nan"), float("inf"))],
                         ["0.48", "0.42", "1", "0", "-0", "0.0001", "1.0001", "0.1235", "12.5",
                          "NaN", "Infinity"])

    def test_pure_python_ciphers_match(self):
        sec = self.pdfsecurity
        key = bytes(range(32))
        data = bytes(range(256)) * 3
        for n in (16, 32):
            a = sec._PyAes(key[:n])
            enc = a.encrypt_cbc(bytes(16), data)
            self.assertEqual(a.decrypt_cbc(bytes(16), enc), data)
            if sec._Cipher is not None:
                self.assertEqual(enc, sec._aes_cbc(key[:n], bytes(16), data, True))
        # FIPS-197 C.1
        self.assertEqual(sec._PyAes(bytes.fromhex("000102030405060708090a0b0c0d0e0f")).encrypt_cbc(
            bytes(16), bytes.fromhex("00112233445566778899aabbccddeeff")).hex(),
            "69c4e0d86a7b0430d8cdb78070b4c55a")
        self.assertEqual(sec.rc4(b"Key", b"Plaintext").hex(), "bbf316e8d940af0ad3")
        # a whole AES-256 and RC4 file decrypted without the `cryptography` module
        saved = sec.use_cryptography
        try:
            sec.use_cryptography = False
            for name, pw in (("q_r6_aes256.pdf", "user-r6"), ("q_r3_rc4_128_objstm.pdf", "user-r3o")):
                self.assertIs(sec.decrypt(os.path.join(PDF_CORPUS, name), pw,
                                          os.path.join(self.tmp, "p.pdf")), sec.DECRYPTED, name)
        finally:
            sec.use_cryptography = saved

    # ------------------------------------------------------ the corpus

    @staticmethod
    def _rows(name):
        with open(os.path.join(PDF_CORPUS, name), encoding="utf-8") as f:
            return [line.rstrip("\n").split("\t") for line in f
                    if line.strip() and not line.startswith("#")]

    @staticmethod
    def _unescape(s):
        return "" if s == "-" else s.replace("\\t", "\t").replace("\\\\", "\\")

    def _pages(self, path):
        with open(path, "rb") as f:
            pdf = self.pdffile.PdfFile(f.read())
        pdf.open(None)
        root = pdf.resolve(pdf.trailer.get("Root"))
        return pdf, pdf.resolve(root.get("Pages")).get("Count").int

    def test_every_corpus_file_gets_a_bold_copy(self):
        """
        Every corpus file, decrypted where it is encrypted, makes a readable copy with its pages.
        """
        failures = []
        n = 0
        for f in self._rows("cases.tsv"):
            for name, pw in ((f[0], self._unescape(f[2])), (f[1], "")):
                n += 1
                plain = os.path.join(self.tmp, "plain.pdf")
                out = os.path.join(self.tmp, "bold.pdf")
                src = os.path.join(PDF_CORPUS, name)
                try:
                    r = self.pdfsecurity.decrypt(src, pw, plain)
                    inp = plain if r is self.pdfsecurity.DECRYPTED else src
                    stats = self.pdfbold.make(inp, 0.035, out)
                    _, a = self._pages(inp)
                    b_pdf, b = self._pages(out)
                    if b_pdf.repaired:
                        failures.append("%s: broken xref" % name)
                    if a != b:
                        failures.append("%s: %d pages became %d" % (name, a, b))
                    if stats.shows == 0:
                        failures.append("%s: no text made bold" % name)
                except Exception as e:  # noqa: BLE001
                    failures.append("%s: %s: %s" % (name, type(e).__name__, e))
        self.assertFalse(failures, "%d of %d:\n%s" % (len(failures), n,
                                                       "\n".join(sorted(set(failures)))))

    def _summary(self, path):
        """What must survive decryption (PdfDecryptorTest's Summary), read from a plain file."""
        syn = self.syn
        with open(path, "rb") as f:
            pdf = self.pdffile.PdfFile(f.read())
        pdf.open(None)

        def text(o):
            r = pdf.resolve(o)
            if r is None:
                return ""
            if type(r) is syn.PdfString:
                return r.bytes.hex()
            if type(r) is syn.PdfNumber:
                d = r.double
                if d is None:
                    return r.text
                return str(int(d)) if d == math.floor(d) else repr(d)
            if type(r) is syn.PdfArray:
                return "[" + ",".join(text(x) for x in r.items) + "]"
            if type(r) is syn.PdfName:
                return "/" + r.value
            return type(r).__name__

        def data(s):
            d = pdf.decode(s)
            return d if d is not None else s.data

        pages = []

        def collect(node, depth):
            if type(node) is not syn.PdfDict or depth > 64:
                return
            kids = pdf.resolve(node.get("Kids"))
            if type(kids) is not syn.PdfArray or node.name("Type") == "Page":
                pages.append(node)
            else:
                for k in kids.items:
                    collect(pdf.resolve(k), depth + 1)
        collect(pdf.resolve(pdf.resolve(pdf.trailer.get("Root")).get("Pages")), 0)
        out = []
        for page in pages:
            c = pdf.resolve(page.get("Contents"))
            streams = [c] if type(c) is syn.PdfStream else \
                [s for s in (pdf.resolve(x) for x in c.items) if type(s) is syn.PdfStream] \
                if type(c) is syn.PdfArray else []
            xo = {}
            res = pdf.resolve(page.get("Resources"))
            for kind in ("XObject", "Font"):
                x = pdf.resolve(res.get(kind)) if type(res) is syn.PdfDict else None
                if type(x) is not syn.PdfDict:
                    continue
                for k, v in x.map.items():
                    o = pdf.resolve(v)
                    if type(o) is syn.PdfStream:
                        xo[kind + k] = hash(data(o))
                    elif type(o) is syn.PdfDict:  # a font: its embedded program
                        desc = pdf.resolve(o.get("FontDescriptor"))
                        ff = [pdf.resolve(desc.get(n)) for n in ("FontFile", "FontFile2",
                                                                  "FontFile3")] \
                            if type(desc) is syn.PdfDict else []
                        ff = [f for f in ff if type(f) is syn.PdfStream]
                        xo[kind + k] = hash(data(ff[0])) if ff else o.name("BaseFont")
                    else:
                        xo[kind + k] = "-"
            annots = pdf.resolve(page.get("Annots"))
            ann = []
            if type(annots) is syn.PdfArray:
                for a in annots.items:
                    a = pdf.resolve(a)
                    if type(a) is syn.PdfDict:
                        act = pdf.resolve(a.get("A"))
                        ann.append("|".join([str(a.name("Subtype")), text(a.get("Contents")),
                                             text(a.get("T")),
                                             text(act.get("URI") if type(act) is syn.PdfDict else None),
                                             text(a.get("Rect"))]))
            out.append((text(page.get("MediaBox")), b"".join(data(s) for s in streams), xo, ann))
        info = pdf.resolve(pdf.trailer.get("Info"))
        info = "|".join(text(info.get(k)) for k in ("Title", "Author", "Subject", "Keywords")) \
            if type(info) is syn.PdfDict else ""
        return out, info, pdf

    def test_damaged_files(self):
        """
        Damaged files (damaged.tsv): "same" decrypts to the twin's content,
        "decrypted" decrypts (parts may be missing), "unsupported" fails
        cleanly, "any": no exception; and whatever decrypts makes a bold copy
        (or a clean error).
        """
        failures = []
        for f in self._rows("damaged.tsv"):
            name, twin, pw, expected = f[0], f[1], self._unescape(f[2]), f[3]
            plain = os.path.join(self.tmp, "plain.pdf")
            try:
                r = self.pdfsecurity.decrypt(os.path.join(PDF_CORPUS, name), pw, plain)
                if expected == "unsupported" and not isinstance(r, self.pdfsecurity.Unsupported):
                    failures.append("%s: %r" % (name, r))
                elif expected in ("decrypted", "same") and r is not self.pdfsecurity.DECRYPTED:
                    failures.append("%s: %r" % (name, r))
                elif expected == "same":
                    got, got_info, got_pdf = self._summary(plain)
                    want, want_info, _ = self._summary(os.path.join(PDF_CORPUS, twin))
                    self.assertIsNone(got_pdf.trailer.get("Encrypt"))
                    if got_pdf.repaired:
                        failures.append("%s: the copy's xref is broken" % name)
                    if got != want or got_info != want_info:
                        failures.append("%s: not the twin's content" % name)
                if r is self.pdfsecurity.DECRYPTED:
                    try:
                        self.pdfbold.make(plain, 0.035, os.path.join(self.tmp, "bold.pdf"))
                    except self.pdfbold.PdfError:
                        pass
            except Exception as e:  # noqa: BLE001
                failures.append("%s: %s: %s" % (name, type(e).__name__, e))
        self.assertFalse(failures, "\n".join(failures))

    def test_passwords(self):
        """User and owner passwords open every encrypted corpus file; a wrong one does not, nor an
        empty one unless the user password is empty."""
        failures = []
        out = os.path.join(self.tmp, "p.pdf")
        aes256 = 0
        for f in self._rows("cases.tsv"):
            if not self.pdfsecurity.use_cryptography and "AES-256" in f[4]:
                aes256 += 1  # (AES in plain Python is slow: a few of these will do)
                if aes256 > 3:
                    continue
            src = os.path.join(PDF_CORPUS, f[0])
            user, owner = self._unescape(f[2]), self._unescape(f[3])
            for pw, want in ((user, "DECRYPTED"), (owner or user, "DECRYPTED"),
                             ("x" + user, "WRONG_PASSWORD"),
                             ("", "DECRYPTED" if not user else "WRONG_PASSWORD")):
                r = self.pdfsecurity.decrypt(src, pw, out)
                if r is not getattr(self.pdfsecurity, want):
                    failures.append("%s %r: %r" % (f[0], pw, r))
            with open(src, "rb") as fh:
                if self.pdffile.PdfFile(fh.read()).repaired:
                    failures.append("%s was rebuilt" % f[0])
        self.assertFalse(failures, "\n".join(failures))

    def test_regressions(self):
        """The decryptor's regression files: the expected result, in reasonable time."""
        import gzip
        d = os.path.join(PDF_CORPUS, "regress")
        failures = []
        with open(os.path.join(d, "regressions.tsv"), encoding="utf-8") as fh:
            rows = [line.rstrip("\n").split("\t") for line in fh
                    if line.strip() and not line.startswith("#")]
        for f in rows:
            name, pw, expected = f[0], self._unescape(f[1]), f[2]
            marker = f[3] if len(f) > 3 else ""
            src = os.path.join(d, name)
            if name.endswith(".gz"):
                src = os.path.join(self.tmp, name[:-3])
                with gzip.open(os.path.join(d, name)) as g, open(src, "wb") as o:
                    o.write(g.read())
            out = os.path.join(self.tmp, "reg.pdf")
            t0 = time.monotonic()
            r = self.pdfsecurity.decrypt(src, pw, out)
            secs = time.monotonic() - t0
            ok = {"decrypted": r is self.pdfsecurity.DECRYPTED,
                  "wrong": r is self.pdfsecurity.WRONG_PASSWORD,
                  "unsupported": isinstance(r, self.pdfsecurity.Unsupported),
                  "unsupported-final": isinstance(r, self.pdfsecurity.Unsupported) and
                  r.no_password_helps,
                  }.get(expected, False)
            if not ok:
                failures.append("%s: expected %s, got %r" % (name, expected, r))
            elif secs > 20:
                failures.append("%s took %.1f s" % (name, secs))
            elif r is self.pdfsecurity.DECRYPTED:
                with open(out, "rb") as fh:
                    copy = fh.read()
                pdf = self.pdffile.PdfFile(copy)
                if pdf.repaired:
                    failures.append("%s: the copy's cross-reference table is broken" % name)
                elif marker:
                    m = marker.encode()
                    pdf.open(None)
                    if m not in copy and not any(
                            m in (pdf.decode(s) or s.data) for s in (pdf.load(n) for n in pdf.entries)
                            if type(s) is self.syn.PdfStream):
                        failures.append("%s: the copy lacks %r" % (name, marker))
        self.assertFalse(failures, "\n".join(failures))

    def test_damaged_copies_do_not_hang(self):
        """Damaged copies of corpus files give a result or a clean error, quickly."""
        import random
        rnd = random.Random(20261128)
        names = [f[1] for f in self._rows("cases.tsv")][:8] + ["twin_lo_pdf17.pdf"]
        out = os.path.join(self.tmp, "bad.pdf")
        slow = []
        for name in names:
            with open(os.path.join(PDF_CORPUS, name), "rb") as fh:
                good = fh.read()
            for _ in range(12):
                b = bytearray(good)
                kind = rnd.randrange(5)
                if kind == 0:
                    b = b[:rnd.randrange(len(b))]
                elif kind == 1:
                    for _ in range(1 + rnd.randrange(20)):
                        b[rnd.randrange(len(b))] = rnd.randrange(256)
                elif kind == 2:
                    at = rnd.randrange(len(b))
                    del b[at:at + rnd.randrange(min(4096, len(b) - at) + 1)]
                elif kind == 3:
                    for _ in range(1 + rnd.randrange(10)):
                        i = rnd.randrange(len(b))
                        if 0x30 <= b[i] <= 0x39:
                            b[i] = 0x30 + rnd.randrange(10)
                else:
                    at = rnd.randrange(len(b))
                    n = rnd.randrange(min(4096, len(b) - at) + 1)
                    b = b[:at + n] + b[at:]
                t0 = time.monotonic()
                try:
                    self.pdfbold.make_bytes(bytes(b), 0.035, out)
                except (self.pdfbold.PdfError, self.pdfbold.Encrypted):
                    pass
                if time.monotonic() - t0 > 5:
                    slow.append(name)
        self.assertFalse(slow)


class PdfBoldLimits(unittest.TestCase):
    """Small crafted PDFs that made the bold rewrite take minutes or
    gigabytes (fixed: each must now take a moment), and make_isolated(),
    which runs it in a child process with memory and time limits for the
    app (desktops have no heap limit: the OOM killer would end the app)."""

    pdfbold, pdffile, pdfsecurity, syn = _pdf_modules()
    FONT = b"<< /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >>"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pdfbold-limits-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ PDFs

    @staticmethod
    def build(objs, trailer=b""):
        """A PDF of {number: body} with a classic xref; the catalog is 1 0 R."""
        out = bytearray(b"%PDF-1.7\n")
        offs = {}
        for num in sorted(objs):
            offs[num] = len(out)
            out += b"%d 0 obj\n" % num + objs[num] + b"\nendobj\n"
        mx = max(objs)
        x = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (mx + 1)
        for n in range(1, mx + 1):
            out += (b"%010d 00000 n \n" % offs[n]) if n in offs else b"0000000000 00000 f \n"
        out += b"trailer\n<< /Size %d /Root 1 0 R %s>>\nstartxref\n%d\n%%%%EOF\n" % (
            mx + 1, trailer, x)
        return bytes(out)

    @staticmethod
    def stream(data, d=b"", flate=True):
        import zlib
        if flate:
            data = zlib.compress(data, 9)
            d += b" /Filter /FlateDecode"
        return b"<< /Length %d %s >>\nstream\n" % (len(data), d) + data + b"\nendstream"

    def page(self, content, res=None, contents=b"4 0 R", more=None):
        """One page; [content] is object 4."""
        objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
                2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources %s "
                   b"/Contents %s >>" % (res or self.FONT, contents),
                4: self.stream(content)}
        objs.update(more or {})
        return self.build(objs)

    def self_drawing_form(self, pad_mb=0.5):
        """A translucent group that draws itself (slow: tens of seconds)."""
        pad = b"q Q " * int(pad_mb * (1 << 20) // 4)
        return self.build({
            1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject "
               b"<< /Me 5 0 R >> /ExtGState << /GS0 6 0 R >> >> /Contents 4 0 R >>",
            4: self.stream(b"/Me Do", flate=False),
            5: self.stream(b"/GS0 gs /Me Do\n" + pad, b"/Type /XObject /Subtype /Form "
                           b"/BBox [0 0 1 1] /Group << /S /Transparency >>"),
            6: b"<< /Type /ExtGState /ca 0.5 >>"})

    def file(self, data, name="in.pdf"):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def content_of(self, out):
        """The first page's content in the copy at [out], white space collapsed."""
        with open(out, "rb") as f:
            pdf = self.pdffile.PdfFile(f.read())
        pdf.open(None)
        root = pdf.resolve(pdf.trailer.get("Root"))
        page = pdf.resolve(pdf.resolve(pdf.resolve(root.get("Pages")).get("Kids")).items[0])
        return PdfBold.ops(pdf.decode(pdf.resolve(page.get("Contents"))).decode("latin-1"))

    def bold(self, data, seconds):
        """make_bytes(): (stats, the copy's path), in under [seconds]."""
        out = os.path.join(self.tmp, "out.pdf")
        t = time.monotonic()
        stats = self.pdfbold.make_bytes(data, 0.035, out)
        self.assertLess(time.monotonic() - t, seconds)
        return stats, out

    # --------------------------------------------------- the findings

    def test_forms_left_as_they_are_are_queued_once(self):
        # an unreadable page drawing 4000 forms that share its resources: each form was queued
        # again by every one before it (9 s and 1.2 GB; 8000: 39 s and 4.7 GB)
        n = 4000
        objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
                2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject "
                   b"<< " + b" ".join(b"/X%d %d 0 R" % (i, 10 + i) for i in range(n)) +
                   b" >> >> /Contents 4 0 R >>",
                4: b"<< /Length 3 /Filter /Foo >>\nstream\nabc\nendstream"}
        for i in range(n):
            objs[10 + i] = self.stream(b"q", b"/Type /XObject /Subtype /Form /BBox [0 0 1 1]", False)
        stats, _ = self.bold(self.build(objs), 3)
        self.assertEqual((stats.pages, stats.shows, stats.unreadable), (1, 0, 1))

    def test_a_colour_too_long_to_repeat_is_not_made_bold(self):
        # a fill colour of 262 KB repeated as the stroke in 2000 text objects: 948 bytes made
        # 1.5 GB (and a copy no reader can open)
        stats, out = self.bold(self.page(b"0 " * 131072 + b"g\n" +
                                         b"BT /F1 12 Tf (a) Tj ET\n" * 2000), 3)
        self.assertEqual((stats.shows, stats.streams), (0, 0))
        self.assertLess(os.path.getsize(out), 4096)
        # up to 1024 bytes, operator and all, it is repeated (no real colour comes near)
        for length, shows in ((1024, 1), (1025, 0)):
            fill = b"0.5 " * ((length - 2) // 4) + b"0" * ((length - 2) % 4) + b" g"
            self.assertEqual(len(fill), length)
            stats, _ = self.bold(self.page(fill + b"\nBT /F1 12 Tf (a) Tj ET"), 3)
            self.assertEqual(stats.shows, shows, length)
        # a DeviceN colour of 32 components in a named colour space
        cs = b"[/DeviceN [" + b" ".join(b"/C%d" % i for i in range(32)) + b"] /DeviceGray 7 0 R]"
        fill = b"/CS0 cs " + b"0.123456789 " * 32 + b"scn"
        res = self.FONT[:-2] + b"/ColorSpace << /CS0 " + cs + b" >> >>"
        stats, out = self.bold(self.page(fill + b" BT /F1 12 Tf (a) Tj ET", res, more={
            7: b"<< /FunctionType 2 /Domain [0 1] /C0 [0] /C1 [1] /N 1 >>"}), 3)
        self.assertEqual(stats.shows, 1)
        self.assertIn("/CS0 CS " + "0.123456789 " * 32 + "SCN", self.content_of(out))

    def test_pages_do_not_keep_their_copies_of_shared_resources(self):
        # 40 pages sharing resources with a form in them: each page's copy was kept to the end
        # (17 MB a page with a large array in them)
        k = 40
        objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
                2: b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % (100 + i) for i in range(k)) +
                   b"] /Count %d >>" % k,
                4: self.stream(b"/X0 Do", flate=False),
                5: self.stream(b"BT /F1 12 Tf (a) Tj ET", b"/Type /XObject /Subtype /Form "
                               b"/BBox [0 0 1 1]", False),
                6: b"<< /XObject << /X0 5 0 R >> /Font << /F1 7 0 R >> /Foo [" + b"0 " * 1000 + b"] >>",
                7: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
        for i in range(k):
            objs[100 + i] = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] " \
                            b"/Resources 6 0 R /Contents 4 0 R >>"
        pdf = self.pdffile.PdfFile(self.build(objs))
        pdf.open(None)
        job = self.pdfbold._Job(pdf, 0.035)
        job.run()
        import gc
        gc.collect()
        self.assertEqual((job.stats.pages, job.stats.shows), (k, 1))
        self.assertLessEqual(len(job.res_ids), 2)  # (the form's call keeps the first page's)

    def test_a_page_listing_a_large_stream_many_times_is_left_as_it_is(self):
        # 80 times a stream of 16 MB (17 KB of file): 3.9 GB; now at most 64 MB in all
        big = b"%" + b" " * ((1 << 20) - 2) + b"\nBT /F1 12 Tf (a) Tj ET "
        stats, _ = self.bold(self.page(big, contents=b"[" + b"4 0 R " * 80 + b"]"), 5)
        self.assertEqual((stats.shows, stats.unreadable), (0, 1))
        stats, _ = self.bold(self.page(big, contents=b"[" + b"4 0 R " * 8 + b"]"), 5)
        self.assertEqual((stats.shows, stats.unreadable), (8, 0))

    def test_many_inline_images_are_skipped_in_linear_time(self):
        # 32000 inline images in 4.6 KB of file: each one's data was searched to the end of the
        # stream (RunLength, ASCII85: 15-18 s; Flate copied the rest of the stream: 3 s)
        import zlib
        for f, data in ((b"RL", b"zz"), (b"A85", b"zz"), (b"AHx", b"00"), (b"Fl", b"xx")):
            img = b"BI /W 1 /H 1 /CS /G /BPC 8 /F /" + f + b" ID " + data + b" EI\n"
            stats, _ = self.bold(self.page(img * 32000 + b"BT /F1 12 Tf (x) Tj ET"), 2.5)
            self.assertEqual(stats.shows, 1, f)
        # inline Flate data that ends where the stream does, or with data after it
        for after in (b"", b"\nEI BT /F1 12 Tf (x) Tj ET"):
            z = zlib.compress(b"\xff" * 300)
            content = b"BI /W 10 /H 30 /CS /G /BPC 8 /F /Fl ID " + z + after
            stats, _ = self.bold(self.page(content), 2)
            self.assertEqual(stats.shows, 1 if after else 0)

    def test_objects_missing_from_a_long_object_stream_are_looked_up_once(self):
        # an object stream of 200000 pairs, all of object 9, and 4000 objects said to be in it:
        # each lookup went through all the pairs (20 s from 1.4 KB)
        import zlib
        out = bytearray(b"%PDF-1.7\n")
        offs = {}

        def add(num, body):
            offs[num] = len(out)
            out.extend(b"%d 0 obj\n" % num + body + b"\nendobj\n")
        add(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        add(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        add(3, b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources " + self.FONT +
            b" /Contents 4 0 R >>")
        add(4, self.stream(b"BT /F1 12 Tf (x) Tj ET", flate=False))
        hdr = b"9 0 " * 200000
        z = zlib.compress(hdr + b"null", 9)
        add(5, b"<< /Type /ObjStm /N 200000 /First %d /Length %d /Filter /FlateDecode >>\n"
               b"stream\n" % (len(hdr), len(z)) + z + b"\nendstream")
        size = 10 + 4000
        rows = bytearray()
        for n in range(size + 1):
            if n == 0:
                rows += struct.pack(">BIH", 0, 0, 65535)
            elif n in offs:
                rows += struct.pack(">BIH", 1, offs[n], 0)
            elif 10 <= n < size:
                rows += struct.pack(">BIH", 2, 5, 0)
            elif n == size:
                rows += struct.pack(">BIH", 1, len(out), 0)
            else:
                rows += struct.pack(">BIH", 0, 0, 0)
        z = zlib.compress(bytes(rows), 9)
        xref = len(out)
        out += b"%d 0 obj\n<< /Type /XRef /Size %d /W [1 4 2] /Root 1 0 R /Length %d /Filter " \
               b"/FlateDecode >>\nstream\n" % (size, size + 1, len(z)) + z + \
               b"\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n" % xref
        stats, _ = self.bold(bytes(out), 4)
        self.assertEqual(stats.shows, 1)

    def test_inflating_does_not_copy_the_input_left_at_each_step(self):
        # 60 MB stored (not compressed): the input left was copied every 64 KB (2.8 s)
        import zlib
        raw = os.urandom(1 << 20) * 60
        z = zlib.compress(raw, 0)
        t = time.monotonic()
        self.assertEqual(self.pdffile._inflate(z), raw)
        self.assertLess(time.monotonic() - t, 1.0)

    def test_inflating_keeps_what_whole_64_kb_steps_gave_before_an_error(self):
        # as java.util.zip with a 64 KB buffer (and the Kotlin): the step that fails is lost
        def stored(data, final=False):
            n = len(data)
            return bytes([final]) + struct.pack("<HH", n, n ^ 0xFFFF) + data
        bad = bytes([0b111])  # a last block of the type that does not exist
        for before, kept in ((65536, 0), (65537, 65536), (65535, 0), (131072, 65536)):
            body = b"".join(stored(b"a" * min(65535, before - i)) for i in range(0, before, 65535))
            self.assertEqual(len(self.pdffile._inflate(b"\x78\x01" + body + bad)), kept, before)
            # the same, read in slices of a few bytes (where one call needs more input)
            with mock.patch.object(self.pdffile, "_IN_SLICE", 7):
                self.assertEqual(len(self.pdffile._inflate(b"\x78\x01" + body + bad)), kept)

    def test_decrypt_reports_an_encryption_dictionary_it_cannot_read(self):
        # /Encrypt in an object stream too large to inflate: decrypt() raised PdfError
        import zlib
        out = bytearray(b"%PDF-1.7\n")
        offs = {}

        def add(num, body):
            offs[num] = len(out)
            out.extend(b"%d 0 obj\n" % num + body + b"\nendobj\n")
        add(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        add(2, b"<< /Type /Pages /Kids [] /Count 0 >>")
        z = zlib.compress(b"9 0 << /Filter /Standard /V 2 /R 3 >>" + b" " * (65 << 20), 9)
        add(8, b"<< /Type /ObjStm /N 1 /First 4 /Length %d /Filter /FlateDecode >>\nstream\n"
            % len(z) + z + b"\nendstream")
        rows = b"".join(struct.pack(">BIH", *(
            (0, 0, 65535) if n == 0 else (1, offs[n], 0) if n in offs else (2, 8, 0) if n == 9
            else (1, len(out), 0) if n == 10 else (0, 0, 0))) for n in range(11))
        z = zlib.compress(rows)
        xref = len(out)
        out += b"10 0 obj\n<< /Type /XRef /Size 11 /W [1 4 2] /Root 1 0 R /Encrypt 9 0 R " \
               b"/ID [<00><00>] /Length %d /Filter /FlateDecode >>\nstream\n" % len(z) + z + \
               b"\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n" % xref
        r = self.pdfsecurity.decrypt(self.file(bytes(out)), "x", os.path.join(self.tmp, "o.pdf"))
        self.assertIsInstance(r, self.pdfsecurity.Unsupported)
        self.assertTrue(r.encrypted)
        self.assertFalse(r.no_password_helps)
        self.assertIn("damaged", r.reason)

    def test_the_colours_of_a_document_are_not_kept_after_it(self):
        # the stroke colours were kept in a module-wide cache (105 MB after a 125 KB file)
        content = b"".join(b"0.%06d g BT /F1 12 Tf (a) Tj ET\n" % i for i in range(300))
        stats, _ = self.bold(self.page(content), 5)
        self.assertEqual(stats.shows, 300)

        def strings(o):
            if isinstance(o, str):
                yield o
            elif isinstance(o, (tuple, list, set, frozenset)):
                for x in o:
                    yield from strings(x)
            elif isinstance(o, dict):
                for k, v in o.items():
                    yield from strings(k)
                    yield from strings(v)
        kept = [s for v in vars(self.pdfbold).values() if isinstance(v, (dict, list, set))
                for s in strings(v) if "0.000123" in s]
        self.assertEqual(kept, [])

    # ---------------------------------------------------- make_isolated

    def test_make_isolated_gives_what_make_gives(self):
        data = PdfBold.pdf(["BT /F1 12 Tf 0 0 1 rg 10 10 Td (Hello) Tj ET"])
        src = self.file(data)
        a, b = (os.path.join(self.tmp, n) for n in ("a.pdf", "b.pdf"))
        s1 = self.pdfbold.make(src, 0.035, a)
        s2 = self.pdfbold.make_isolated(src, 0.035, b)
        self.assertEqual(repr(s1), repr(s2))
        with open(a, "rb") as f1, open(b, "rb") as f2:
            self.assertEqual(f1.read(), f2.read())
        # and its errors
        with open(os.path.join(PDF_CORPUS, "cases.tsv"), encoding="utf-8") as f:
            enc = [r for r in (line.rstrip("\n").split("\t") for line in f)
                   if len(r) > 2 and r[0][:1] not in ("", "#") and r[2] not in ("", "-")][0]
        enc_path = os.path.join(PDF_CORPUS, enc[0])
        garbage = self.file(b"%PDF-1.7\nnothing here\n", "garbage.pdf")
        for args, kind in (((enc_path, None), self.pdfbold.Encrypted),
                           ((enc_path, "not " + enc[2]), self.pdfbold.DecryptFailed),
                           ((garbage, None), self.pdfbold.PdfError),
                           ((os.path.join(self.tmp, "missing.pdf"), None), FileNotFoundError)):
            errors = []
            for fn in (self.pdfbold.make, self.pdfbold.make_isolated):
                with self.assertRaises(kind) as cm:
                    fn(args[0], 0.035, os.path.join(self.tmp, "x.pdf"), password=args[1])
                errors.append((type(cm.exception), str(cm.exception)))
            self.assertEqual(errors[0], errors[1])
            self.assertNotIsInstance(cm.exception, self.pdfbold.Limit)
        with self.assertRaises(self.pdfbold.DecryptFailed) as cm:
            self.pdfbold.make_isolated(enc_path, 0.035, os.path.join(self.tmp, "x.pdf"), "wrong")
        self.assertIs(cm.exception.result, self.pdfbold.WRONG_PASSWORD)
        # the right password: decrypted and made bold, as make() does
        s1 = self.pdfbold.make(enc_path, 0.035, a, password=enc[2])
        s2 = self.pdfbold.make_isolated(enc_path, 0.035, b, password=enc[2])
        self.assertEqual(repr(s1), repr(s2))

    def test_make_isolated_time_limit(self):
        src = self.file(self.self_drawing_form())
        out = os.path.join(self.tmp, "out.pdf")
        t = time.monotonic()
        with self.assertRaises(self.pdfbold.Limit) as cm:
            self.pdfbold.make_isolated(src, 0.035, out, timeout=0.5)
        self.assertLess(time.monotonic() - t, 3)
        self.assertIsInstance(cm.exception, self.pdfbold.PdfError)
        self.assertEqual(str(cm.exception), "the PDF takes too long to process")
        self.assertEqual(os.listdir(self.tmp), ["in.pdf"])

    def test_make_isolated_memory_limit(self):
        # each tiny text object gets the 1 KB colour as its stroke: gigabytes, unlimited
        content = b"0.5 " * 250 + b"g BT /F1 12 Tf ET\n" + b"BT (a) Tj ET\n" * 2000000
        src = self.file(self.page(content))
        out = os.path.join(self.tmp, "out.pdf")
        t = time.monotonic()
        with self.assertRaises(self.pdfbold.Limit) as cm:
            self.pdfbold.make_isolated(src, 0.035, out, mem_limit=512 << 20)
        self.assertLess(time.monotonic() - t, 30)
        self.assertEqual(str(cm.exception), "the PDF needs too much memory")
        self.assertFalse(os.path.exists(out))

    def test_make_isolated_cancel(self):
        src = self.file(self.self_drawing_form())
        out = os.path.join(self.tmp, "out.pdf")
        t = time.monotonic()
        with self.assertRaises(self.pdfbold.Cancelled):
            self.pdfbold.make_isolated(src, 0.035, out, stop=lambda: time.monotonic() - t > 0.3)
        self.assertLess(time.monotonic() - t, 2)
        self.assertEqual(os.listdir(self.tmp), ["in.pdf"])

    def test_a_bold_copy_being_made_blocks_nothing_and_stops_on_close(self):
        _, _, printdoc, _ = _print_modules()
        bold = printdoc.Styles(pdf_bold=2)
        for end in ("close", "cancel"):
            doc = printdoc.PdfDocument("slow", self.file(self.self_drawing_form(1.0)), "", 1)
            result = []
            worker = threading.Thread(target=lambda: result.append(doc._bold(2)))
            worker.start()
            try:
                time.sleep(0.5)
                self.assertTrue(worker.is_alive())
                t = time.monotonic()
                self.assertEqual((doc.remarks(None, bold), doc.no_text_to_bold(bold)), ("", False))
                self.assertLess(time.monotonic() - t, 0.2)  # not waiting for the copy
                work = doc.work_dir()
                getattr(doc, end)()
                worker.join(3)
                self.assertFalse(worker.is_alive())
                self.assertEqual(result, [None])  # the original prints
                self.assertLess(time.monotonic() - t, 3)
                self.assertEqual(doc.remarks(None, bold), "")  # stopped, not failed
                self.assertEqual(os.path.exists(work), end == "cancel")
                self.assertIsNone(doc._bold(2))  # none made any more
            finally:
                doc.close()
                worker.join(10)


def _gui_app():
    sys.path.insert(0, os.path.join(ROOT, "gui"))
    try:
        from ricoh_monitor import app
        return app
    except ImportError:
        return None
    finally:
        sys.path.pop(0)


def _scanner_module():
    sys.path.insert(0, os.path.join(ROOT, "gui"))
    try:
        from ricoh_monitor import scanner  # no Qt needed
        return scanner
    finally:
        sys.path.pop(0)


RICOH2_A = """
All options specific to device `ricoh2:libusb:001:007':
    --mode Color|Gray [Color]
        Selects the scan mode (e.g., lineart, monochrome, or color).
    --resolution 300|600dpi [300]
        Sets the resolution of the scanned image.
"""


class ScanHelpers(unittest.TestCase):
    """scanimage output parsing and file naming (gui/ricoh_monitor/scanner.py)."""

    sc = _scanner_module()

    def test_options(self):
        self.assertEqual(self.sc.parse_options(RICOH2_A),
                         {"mode": (["Color", "Gray"], "Color"),
                          "resolution": (["300", "600"], "300")})
        other = self.sc.parse_options(
            "    --resolution 50..1200dpi (in steps of 1) [250]\n"
            "    --source Flatbed|ADF [Flatbed]\n"
            "    -l 0..215.9mm [0]\n    --preview[=(yes|no)] [no]\n")
        self.assertEqual(other["resolution"],
                         (["75", "100", "150", "200", "250", "300", "400",
                           "600", "1200"], "250"))
        self.assertEqual(other["source"], (["Flatbed", "ADF"], "Flatbed"))
        self.assertEqual(set(other), {"resolution", "source"})
        # Other backends: brackets/parentheses in values, trailing tags,
        # "auto" entries; unsettable options are left out.
        parse = self.sc.parse_options
        self.assertEqual(parse(
            "    --mode Black & White|Gray[Error Diffusion]|True Gray|"
            "24bit Color[Fast] [24bit Color[Fast]]")["mode"],
            (["Black & White", "Gray[Error Diffusion]", "True Gray",
              "24bit Color[Fast]"], "24bit Color[Fast]"))
        self.assertEqual(parse(
            "    --source FlatBed|Automatic Document Feeder(left aligned)"
            " [FlatBed]")["source"][0][1],
            "Automatic Document Feeder(left aligned)")
        self.assertEqual(parse("    --mode Lineart|Gray|Color [Color] "
                               "[advanced]")["mode"],
                         (["Lineart", "Gray", "Color"], "Color"))
        for tagged in ("    --source Flatbed|ADF [inactive]",
                       "    --mode Gray|Color [Color] [hardware]",
                       "    --source Flatbed|ADF [Flatbed] [advanced] "
                       "[read-only]"):
            self.assertEqual(parse(tagged), {}, tagged)
        self.assertEqual(parse("    --resolution auto||75|150|300dpi [75]"),
                         {"resolution": (["75", "150", "300"], "75")})
        self.assertEqual(parse("    --resolution auto|75..300dpi [150]"),
                         {"resolution": (["75", "100", "150", "200", "300"],
                                         "150")})

    def test_devices(self):
        found = self.sc.parse_device_list(
            "ricoh2:libusb:001:007\tRicoh\tAficio SP-111SU/SP-112SU\t"
            "flatbed scanner\nescl:http://x\tHP\tLaserJet\tflatbed\n")
        self.assertEqual((found[0]["bus"], found[0]["address"]), (1, 7))
        self.assertIsNone(found[1]["bus"])
        printer = {"bus": 1, "address": 7}
        self.assertEqual(self.sc.match_printer(found, printer), 0)
        self.assertIsNone(self.sc.match_printer(found, {"bus": 1, "address": 9}))
        self.assertEqual(self.sc.preferred_index(found[::-1], None), 1)
        # Through saned the libusb name is the server's: never this printer.
        found = self.sc.parse_device_list(
            "net:192.168.88.7:ricoh2:libusb:001:007\tRicoh\tAficio SP-111SU/"
            "SP-112SU\tflatbed scanner\n"
            "net:[fd00::1]:ricoh2:libusb:002:003\tRicoh\tx\ty\n")
        self.assertEqual([(s["host"], s["bus"], s["address"]) for s in found],
                         [("192.168.88.7", None, None), ("[fd00::1]", None, None)])
        self.assertIsNone(self.sc.match_printer(found, printer))
        self.assertEqual(self.sc.label(found[0]),
                         "Ricoh Aficio SP-111SU/SP-112SU on 192.168.88.7")
        self.assertEqual(self.sc.preferred_index(found, printer), 0)
        # A Ricoh scanner on this machine comes before one through saned.
        both = found + self.sc.parse_device_list(
            "ricoh2:libusb:003:004\tRicoh\tAficio\tflatbed scanner\n")
        self.assertEqual(self.sc.preferred_index(both, None), 2)
        self.assertEqual(self.sc.split_net("ricoh2:libusb:1:2"),
                         (None, "ricoh2:libusb:1:2"))

    def test_print_servers(self):
        sc = self.sc
        # SANE_NET_HOSTS: colon-separated, IPv6 addresses in brackets.
        env = sc.sane_env(["192.168.88.7", "FD00::1", "[fd00::2]", "Scan.lan"],
                          {"SANE_NET_HOSTS": "scan.lan:[fd00::1]", "X": "1"})
        self.assertEqual(env, {"X": "1", "SANE_NET_HOSTS":
                               "scan.lan:[fd00::1]:192.168.88.7:[fd00::2]"})
        self.assertEqual(sc.sane_env(["h"], {}), {"SANE_NET_HOSTS": "h"})
        self.assertIsNone(sc.sane_env([], {}))
        self.assertIsNone(sc.sane_env(["[FD00::1]"],
                                      {"SANE_NET_HOSTS": "[fd00::1]"}))
        # A print server's printer: the (Ricoh) scanner through its saned.
        found = sc.parse_device_list(
            "ricoh2:libusb:001:005\tRicoh\tAficio\tflatbed scanner\n"
            "net:pine:escl:x\tHP\tx\tflatbed\n"
            "net:[fd00::1]:ricoh2:libusb:001:005\tRicoh\tAficio\tscanner\n"
            "net:pine:ricoh2:libusb:002:003\tRicoh\tAficio\tscanner\n")

        def server(host):
            return {"remote": {"host": host, "port": 631, "queue": "Q"},
                    "connected": True}
        self.assertEqual(sc.match_printer(found, server("Pine")), 3)
        self.assertEqual(sc.match_printer(found, server("fd00::1")), 2)
        self.assertIsNone(sc.match_printer(found, server("other")))
        self.assertEqual(sc.preferred_index(found, server("pine")), 3)

    def test_short_pnm(self):
        # ricoh2 announces more lines than it sends: keep the complete rows.
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, "s.pnm")
            with open(p, "wb") as f:
                f.write(b"P5\n# SANE data follows\n4 10\n255\n" +
                        bytes(range(4 * 7)) + b"\x01\x02")
            magic, w, rows, bpl, data = self.sc.read_pnm(p)
            self.assertEqual((magic, w, rows, bpl), ("P5", 4, 7, 4))
            self.assertEqual(bytes(data), bytes(range(28)))
            with open(p, "wb") as f:
                f.write(b"P5\n4 10\n255\n")
            with self.assertRaises(self.sc.ScanError):
                self.sc.read_pnm(p)

    def test_ricoh2_names(self):
        for name, want in (("ricoh2:libusb:001:007", True),
                           ("net:192.168.88.7:ricoh2:libusb:004:005", True),
                           ("net:[fd00::1]:ricoh2:libusb:004:005", True),
                           ("net:pine.local:ricoh2:x", True),
                           ("ricoh:libusb:001:007", False),
                           ("net:ricoh2:pixma:04A9", False),  # host "ricoh2"
                           ("escl:http://x", False), ("", False), (None, False)):
            self.assertEqual(self.sc.is_ricoh2(name), want, name)
        self.assertEqual(self.sc.fallback_options("net:h:ricoh2:libusb:1:2"),
                         self.sc.RICOH2_OPTIONS)

    def test_ricoh2_black_band(self):
        # ricoh2 sends its unfilled first read buffer (61200 bytes, zero but
        # for a few stray bytes) before the image; the image's end is lost.
        def write(path, magic, width, height, rows):
            with open(path, "wb") as f:
                f.write(b"%s\n# SANE data follows\n%d %d\n255\n"
                        % (magic, width, height) + b"".join(rows))
        dev = "ricoh2:libusb:001:005"
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, "s.pnm")
            w = 2550  # grey 300 dpi: a 24-row band, 3504 of 3508 rows sent
            band = [bytearray(w) for _ in range(24)]
            band[0][536:539] = b"\x21\xfa\x01"
            image = [bytes([1 + y % 250]) * w for y in range(3480)]
            write(p, b"P5", w, 3508, band + image)
            magic, width, rows, bpl, data = self.sc.read_pnm(p, dev)
            self.assertEqual((magic, width, rows, bpl, len(data)),
                             ("P5", w, 3508, w, 3508 * w))
            self.assertEqual(bytes(data[:w]), image[0])
            self.assertEqual(bytes(data[3479 * w:3480 * w]), image[3479])
            self.assertEqual(data[3480 * w:], b"\xff" * (28 * w))  # filled
            # without the device (another backend): the rows as they came
            _, _, rows, _, data = self.sc.read_pnm(p)
            self.assertEqual((rows, bytes(data[:w])), (3504, bytes(band[0])))
            _, _, rows, _, _ = self.sc.read_pnm(p, "escl:http://x")
            self.assertEqual(rows, 3504)
            # a ricoh2 that sends image data first (fixed): nothing dropped
            write(p, b"P5", w, 3508, [bytes([250]) * w] * 3504)
            _, _, rows, _, data = self.sc.read_pnm(p, dev)
            self.assertEqual((rows, data.count(250)), (3504, 3504 * w))
            # colour 300 dpi: an 8-row band (3 bytes a pixel), also through saned
            band = [bytes(3 * w)] * 8
            image = [bytes([7]) * (3 * w)] * 28
            write(p, b"P6", w, 40, band + image)
            magic, _, rows, bpl, data = self.sc.read_pnm(
                p, "net:192.168.88.7:" + dev)
            self.assertEqual((magic, rows, bpl), ("P6", 40, 3 * w))
            self.assertEqual(data[:28 * bpl], bytes([7]) * (28 * bpl))
            self.assertEqual(data[28 * bpl:], b"\xff" * (12 * bpl))

    def test_next_filename(self):
        with tempfile.TemporaryDirectory() as t:
            for n in ("scan-001.png", "scan-007.pdf", "other-020.png"):
                open(os.path.join(t, n), "w").close()
            self.assertEqual(self.sc.next_filename(t, "scan", "png"),
                             os.path.join(t, "scan-008.png"))
            self.assertEqual(self.sc.next_filename(t, " a/b ", "jpg"),
                             os.path.join(t, "a_b-001.jpg"))
            self.assertEqual(self.sc.next_filename(os.path.join(t, "new"),
                                                   "", "tif"),
                             os.path.join(t, "new", "scan-001.tif"))

    def test_scan_error_is_a_device_error(self):
        # The app's worker shows DeviceError messages without a type prefix.
        self.assertTrue(issubclass(self.sc.ScanError,
                                   sys.modules[self.sc.__name__.rsplit(
                                       ".", 1)[0] + ".device"].DeviceError))

    def test_error_messages(self):
        msg = self.sc.error_message(
            "Progress: 0.0%\rscanimage: open of device ricoh2:libusb:001:007 "
            "failed: Device busy\n", 1)
        self.assertIn("busy", msg)
        self.assertEqual(self.sc.error_message("", 7),
                         "scanimage stopped with status 7.")


class Widgets(unittest.TestCase):
    """Small GUI widgets (offscreen Qt)."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = _gui_app()
        if cls.app is None:
            raise unittest.SkipTest("PySide6 not available")
        from PySide6.QtWidgets import QApplication
        cls.qapp = QApplication.instance() or QApplication([])

    def test_elided_label(self):
        text = "Ricoh SP 112SU DDST, ricoh-sp1xx 1.0.0"
        label = self.app.ElidedLabel(text)
        label.show()  # hidden widgets get their resize events only on show
        label.resize(label.sizeHint().width() + 10, 30)
        self.assertEqual(label.text(), text)   # fits: shown in full
        self.assertEqual(label.toolTip(), "")
        label.resize(80, 30)                    # narrow: one shortened line
        self.assertTrue(label.text().endswith("…"), label.text())
        self.assertNotIn("\n", label.text())
        self.assertEqual(label.toolTip(), text)
        self.assertLess(label.minimumSizeHint().width(), 80)
        label.setText("Old driver: x", "full advice")
        self.assertEqual(label.toolTip(), "full advice")
        label.close()


class ScanTab(unittest.TestCase):
    """The Scan tab against tests/fake_scanimage.py (offscreen Qt)."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        if _gui_app() is None:
            raise unittest.SkipTest("PySide6 not available")
        from PySide6.QtWidgets import QApplication
        from ricoh_monitor import scanpanel
        cls.scanpanel = scanpanel
        cls.qapp = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        wrapper = os.path.join(t, "scanimage")
        with open(wrapper, "w") as f:
            f.write('#!/bin/sh\nexec "%s" -I "%s" "$@"\n' % (
                sys.executable, os.path.join(ROOT, "tests",
                                             "fake_scanimage.py")))
        os.chmod(wrapper, 0o755)
        self.out = os.path.join(t, "scans")
        self.env = {"RICOH_SCANIMAGE": wrapper,
                    "FAKESCAN_LOG": os.path.join(t, "log"),
                    "RICOH_MONITOR_CONFIG": os.path.join(t, "conf.ini")}
        os.environ.update(self.env)
        self.net_hosts = os.environ.pop("SANE_NET_HOSTS", None)
        self.panel = self.scanpanel.ScanPanel()
        self.panel.folder_edit.setText(self.out)
        self.panel.set_printer({"connected": True, "bus": 1, "address": 5})
        self.panel.activate()
        self.wait(lambda: self.panel.dev_ready)

    def tearDown(self):
        self.panel.shutdown()
        self.panel.deleteLater()
        self.qapp.processEvents()
        for k in list(self.env) + ["FAKESCAN_DELAY", "FAKESCAN_ERROR",
                                   "FAKESCAN_DEVICES", "FAKESCAN_F_DELAY",
                                   "FAKESCAN_A_DELAY", "FAKESCAN_RICOH2",
                                   "SANE_NET_HOSTS"]:
            os.environ.pop(k, None)
        if self.net_hosts is not None:
            os.environ["SANE_NET_HOSTS"] = self.net_hosts
        tempfile.tempdir = None
        self.tmp.cleanup()

    def wait(self, cond, timeout=20):
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                self.fail("timed out; panel says: " + self.panel.message.text())
            self.qapp.processEvents()
            time.sleep(0.005)

    def idle(self):
        return self.panel.idle() and self.panel.pnm is None

    def scan(self, mode, dpi, ext):
        p = self.panel
        p.mode_box.setCurrentIndex(p.mode_box.findData(mode))
        p.res_box.setCurrentIndex(p.res_box.findData(dpi))
        p.format_box.setCurrentIndex(p.format_box.findData(ext))
        p.start()
        self.wait(lambda: not p.checking)  # a print server asked first
        self.assertTrue(p.scanning())
        self.wait(self.idle)

    def test_scan_to_png(self):
        from PySide6.QtGui import QImage
        p = self.panel
        self.assertEqual(p.device_box.currentData(), "ricoh2:libusb:001:005")
        self.scan("Gray", "600", "png")
        path = os.path.join(self.out, "scan-001.png")
        self.assertIn(path, p.message.text())
        img = QImage(path)
        self.assertEqual((img.width(), img.height()), (85, 117))
        self.assertEqual(img.format(), QImage.Format_Grayscale8)
        self.assertEqual(img.pixelColor(10, 3).red(), 33)
        self.assertAlmostEqual(img.dotsPerMeterX() * 0.0254, 600, delta=1)
        with open(self.env["FAKESCAN_LOG"]) as f:
            scan_line = f.read().splitlines()[-1]
        self.assertIn("--format=pnm --progress --mode Gray --resolution 600",
                      scan_line)
        self.assertEqual(os.listdir(self.out), ["scan-001.png"])  # no .part
        self.assertEqual(p.next_label.text(), "scan-002.png")
        self.assertEqual(p.next_label.toolTip(),
                         os.path.join(self.out, "scan-002.png"))
        self.assertIn("selected printer's scanner", p.device_note.text())

    def test_ricoh2_black_band(self):
        # ricoh2's first read is not image data: the saved scan starts with
        # the image and has the announced size, the lost lines white.
        from PySide6.QtGui import QImage
        os.environ["FAKESCAN_RICOH2"] = "1"
        self.scan("Gray", "300", "png")
        img = QImage(os.path.join(self.out, "scan-001.png"))
        self.assertEqual((img.width(), img.height()), (2550, 3508))
        self.assertEqual(img.pixelColor(10, 0).red(), 30)  # image row 0
        self.assertEqual(img.pixelColor(10, 3).red(), 33)
        self.assertEqual(img.pixelColor(10, 3479).red(), (30 + 3479) % 256)
        self.assertEqual(img.pixelColor(10, 3480).red(), 255)  # filled
        self.assertEqual(img.pixelColor(2549, 3507).red(), 255)
        self.assertIn("2550 × 3508", self.panel.message.text())

    def test_scanner_through_saned_is_not_the_printers(self):
        # Only a scanner on another machine, whose libusb name happens to
        # have the selected printer's bus and address (001:005).
        p = self.panel
        os.environ["FAKESCAN_DEVICES"] = "net"
        p.find_scanners()
        self.wait(lambda: p.dev_ready and not p.searching)
        self.assertEqual(p.device_box.currentData(),
                         "net:192.168.88.7:ricoh2:libusb:001:005")
        self.assertTrue(p.device_box.currentText().endswith("on 192.168.88.7"))
        self.assertIn("on 192.168.88.7, through its saned", p.device_note.text())
        self.assertNotIn("selected printer's scanner", p.device_note.text())
        self.assertIsNone(self.scanpanel.scanner.match_printer(p.scanners,
                                                               p.printer))

    def test_print_servers_scanner(self):
        # Their hosts in SANE_NET_HOSTS (added to the user's), for every
        # scanimage run; a print server's printer prefers its scanner.
        p = self.panel
        os.environ["SANE_NET_HOSTS"] = "scan.lan"
        p.set_net_hosts(["192.168.88.7", "fd00::1"])
        p.set_printer({"remote": {"host": "fd00::1", "port": 631,
                                  "queue": "Q"}, "connected": True})
        p.activate()  # the tab is shown: looked for again
        self.wait(lambda: p.dev_ready and not p.searching)
        self.assertEqual([p.device_box.itemData(i)
                          for i in range(p.device_box.count())],
                         ["ricoh2:libusb:001:005",
                          "net:scan.lan:ricoh2:libusb:001:005",
                          "net:192.168.88.7:ricoh2:libusb:001:005",
                          "net:[fd00::1]:ricoh2:libusb:001:005"])
        self.assertEqual(p.device_box.currentData(),
                         "net:[fd00::1]:ricoh2:libusb:001:005")
        self.assertIn("(the selected printer's scanner on [fd00::1], "
                      "through its saned)", p.device_note.text())
        self.scan("Gray", "300", "png")
        with open(self.env["FAKESCAN_LOG"]) as f:
            runs = f.read().splitlines()[-3:]
        self.assertEqual([r.split()[0] for r in runs], ["-f", "-d", "-d"])
        self.assertIn("--format=pnm", runs[2])
        for r in runs:
            self.assertTrue(r.endswith(
                "  SANE_NET_HOSTS=scan.lan:192.168.88.7:[fd00::1]"), r)

    def test_scan_refused_while_the_print_server_prints(self):
        # SANE's ricoh2 resets the printer when a scan starts: the print
        # server is asked just before a scan there, on a worker.
        p = self.panel
        p.set_net_hosts(["192.168.88.7"])
        p.find_scanners()
        self.wait(lambda: p.dev_ready and not p.searching)
        p.device_box.setCurrentIndex(p.device_box.findData(
            "net:192.168.88.7:ricoh2:libusb:001:005"))
        self.wait(lambda: p.dev_ready)
        busy, asked = {"192.168.88.7": "printing"}, []

        def ask(host):
            asked.append((host, threading.current_thread() is
                          threading.main_thread()))
            return busy.get(host)
        p.server_busy = ask
        p.start()
        self.assertFalse(p.scan_btn.isEnabled())  # while it asks
        self.wait(lambda: not p.checking)
        self.assertFalse(p.scanning())
        self.assertEqual(asked, [("192.168.88.7", False)])
        self.assertIn("The print server at 192.168.88.7 is printing",
                      p.message.text())
        self.assertTrue(p.scan_btn.isEnabled())
        with open(self.env["FAKESCAN_LOG"]) as f:
            self.assertNotIn("--format=pnm", f.read())
        busy.clear()  # the job has ended
        self.scan("Gray", "300", "png")
        self.assertIn("Saved", p.message.text())
        self.assertEqual(len(asked), 2)
        # Its own scanner on USB: no print server to ask.
        p.device_box.setCurrentIndex(0)
        self.wait(lambda: p.dev_ready)
        self.scan("Gray", "300", "png")
        self.assertEqual(len(asked), 2)

    def test_print_server_added_during_a_search(self):
        # The search running then asked SANE without it: looked again.
        p = self.panel
        p.show()
        os.environ["FAKESCAN_F_DELAY"] = "0.5"
        p.find_scanners()                   # Find pressed...
        p.set_net_hosts(["192.168.88.7"])   # ...then the server added
        p.set_printer({"remote": {"host": "192.168.88.7", "port": 631,
                                  "queue": "Q"}, "connected": True})
        self.wait(lambda: p.dev_ready and not p.searching)
        self.assertFalse(p.stale)
        self.assertEqual(p.device_box.currentData(),
                         "net:192.168.88.7:ricoh2:libusb:001:005")
        p.hide()

    def test_color_pdf_then_numbering(self):
        self.scan("Gray", "300", "pdf")
        os.rename(os.path.join(self.out, "scan-001.pdf"),
                  os.path.join(self.tmp.name, "gray.pdf"))
        self.scan("Color", "300", "pdf")
        with open(os.path.join(self.out, "scan-001.pdf"), "rb") as f:
            self.assertEqual(f.read(5), b"%PDF-")
        self.scan("Color", "300", "jpg")
        self.assertEqual(sorted(os.listdir(self.out)),
                         ["scan-001.pdf", "scan-002.jpg"])
        if shutil.which("pdfinfo"):
            info = subprocess.run(["pdfinfo", os.path.join(self.out,
                                                           "scan-001.pdf")],
                                  capture_output=True, text=True).stdout
            # 85 x 117 px at 300 dpi = 20.4 x 28.1 pt; Qt rounds the page.
            self.assertRegex(info, r"Page size:\s+20 x 28 pts")
        if shutil.which("pdfimages"):
            images = subprocess.run(["pdfimages", "-list", os.path.join(
                self.out, "scan-001.pdf")], capture_output=True,
                text=True).stdout.splitlines()[2:]
            self.assertEqual(len(images), 1)
            # width, height, colour space, components, bits, encoding
            self.assertEqual(images[0].split()[3:9],
                             ["85", "117", "rgb", "3", "8", "image"])
            gray = subprocess.run(["pdfimages", "-list", os.path.join(
                self.tmp.name, "gray.pdf")], capture_output=True,
                text=True).stdout.splitlines()[2:]
            # lossless (Flate, "image"), not Qt's default JPEG
            self.assertEqual(gray[0].split()[3:9],
                             ["85", "117", "gray", "1", "8", "image"])

    def test_cancel(self):
        os.environ["FAKESCAN_DELAY"] = "0.2"
        p = self.panel
        p.start()
        self.wait(lambda: p.progress.value() > 0)
        p.cancel()
        self.wait(self.idle)
        self.assertEqual(p.message.text(), "Scan cancelled.")
        self.assertFalse(os.path.exists(self.out))
        self.assertTrue(p.scan_btn.isEnabled())

    def test_stale_options_do_not_enable_scan_during_find(self):
        p = self.panel
        os.environ["FAKESCAN_A_DELAY"] = "0.4"
        os.environ["FAKESCAN_F_DELAY"] = "1.2"
        p._device_changed()  # an options read is running...
        p.find_scanners()    # ...when Find is pressed
        end = time.monotonic() + 0.9
        while time.monotonic() < end:  # the old -A answer arrives meanwhile
            self.qapp.processEvents()
            time.sleep(0.01)
            self.assertFalse(p.scan_btn.isEnabled())
            self.assertFalse(p.dev_ready)
        os.environ["FAKESCAN_A_DELAY"] = "0"
        self.wait(lambda: p.dev_ready)
        self.assertTrue(p.scan_btn.isEnabled())

    def test_quit_while_saving_removes_raw_scan(self):
        tempfile.tempdir = self.tmp.name
        p = self.panel
        p.start()
        self.wait(lambda: p.saving)
        p.shutdown()  # what aboutToQuit does
        self.assertEqual([f for f in os.listdir(self.tmp.name)
                          if f.startswith("ricoh-scan-")], [])

    def test_scanner_choice_follows_printer_selection(self):
        os.environ["FAKESCAN_DEVICES"] = "2"
        p = self.panel
        a = {"connected": True, "bus": 1, "address": 5}
        b = {"connected": True, "bus": 1, "address": 9}
        p.find_scanners()
        self.wait(lambda: p.dev_ready)
        self.assertEqual(p.device_box.currentData(), "ricoh2:libusb:001:005")
        p.device_box.setCurrentIndex(1)  # picked by hand
        self.wait(lambda: p.dev_ready)
        p.activate()                     # tab shown again: choice kept
        p.set_printer(a)
        self.assertEqual(p.device_box.currentData(), "ricoh2:libusb:001:009")
        p.device_box.setCurrentIndex(0)
        self.wait(lambda: p.dev_ready)
        os.environ["FAKESCAN_DELAY"] = "0.1"
        p.start()
        p.set_printer(b)                 # another printer chosen mid-scan
        self.assertEqual(p.device_box.currentData(), "ricoh2:libusb:001:005")
        self.wait(lambda: self.idle() and p.dev_ready)
        self.assertEqual(p.device_box.currentData(), "ricoh2:libusb:001:009")
        self.assertIn("selected printer's scanner", p.device_note.text())

    def test_save_error_message(self):
        with open(self.out, "w") as f:  # "folder" is a file
            f.write("x")
        self.scan("Gray", "300", "png")
        msg = self.panel.message.text()
        self.assertTrue(msg.startswith("Cannot save "), msg)
        self.assertNotIn("Error", msg.split(":")[0])

    def test_busy_scanner(self):
        os.environ["FAKESCAN_ERROR"] = "busy"
        self.scan("Gray", "300", "png")
        self.assertIn("busy", self.panel.message.text())
        self.assertFalse(os.path.exists(self.out))


class Gui(unittest.TestCase):
    """Printer/queue binding of the monitor (no window needed)."""

    @classmethod
    def setUpClass(cls):
        cls.app = _gui_app()
        if cls.app is None:
            raise unittest.SkipTest("PySide6 not available")

    def queue_of(self, printers, queues, entry):
        me = types.SimpleNamespace(printers=printers, queues=queues,
                                   current=lambda: entry)
        return self.app.MainWindow.current_queue(me)

    def queue(self, name, uri, **kw):
        return self.app.cupsq.Queue(name=name, uri=uri, make_model=MODEL, **kw)

    def test_loose_queue_binds_to_the_only_unbound_printer(self):
        a = {"serial": "A", "connected": True}
        b = {"serial": "B", "connected": True}
        qa = self.queue("qa", "ricohsp://RICOH/SP%20112SU?serial=A")
        loose = self.queue("usb", "usb://RICOH/SP%20112SU")
        # B is the one printer without a queue: the loose queue is B's.
        self.assertIs(self.queue_of([a, b], [qa, loose], b), loose)
        self.assertIs(self.queue_of([a, b], [qa, loose], a), qa)
        # Two unbound printers: ambiguous, so neither gets it.
        self.assertIsNone(self.queue_of([a, b], [loose], a))
        self.assertIsNone(self.queue_of([a, b], [loose], b))
        self.assertIs(self.queue_of([a], [loose], a), loose)

    def test_print_server_queues_bind_by_uri(self):
        s = {"host": "192.168.88.7", "port": 631, "model": MODEL,
             "queue": "RICOH_SP_112SU_DDST",
             "local": "Ricoh_SP_112SU_on_192_168_88_7"}
        mine = self.queue(s["local"], "ricohnet://192.168.88.7:631/printers/"
                                      "RICOH_SP_112SU_DDST")
        by_hand = self.queue("hand", "ipp://192.168.88.7/printers/"
                                     "ricoh_sp_112su_ddst")
        elsewhere = self.queue("other", "ipp://192.168.88.8:631/printers/"
                                        "RICOH_SP_112SU_DDST")
        qa = self.queue("qa", "ricohsp://RICOH/SP%20112SU?serial=A")
        # Its serial (from the printer's info) never binds a USB queue.
        server = {"remote": s, "connected": True, "serial": "A"}
        self.assertIs(self.queue_of([server], [qa, by_hand, mine], server),
                      mine)
        self.assertIs(self.queue_of([server], [qa, by_hand], server), by_hand)
        self.assertIsNone(self.queue_of([server], [qa, elsewhere], server))
        # A network queue never stands in for a printer on USB (it was
        # bound to the one printer without a queue of its own).
        usb = {"serial": "B", "connected": True}
        driverless = self.queue("RICOH_SP_112SU_DDST_pine",
                                "implicitclass://RICOH_SP_112SU_DDST_pine/")
        for q in (mine, elsewhere, driverless):
            self.assertIsNone(self.queue_of([usb], [q], usb), q.uri)
        # Nor does the print server's printer count as one without a queue.
        loose = self.queue("usb", "usb://RICOH/SP%20112SU")
        self.assertIs(self.queue_of([usb, server], [loose, mine], usb), loose)

    def test_print_server_entries(self):
        app = self.app
        a = {"host": "H", "port": 631, "queue": "Q", "model": MODEL}
        b = dict(a, port=8631)  # another server on that machine
        c = dict(a, queue="Annex")
        self.assertNotEqual(app.entry_key({"remote": a}),
                            app.entry_key({"remote": b}))
        self.assertEqual(app.entry_key({"remote": a}), app.entry_key(
            {"remote": dict(a, host="h", queue="q")}))  # CUPS ignores case
        self.assertEqual(app.server_label(a, [a, b]),
                         "Ricoh SP 112SU on H (print server)")
        self.assertEqual(app.server_label(a, [a, b, c]),
                         "Ricoh SP 112SU on H (print server, queue Q)")

    def test_queue_status(self):
        status, q = self.app.queue_status, self.queue
        uri = "ricohnet://h/printers/Q"
        self.assertEqual(status(q("x", uri, state=4, reasons=[
            "cups-waiting-for-job-completed", "cups-ipp-missing-job-uuid"])),
            ("busy", "Printing",
             ["Waiting for the print server to finish the job"]))
        self.assertEqual(status(q("x", uri, state=4, state_message="Out of "
                                  "paper", reasons=["toner-low-report",
                                                    "media-empty-error"])),
                         ("error", "Out of paper", ["Toner low"]))
        self.assertEqual(status(q("x", uri, state=5, reasons=["paused"])),
                         ("warning", "Print queue paused", []))
        self.assertEqual(status(q("x", uri, accepting=False)),
                         ("warning", "Not accepting jobs", []))
        self.assertEqual(status(q("x", uri, reasons=[
            "com.ricoh-flip-stack-report"])), (
            "info", "Turn the printed stack over, then press Start", []))
        self.assertEqual(status(q("x", uri)),
                         ("info", "Print queue ready", []))
        self.assertEqual(self.app.SEVERITY_COLORS["service"], "#c62828")


@unittest.skipUnless(os.path.exists(FAKE_TOOL), "make fake first")
class Monitor(unittest.TestCase):
    """The monitor window with a print server (offscreen Qt): a fake
    status service with the fake tool's JSON; remote.py's queue functions,
    CUPS and the dialogs mocked (nothing real is changed or contacted)."""

    SERVER = {"host": "192.168.88.7", "port": 631, "model": MODEL,
              "queue": "RICOH_SP_112SU_DDST",
              "local": "Ricoh_SP_112SU_on_192_168_88_7"}
    URI = "ricohnet://192.168.88.7:631/printers/RICOH_SP_112SU_DDST"
    LABEL = "Ricoh SP 112SU on 192.168.88.7 (print server)"

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = _gui_app()
        if cls.app is None:
            raise unittest.SkipTest("PySide6 not available")
        from PySide6.QtWidgets import QApplication
        cls.qapp = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = tmp.name
        self.conf = os.path.join(t, "conf.ini")
        app, test = self.app, self
        self.usb = []      # what list_printers finds
        self.qs = []       # the local CUPS queues
        self.answers = {}  # StatusService method -> value, exception or fn
        self.calls = []    # (method, host, args...) it was asked
        self.listed = 0    # times CUPS was asked for its queues

        def queues():
            self.listed += 1
            return list(self.qs)

        class Service:
            def __init__(self, host, port=6631):
                self.host = host

            def __getattr__(self, name):
                def call(*args, **kw):
                    test.calls.append((name, self.host) + args +
                                      tuple(kw.values()))
                    a = test.answers.get(name)
                    if isinstance(a, Exception):
                        raise a
                    return a(*args, **kw) if callable(a) else a
                return call

        def unexpected(*a, **kw):
            raise AssertionError("not expected here: %r" % (a,))
        self.find = mock.Mock(side_effect=unexpected)
        self.create = mock.Mock(side_effect=unexpected)
        self.remove = mock.Mock(side_effect=unexpected)
        self.pin = mock.Mock(side_effect=unexpected)
        self.warnings = []
        env = {"RICOH_MONITOR_CONFIG": self.conf,
               "RICOH_SP1XX_TOOL": FAKE_TOOL,
               "FAKEUSB_STATE": os.path.join(t, "state"),
               "FAKEUSB_LOG": os.path.join(t, "log"),
               "RICOH_SCANIMAGE": os.path.join(t, "no-scanimage")}
        for patch in (
                mock.patch.dict(os.environ, env),
                mock.patch.object(app.remote, "StatusService", Service),
                mock.patch.object(app.remote, "find_queues", self.find),
                mock.patch.object(app.remote, "create_queue", self.create),
                mock.patch.object(app.remote, "remove_queue", self.remove),
                mock.patch.object(app.PinDialog, "ask", self.pin),
                mock.patch.object(app.device, "list_printers",
                                  lambda: list(self.usb)),
                mock.patch.object(app.cupsq, "available", lambda: True),
                mock.patch.object(app.cupsq, "queues", queues),
                mock.patch.object(app.cupsq, "jobs", lambda *a, **kw: []),
                mock.patch.object(app.cupsq, "ppd_choices", lambda q: {}),
                mock.patch.object(app.cupsq, "user_defaults", lambda q: {}),
                mock.patch.object(app.QMessageBox, "warning",
                                  lambda parent, title, text:
                                  self.warnings.append(text)),
                mock.patch.object(app.QMessageBox, "information",
                                  lambda parent, title, text:
                                  self.warnings.append(text))):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("SANE_NET_HOSTS", None)  # patch.dict puts it back
        self.win = None

    def tearDown(self):
        from PySide6.QtCore import QThreadPool
        QThreadPool.globalInstance().waitForDone(10000)
        if self.win is not None:
            self.win.quitting_now()
            self.win.deleteLater()
        self.qapp.processEvents()

    def wait(self, cond, timeout=20):
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                self.fail("timed out; the window says: %s / %s" % (
                    self.win.banner.title.text(),
                    self.win.banner.detail.text()) if self.win else "")
            self.qapp.processEvents()
            time.sleep(0.005)

    def tool(self, *args):
        r = subprocess.run([FAKE_TOOL, "--json", *args], capture_output=True,
                           text=True, env=os.environ)
        return json.loads(r.stdout)

    def queue(self, name=SERVER["local"], uri=URI, **kw):
        return self.app.cupsq.Queue(name=name, uri=uri, make_model=MODEL,
                                    uses_new_driver=True, **kw)

    def configure(self, *servers):
        prefs = self.app.scanpanel.settings()
        prefs.setValue("servers/list", json.dumps(list(servers)))
        prefs.sync()

    def serve(self, busy=None):
        """The status service, answering with the fake tool's readings."""
        cmds = {"settings": "get"}
        self.answers.update(
            hello={"service": "ricoh-sp1xx", "api": 1, "writes": True,
                   "writes_note": ""},
            state=lambda: {"busy": busy, "status": self.tool("status"),
                           "age": 0.5, "writes": True},
            read=lambda kind, fresh=False: self.tool(cmds.get(kind, kind)))

    def window(self):
        self.win = win = self.app.MainWindow()
        win.timer.stop()  # the tests poll by hand
        # Discovered (Refresh is disabled until then), the status shown.
        self.wait(lambda: self.listed and win.refresh_btn.isEnabled() and
                  win.banner.title.text() not in ("—", "Reading printer "
                                                  "status…"))
        return win

    def asked(self, name):
        return [c for c in self.calls if c[0] == name]

    def settle(self):
        """Every worker done and its answer handled (some start another)."""
        from PySide6.QtCore import QThreadPool
        for _ in range(4):
            QThreadPool.globalInstance().waitForDone(10000)
            self.qapp.processEvents()

    def held(self, name):
        """The service's `name` answers once the returned event is set."""
        gate, answer = threading.Event(), self.answers[name]
        self.addCleanup(gate.set)

        def call(*args, **kw):
            gate.wait(10)
            if isinstance(answer, Exception):
                raise answer
            return answer(*args, **kw) if callable(answer) else answer
        self.answers[name] = call
        return gate

    def test_print_server_dialog(self):
        app = self.app
        found = [dict(self.SERVER, queue=q, uri="ipp://x") for q in
                 ("Annex", "RICOH_SP_112SU_DDST")]
        for s in found:
            s.pop("local")
        self.find.side_effect = None
        self.find.return_value = found

        def create(server, taken=()):  # what lpadmin would do
            self.qs.append(self.queue(uri=app.remote.printer_uri(
                server["host"], server["port"], server["queue"], "ricohnet")))
            return self.SERVER["local"]
        self.create.side_effect = create
        self.serve()
        win = self.window()
        self.assertEqual(win.printers, [])
        dlg = app.ServerDialog(win)
        dlg.show()
        self.assertEqual(dlg.address.text(), "")
        self.assertFalse(dlg.remove_btn.isEnabled())
        dlg.address.setText("192.168.88.7")
        with mock.patch.object(app.QInputDialog, "getItem",
                               return_value=("RICOH_SP_112SU_DDST (Ricoh SP "
                                             "112SU)", True)) as pick:
            dlg.connect_btn.click()
            self.wait(lambda: not dlg.isVisible())
        self.find.assert_called_once_with("192.168.88.7")
        self.assertEqual(pick.call_args[0][3], [
            "Annex (Ricoh SP 112SU)", "RICOH_SP_112SU_DDST (Ricoh SP 112SU)"])
        self.create.assert_called_once_with(found[1], taken=[])
        self.assertEqual(app.load_servers(app.scanpanel.settings()),
                         [self.SERVER])
        # Added: selected, bound to its queue, its scanner through saned.
        self.wait(lambda: win.selector.currentText() == self.LABEL)
        self.assertEqual(win.current_queue().name, self.SERVER["local"])
        self.assertEqual(win.scan_panel.net_hosts, ["192.168.88.7"])
        self.assertIn(self.SERVER["local"], win.statusBar().currentMessage())
        dlg.deleteLater()

        # Remove: asks, removes the queue it made, forgets the server.
        dlg = app.ServerDialog(win)
        dlg.show()
        self.assertEqual(dlg.address.text(), "192.168.88.7")
        self.assertEqual(dlg.list.currentRow(), 0)
        self.assertIn(self.LABEL, dlg.list.item(0).text())
        self.remove.side_effect = lambda name: self.qs.clear()
        with mock.patch.object(app.QMessageBox, "question",
                               return_value=app.QMessageBox.No) as ask:
            dlg.remove_btn.click()
        self.assertIn(self.SERVER["local"], ask.call_args[0][2])
        self.remove.assert_not_called()
        with mock.patch.object(app.QMessageBox, "question",
                               return_value=app.QMessageBox.Yes):
            dlg.remove_btn.click()
            self.wait(lambda: dlg.result.text().startswith("Removed"))
        self.remove.assert_called_once_with(self.SERVER["local"])
        self.assertEqual(app.load_servers(app.scanpanel.settings()), [])
        self.assertEqual(dlg.list.count(), 0)
        self.wait(lambda: win.printers == [])

        # A failure is shown in the dialog, which stays open.
        self.find.side_effect = app.remote.RemoteError(
            "Cannot connect to the print server at nowhere:631. Is it on "
            "and on this network?")
        dlg.address.setText("nowhere")
        dlg.connect_btn.click()
        self.wait(lambda: dlg.connect_btn.isEnabled())
        self.assertIn("Cannot connect", dlg.result.text())
        self.assertTrue(dlg.isVisible())
        self.create.assert_called_once()
        dlg.close()
        dlg.deleteLater()

    def test_print_servers_printer(self):
        app = self.app
        self.configure(self.SERVER)
        self.qs = [self.queue()]
        self.serve(busy="printing")
        win = self.window()
        self.assertEqual(win.selector.currentText(), self.LABEL)
        p = win.current()
        self.assertNotIn("bus", p)  # the Scan tab matches those
        self.assertEqual(win.current_queue().name, self.SERVER["local"])
        self.assertEqual(win.queue_name.text(), self.SERVER["local"])
        self.assertEqual(win.banner.title.text(), "Ready")
        self.assertEqual(win.banner.detail.text(),
                         "The print server is printing.\nThrough the print "
                         "server at 192.168.88.7")
        self.assertEqual((win.counter_total.text(), win.toner.bar.value()),
                         ("1337", 35))
        self.assertEqual(win.scan_panel.server_busy("192.168.88.7"),
                         "printing")
        win.tabs.setCurrentIndex(1)
        self.wait(lambda: win.joblog_table.rowCount() == 2)
        self.assertEqual(win.joblog_table.item(0, 2).text(), "testpage.pdf")
        win.tabs.setCurrentIndex(4)

        def rows(form):
            role = form.ItemRole
            return [tuple(form.itemAt(i, r).widget().text()
                          for r in (role.LabelRole, role.FieldRole))
                    for i in range(form.rowCount())]
        self.wait(lambda: win.counters_form.rowCount() > 0)
        info = rows(win.info_form)
        self.assertEqual(info[:3], [("Print server:", "192.168.88.7"),
                                    ("Queue there:", "RICOH_SP_112SU_DDST"),
                                    ("Printer here:", self.SERVER["local"])])
        self.assertIn(("Serial number:", "X000T000000"), info)
        self.assertIn(("Print total:", "1337"), rows(win.counters_form))
        self.assertEqual(p["serial"], "X000T000000")
        reads = [c[2] for c in self.asked("read")]
        self.assertEqual(sorted(reads), ["counters", "info", "joblog"])
        # Polled again: still the print server's printer, still no USB.
        win.discover()
        self.wait(lambda: len(self.asked("state")) >= 2)
        self.assertEqual(win.selector.currentText(), self.LABEL)
        # Quitting does not wait for a print server's answer.
        with mock.patch.object(app.remote, "abort") as abort:
            win.quitting_now()
        abort.assert_called_once_with()

    def test_print_server_without_the_status_service(self):
        app = self.app
        self.configure(self.SERVER)
        self.qs = [self.queue(state=4, reasons=["media-empty-error"],
                              marker_levels=[40])]
        note = app.remote.NO_SERVICE % ("192.168.88.7", 6631)
        self.answers["state"] = app.remote.Unavailable(note)
        win = self.window()
        self.assertEqual(win.banner.title.text(), "Out of paper")
        self.assertEqual(win.banner.detail.text(), note)
        self.assertEqual(win.toner.bar.value(), 40)
        # Asked again once a minute, or at once with Refresh.
        win.refresh_status()
        win.tabs.setCurrentIndex(4)
        self.assertIn("server-setup.sh", win.info_form.itemAt(
            3, win.info_form.ItemRole.SpanningRole).widget().text())
        self.assertEqual(len(self.asked("state")), 1)
        win.missing["192.168.88.7"] = (note, time.monotonic() - 61)
        win.refresh_status()
        self.wait(lambda: len(self.asked("state")) == 2)
        self.serve()
        win.refresh_btn.click()
        self.wait(lambda: win.banner.title.text() == "Ready")
        self.assertEqual(len(self.asked("state")), 3)
        # Before a scan there: the local queue sends it a job.
        self.answers["state"] = app.remote.Unavailable(note)
        self.assertEqual(win.scan_panel.server_busy("192.168.88.7"),
                         "printing")

    def test_settings_and_reports_need_the_pin(self):
        app = self.app
        self.configure(self.SERVER)
        self.qs = [self.queue()]
        self.serve()
        sent = []

        def change(values, pin):
            if pin != "4711":
                raise app.remote.Refused("pin_wrong", "Wrong PIN.")
            sent.append(values)
            return {"ok": True}
        self.answers["set"] = change
        self.answers["report"] = lambda kind, pin: {"ok": True}
        self.pin.side_effect = [("1234", True), ("4711", True)]
        win = self.window()
        shown = []

        def run(dlg):
            """ConfigDialog.exec: change a setting, press OK, wait."""
            shown.append(dlg.windowTitle())
            dlg.show()
            dlg.widgets["low_humidity"][1].setChecked(True)
            dlg.ok_clicked.emit()
            self.wait(lambda: not dlg.isVisible() or dlg.buttons.isEnabled())
            dlg.close()
            return 0
        with mock.patch.object(app.ConfigDialog, "exec", run):
            win.open_config()
            self.wait(lambda: shown)
            self.wait(lambda: sent)
        self.assertEqual(shown, ["Printer Configuration (print server)"])
        self.assertEqual(self.asked("read")[-2:], [
            ("read", "192.168.88.7", "schema", True),
            ("read", "192.168.88.7", "settings", True)])
        # A wrong PIN: asked again (not sent again by itself), then kept.
        self.assertEqual([c[3:] for c in self.asked("set")],
                         [("1234",), ("4711",)])
        self.assertEqual([c[0][2] for c in self.pin.call_args_list],
                         [None, "Wrong PIN."])
        self.assertEqual(sent, [{"low_humidity": 1}])
        self.assertEqual(win._pins(), {"192.168.88.7": "4711"})
        # Remembered: not asked; a refusal is shown, never retried.
        self.answers["set"] = app.remote.Refused(
            "pin_locked", "Too many wrong PINs: try again in 5 minutes.")
        with mock.patch.object(app.ConfigDialog, "exec", run):
            win.open_config()
            self.wait(lambda: self.warnings)
        self.assertEqual(self.warnings,
                         ["Too many wrong PINs: try again in 5 minutes."])
        self.assertEqual(len(self.asked("set")), 3)
        self.assertEqual(self.asked("set")[-1][3], "4711")
        self.assertEqual(self.pin.call_count, 2)
        # Only this user may read the settings file with the PIN in it.
        self.assertEqual(os.stat(self.conf).st_mode & 0o777, 0o600)
        # Print (List / Test): once, however often it is clicked meanwhile.
        gate = self.held("report")
        win.report_btn.click()
        win.report_btn.click()
        win.print_report()
        self.wait(lambda: self.asked("report"))
        gate.set()
        self.wait(lambda: "sent to the printer" in
                  win.statusBar().currentMessage())
        self.settle()
        self.assertEqual(self.asked("report"),
                         [("report", "192.168.88.7", "test", "4711")])
        self.assertTrue(win.report_btn.isEnabled())
        # A remembered PIN the server finds wrong is forgotten, and asked
        # for; "Remember" unchecked: kept for this once only.
        self.answers["report"] = lambda kind, pin: change({}, pin)
        win._set_pin("192.168.88.7", "4710")
        self.pin.side_effect = [("4711", False)]
        win.print_report()
        self.wait(lambda: win.report_btn.isEnabled())
        self.settle()
        self.assertEqual([c[3] for c in self.asked("report")[1:]],
                         ["4710", "4711"])
        self.assertEqual(self.pin.call_args[0][2], "Wrong PIN.")
        self.assertEqual(win._pins(), {})
        # Cancelled: nothing is sent.
        self.pin.side_effect = None
        self.pin.return_value = None
        asks = self.pin.call_count
        win.print_report()
        self.wait(lambda: win.report_btn.isEnabled())
        self.settle()
        self.assertEqual(self.pin.call_count, asks + 1)
        self.assertEqual(len(self.asked("report")), 3)
        # No PIN to ask for: changes are off there, or no service.
        note = "Changes need a PIN: run server-setup.sh --pin on the server."
        self.answers["hello"] = {"service": "ricoh-sp1xx", "api": 1,
                                 "writes": False, "writes_note": note}
        win.print_report()
        self.wait(lambda: win.report_btn.isEnabled())
        self.assertEqual(self.warnings[-1], note)
        missing = app.remote.NO_SERVICE % ("192.168.88.7", 6631)
        win.missing["192.168.88.7"] = (missing, time.monotonic())
        hellos = len(self.asked("hello"))
        win.print_report()
        self.assertEqual(self.warnings[-1], missing)
        self.settle()
        self.assertEqual((self.pin.call_count, len(self.asked("report")),
                          len(self.asked("hello"))), (asks + 1, 3, hellos))
        # A removed server's PIN is forgotten.
        win._set_pin("192.168.88.7", "4711")
        win.forget_server(self.SERVER)
        self.assertEqual(win._pins(), {})

    def test_usb_printer_next_to_a_print_server(self):
        self.usb = self.tool("list")["printers"]
        # A queue made by hand to the print server: not the USB printer's.
        self.qs = [self.queue("hand", "ipp://192.168.88.7/printers/"
                                      "RICOH_SP_112SU_DDST")]
        self.serve()
        win = self.window()
        self.assertEqual([win.selector.itemText(i)
                          for i in range(win.selector.count())],
                         ["RICOH SP 112SU  (serial X000T000000)", self.LABEL])
        self.assertIsNone(win.current_queue())
        self.assertEqual(win.banner.title.text(), "Ready")
        win.tabs.setCurrentIndex(4)  # counters for USB too
        self.wait(lambda: win.counters_form.rowCount() > 0)
        self.assertEqual(win.counters_form.itemAt(
            0, win.counters_form.ItemRole.FieldRole).widget().text(), "1337")
        self.assertEqual(self.calls, [])
        win.selector.setCurrentIndex(1)
        self.assertEqual(win.current_queue().name, "hand")
        self.wait(lambda: self.asked("read"))  # the tab is shown
        # The selection survives rediscovery, by host and queue.
        self.usb = []
        win.discover()
        self.wait(lambda: win.selector.count() == 1)
        self.assertEqual(win.selector.currentText(), self.LABEL)

    def test_two_queues_on_one_print_server(self):
        # A local queue each: with one name, lpadmin would point the first
        # at the second, and Remove would take the other's away.
        app = self.app
        found = [dict(self.SERVER, queue=q, uri="ipp://x") for q in
                 ("Annex", "RICOH_SP_112SU_DDST")]
        for s in found:
            s.pop("local")
        self.find.side_effect = None
        self.find.return_value = found

        def create(server, taken=()):  # what lpadmin would do
            name = app.remote.local_queue_name(server, taken)
            self.qs = [q for q in self.qs if q.name != name] + [self.queue(
                name, app.remote.printer_uri(server["host"], server["port"],
                                             server["queue"], "ricohnet"))]
            return name
        self.create.side_effect = create
        self.usb = self.tool("list")["printers"]
        self.serve()
        win = self.window()
        for i, pick in enumerate(("RICOH_SP_112SU_DDST", "Annex"), 1):
            dlg = app.ServerDialog(win)
            dlg.show()
            dlg.address.setText("192.168.88.7")
            with mock.patch.object(app.QInputDialog, "getItem",
                                   return_value=(pick + " (Ricoh SP 112SU)",
                                                 True)):
                dlg.connect_btn.click()
                self.wait(lambda: not dlg.isVisible())
            dlg.deleteLater()
            # Selected, next to the USB printer.
            self.wait(lambda: win.selector.count() == i + 1 and
                      win.selector.currentIndex() == i)
        names = [s["local"] for s in app.load_servers(app.scanpanel.settings())]
        self.assertEqual(names, [self.SERVER["local"],
                                 self.SERVER["local"] + "_Annex"])
        self.assertEqual([win.selector.itemText(i) for i in (1, 2)], [
            self.LABEL[:-1] + ", queue RICOH_SP_112SU_DDST)",
            self.LABEL[:-1] + ", queue Annex)"])
        self.assertEqual(win.current_queue().name, names[1])
        win.selector.setCurrentIndex(1)
        self.assertEqual(win.current_queue().name, names[0])
        # Removing the first removes only its queue.
        self.remove.side_effect = lambda name: setattr(
            self, "qs", [q for q in self.qs if q.name != name])
        dlg = app.ServerDialog(win)
        dlg.show()
        self.assertEqual(dlg.list.currentRow(), 0)
        with mock.patch.object(app.QMessageBox, "question",
                               return_value=app.QMessageBox.Yes):
            dlg.remove_btn.click()
            self.wait(lambda: dlg.result.text().startswith("Removed"))
        self.remove.assert_called_once_with(names[0])
        self.wait(lambda: win.selector.count() == 2)
        self.assertEqual(win.selector.itemText(1), self.LABEL)
        win.selector.setCurrentIndex(1)
        self.assertEqual(win.current_queue().name, names[1])
        dlg.close()
        dlg.deleteLater()

    def test_status_answers_follow_the_selection(self):
        # Shown only while that server's printer is selected; one request
        # at a time, however often the selection changes meanwhile.
        self.usb = self.tool("list")["printers"]
        self.configure(self.SERVER)
        self.qs = [self.queue()]
        self.serve(busy="printing")
        state = self.answers["state"]
        self.answers["state"] = self.app.remote.Unavailable("No service.")
        gate = self.held("state")
        win = self.window()
        for i in (1, 0, 1, 0):
            win.selector.setCurrentIndex(i)
        self.wait(lambda: win.banner.title.text() == "Ready")  # USB's
        gate.set()
        self.settle()
        self.assertEqual(len(self.asked("state")), 1)
        self.assertEqual(win.selector.currentIndex(), 0)
        self.assertEqual(win.banner.title.text(), "Ready")
        self.assertNotIn("service", win.banner.detail.text())
        self.assertEqual(win.missing, {})
        self.answers["state"] = state
        win.selector.setCurrentIndex(1)
        self.wait(lambda: "The print server is printing" in
                  win.banner.detail.text())
        self.assertEqual(len(self.asked("state")), 2)
        # The info of the printer selected before is not shown.
        gate = self.held("read")
        win.tabs.setCurrentIndex(4)
        self.wait(lambda: self.asked("read"))
        win.selector.setCurrentIndex(0)
        self.wait(lambda: win.counters_form.rowCount() > 0)  # USB's
        gate.set()
        self.settle()
        self.assertEqual(win.printers[1]["serial"], "")
        self.assertNotIn("192.168.88.7", win.server_info)
        self.assertEqual(win.info_form.itemAt(
            0, win.info_form.ItemRole.LabelRole).widget().text(),
            "Vendor:")
        # Before a scan there, the print server is asked: not polled while
        # the USB printer is selected.
        self.assertEqual(win.scan_panel.server_busy("192.168.88.7"),
                         "printing")
        self.serve()  # the job has ended
        self.assertIsNone(win.scan_panel.server_busy("[192.168.88.7]"))

    def test_refusals_and_errors(self):
        app = self.app
        self.configure({k: v for k, v in self.SERVER.items()
                        if k != "model"})  # edited by hand
        self.qs = [self.queue(state=4, reasons=["media-empty-error"])]
        why = "This print server does not serve your network (allow= …)."
        self.answers["state"] = app.remote.Refused("forbidden_network", why)
        win = self.window()
        self.assertEqual(win.selector.currentText(),
                         "Ricoh SP 1xx on 192.168.88.7 (print server)")
        # It answered: the local queue's state, and asked again next time.
        self.assertEqual(win.banner.title.text(), "Out of paper")
        self.assertEqual(win.banner.detail.text(), why)
        self.settle()
        err = app.remote.RemoteError("No route to the print server at "
                                     "192.168.88.7:6631.")
        self.answers["state"] = err
        win.refresh_status()
        self.wait(lambda: win.banner.title.text() ==
                  "Cannot reach the print server")
        self.assertEqual(win.banner.detail.text(), str(err))
        self.assertEqual(len(self.asked("state")), 2)


def cups_raster(w, h, cs, px, offset=None):
    """A one-page uncompressed CUPS raster (RaS3) on an A6 sheet at 600 dpi:
    8-bit W (grey), K (ink) or RGB pixels. An offset (x, y) in pixels makes
    the raster that imaging box (as Ghostscript sends it); None: +0+0."""
    sw, sh = (float(v) for v in A6_PT.split("x"))
    bpp = 24 if cs == "RGB" else 8
    hdr = bytearray(1796)  # cups_page_header2_t

    def u32(off, v):
        struct.pack_into("<I", hdr, off, v)

    def f32(off, v):
        struct.pack_into("<f", hdr, off, v)

    u32(276, 600)  # HWResolution
    u32(280, 600)
    u32(340, 1)  # NumCopies
    u32(352, round(sw))  # PageSize
    u32(356, round(sh))
    u32(372, w)  # cupsWidth, cupsHeight
    u32(376, h)
    u32(384, 8)  # cupsBitsPerColor, cupsBitsPerPixel, cupsBytesPerLine
    u32(388, bpp)
    u32(392, w * bpp // 8)
    u32(400, {"W": 0, "RGB": 1, "K": 3}[cs])  # cupsColorSpace (chunked)
    u32(420, 3 if cs == "RGB" else 1)  # cupsNumColors
    f32(428, sw)  # cupsPageSize
    f32(432, sh)
    if offset:  # cupsImagingBBox: left, bottom, right, top
        x, y = (v * 72 / 600 for v in offset)
        f32(436, x)
        f32(440, sh - y - h * 72 / 600)
        f32(444, x + w * 72 / 600)
        f32(448, sh - y)
    return struct.pack("<I", 0x52615333) + bytes(hdr) + px


@unittest.skipUnless(shutil.which("cupsfilter") and shutil.which("gs"),
                     "cupsfilter/ghostscript not available")
class CupsChain(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = cls.tmp.name
        sb = os.path.join(t, "serverbin", "filter")
        os.makedirs(sb)
        for name in os.listdir("/usr/lib/cups/filter"):
            if name == "rastertoricohddst":
                continue  # always test the freshly built filter
            os.symlink(os.path.join("/usr/lib/cups/filter", name),
                       os.path.join(sb, name))
        os.symlink(FILTER, os.path.join(sb, "rastertoricohddst"))
        cls.conf = os.path.join(t, "cups-files.conf")
        with open(cls.conf, "w") as f:
            f.write("ServerBin %s\nDataDir /usr/share/cups\nServerRoot /etc/cups\n"
                    % os.path.dirname(sb))
        cls.pdf = os.path.join(t, "test.pdf")
        subprocess.run(["gs", "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE",
                        "-sDEVICE=pdfwrite", "-o", cls.pdf,
                        os.path.join(ROOT, "tests", "data", "testpage.ps")],
                       check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_chain(self, *opts):
        ppd = os.path.join(ROOT, "ppd", "out", "Ricoh-SP_112SU.ppd")
        r = subprocess.run(["cupsfilter", "-c", self.conf, "-p", ppd, "-m",
                            "printer/foo", "-e", *opts, self.pdf],
                           capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        return decode(r.stdout)

    def test_default_job(self):
        _, pages, _ = self.run_chain()
        self.assertEqual(len(pages), 3)
        self.assertEqual(pages[0]["fields"]["PAPER"], "A4")

    def test_copies_are_not_multiplied(self):
        # Collated: pdftopdf may make the copies; never N x N pages.
        _, pages, _ = self.run_chain("-n", "2", "-o", "collate=true")
        self.assertEqual(len(pages), 6)
        self.assertTrue(all(p["fields"]["COPIES"] == "1" for p in pages))
        # Uncollated: one pass with hardware copies.
        _, pages, _ = self.run_chain("-n", "2", "-o", "collate=false")
        self.assertEqual([p["fields"]["COPIES"] for p in pages], ["2"] * 3)
        # Collated duplex: 2 copies x 2 sheets x 2 sides, one flip.
        _, pages, _ = self.run_chain("-n", "2", "-o", "collate=true", "-o",
                                     "sides=two-sided-long-edge")
        self.assertEqual(len(pages), 8)
        self.assertEqual(sum(p["flip"] for p in pages), 1)

    def test_collation_precedence(self):
        # An explicit Collate wins over multiple-document-handling...
        _, pages, _ = self.run_chain(
            "-n", "2", "-o", "Collate=True", "-o",
            "multiple-document-handling=separate-documents-uncollated-copies")
        self.assertEqual(len(pages), 6)
        # ...and sheet-collate=uncollated means one pass with COPIES=2.
        _, pages, _ = self.run_chain("-n", "2", "-o", "sheet-collate=uncollated")
        self.assertEqual([p["fields"]["COPIES"] for p in pages], ["2"] * 3)

    def raster(self, *opts):
        ppd = os.path.join(ROOT, "ppd", "out", "Ricoh-SP_112SU.ppd")
        r = subprocess.run(["cupsfilter", "-c", self.conf, "-p", ppd, "-m",
                            "application/vnd.cups-raster", "-e", *opts,
                            self.pdf], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        return bytearray(r.stdout)

    def run_filter(self, data, copies, options, content_type=None):
        path = os.path.join(self.tmp.name, "job.ras")
        with open(path, "wb") as f:
            f.write(data)
        env = dict(os.environ,
                   PPD=os.path.join(ROOT, "ppd", "out", "Ricoh-SP_112SU.ppd"))
        env.pop("CONTENT_TYPE", None)
        if content_type:
            env["CONTENT_TYPE"] = content_type
        r = subprocess.run([FILTER, "1", "user", "title", str(copies), options,
                            path], capture_output=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        return decode(r.stdout)[1]

    def test_raster_header_collate_ignored(self):
        # pwgtoraster copies the PPD's Collate default into the header even
        # for uncollated jobs: only the options decide.
        data = self.raster("-n", "2", "-o", "collate=false")
        hdr = 4  # cups_page_header2_t follows the sync word
        self.assertEqual(struct.unpack_from("<I", data, hdr + 340)[0], 2)
        struct.pack_into("<I", data, hdr + 264, 1)  # Collate = true
        pages = self.run_filter(data, 1, "collate=false")
        self.assertEqual([p["fields"]["COPIES"] for p in pages], ["2"] * 3)

    def test_raster_document_copies_from_arguments(self):
        # A raster file printed as is: CUPS passes the copies in argv[4].
        data = self.raster()
        pages = self.run_filter(data, 3, "collate=false",
                                "application/vnd.cups-raster")
        self.assertEqual([p["fields"]["COPIES"] for p in pages], ["3"] * 3)
        pages = self.run_filter(data, 2, "collate=true",
                                "application/vnd.cups-raster")
        self.assertEqual(len(pages), 6)

    def test_letter_duplex_options(self):
        _, pages, _ = self.run_chain("-o", "PageSize=Letter", "-o",
                                     "sides=two-sided-long-edge", "-o",
                                     "MediaType=Recycle")
        self.assertEqual(len(pages), 4)
        self.assertEqual(pages[0]["fields"]["PAPER"], "LETTER")
        self.assertEqual(pages[0]["fields"]["MEDIATYPE"], "RECYCLE")
        self.assertTrue(pages[2]["flip"])

    def test_scan_text_option(self):
        _, _, plain = self.run_chain()
        _, pages, bold = self.run_chain("-o", "RicohScanText=Bold")
        self.assertEqual(len(pages), 3)
        self.assertEqual(pages[0]["fields"]["PAPER"], "A4")
        # The filter applies it: the black text of the test page grows.
        self.assertGreater(sum(bold), sum(plain))

    def filter_stream(self, data, options):
        path = os.path.join(self.tmp.name, "scan.ras")
        with open(path, "wb") as f:
            f.write(data)
        env = dict(os.environ,
                   PPD=os.path.join(ROOT, "ppd", "out", "Ricoh-SP_112SU.ppd"))
        env.pop("CONTENT_TYPE", None)
        r = subprocess.run([FILTER, "1", "user", "title", "1", options, path],
                           capture_output=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        return r.stdout

    def filter_dots(self, data, options):
        """The printed page of a one-page raster, as _Dots."""
        stream = self.filter_stream(data, options)
        with tempfile.TemporaryDirectory() as tmp:
            decode(stream, pbm_dir=tmp)
            with open(os.path.join(tmp, "page-001.pbm"), "rb") as f:
                return _Dots(f.read())

    def test_scan_text_raster_sources_and_offsets(self):
        # A page darker than the algorithm's paper threshold (all grey
        # <= 135) is left as it is, so Bold must print exactly what Off
        # prints: the same rows at the raster's offset, the screen in the
        # same phase, the same grey from W, K (ink) and RGB sources. The
        # RGB tint (v + 40, v - 20, v + 60) has the vendor grey v + 5, not
        # its green channel.
        w, h = 900, 600
        grey = bytes(20 + (x * 7 + y * 3 + (x // 50) * (y // 40) * 11) % 111
                     for y in range(h) for x in range(w))
        tint = {v: bytes((v + 40, v - 20, v + 60)) for v in range(20, 131)}
        sources = {"W": grey,
                   "K": grey.translate(bytes(255 - v for v in range(256))),
                   "RGB": b"".join(tint[v] for v in grey)}
        # +0+0, Ghostscript's A4 imaging box, a raster cropped by the sheet.
        for offset in (None, (109, 109), (1601, 2950)):
            for cs, px in sources.items():
                data = cups_raster(w, h, cs, px, offset)
                off = self.filter_stream(data, "RicohScanText=Off")
                bold = self.filter_stream(data, "RicohScanText=Bold")
                self.assertEqual(_no_stamp(bold), _no_stamp(off), (offset, cs))
        # Faded text through the whole step, black and white only (so the
        # dots do not depend on the screen phase): at an offset it prints the
        # page it prints at +0+0, moved by the offset.
        p = _Page(w, h, 246, grain=4)
        p.text(40, 40, 860, 560, 175)
        opts = "RicohScanText=Bold RicohHalftone=Threshold"
        base = self.filter_dots(cups_raster(w, h, "W", bytes(p.px)), opts)
        rows = [base.row_bits(y) for y in range(h)]
        self.assertEqual(base.count(0, h, base.w, base.h), 0)
        self.assertGreater(base.share(p.cores), 0.97)
        plain = self.filter_dots(cups_raster(w, h, "W", bytes(p.px)),
                                 "RicohScanText=Off RicohHalftone=Threshold")
        self.assertLess(plain.share(p.cores), 0.5)
        for ox, oy in ((109, 109), (1201, 2003)):
            dots = self.filter_dots(
                cups_raster(w, h, "W", bytes(p.px), (ox, oy)), opts)
            self.assertEqual(dots.count(0, 0, dots.w, dots.h),
                             base.count(0, 0, base.w, base.h), (ox, oy))
            self.assertEqual([dots.row_bits(y + oy) for y in range(h)],
                             [r >> ox for r in rows], (ox, oy))



# ---------------------------------------------------------------------------
# Print tab engine: gui/ricoh_monitor/printlayout.py, printdoc.py, printjob.py
# and the encoder's preview mode (ddst-encode -G).

def _printlayout():
    sys.path.insert(0, os.path.join(ROOT, "gui"))
    try:
        from ricoh_monitor import printlayout  # no Qt needed
        return printlayout
    finally:
        sys.path.pop(0)


def _print_modules():
    """(QApplication, printlayout, printdoc, printjob) with offscreen Qt."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    sys.path.insert(0, os.path.join(ROOT, "gui"))
    try:
        from PySide6.QtWidgets import QApplication
        from ricoh_monitor import printdoc, printjob, printlayout
    except ImportError as e:
        raise unittest.SkipTest("PySide6 not available: %s" % e)
    finally:
        sys.path.pop(0)
    return (QApplication.instance() or QApplication([]), printlayout,
            printdoc, printjob)


def _print_make_pdf(path, pages, size_mm=(105, 148), landscape=False, grey_text=False,
                    centre=False):
    """A PDF made with QPdfWriter: page i (from 1) has a frame, a red mark
    near its top-left corner and i black bars 5 mm high, so its dots grow
    with its number; `grey_text`: lines of faded text instead of the bars;
    `centre`: a black square over a red bar at the page's centre."""
    from PySide6.QtCore import QMarginsF, QRectF, QSizeF, Qt
    from PySide6.QtGui import (QColor, QFont, QPageLayout, QPageSize,
                               QPainter, QPdfWriter, QPen)
    w = QPdfWriter(path)
    w.setResolution(72)
    w.setPageSize(QPageSize(QSizeF(*size_mm), QPageSize.Millimeter))
    w.setPageOrientation(QPageLayout.Landscape if landscape else QPageLayout.Portrait)
    w.setPageMargins(QMarginsF(0, 0, 0, 0))
    p = QPainter(w)
    mm = 72 / 25.4
    for i in range(1, pages + 1):
        if i > 1:
            w.newPage()
        r = w.pageLayout().fullRectPoints()
        fw, fh = r.width() - 20 * mm, r.height() - 20 * mm  # a frame 1 pt wide
        for x, y, w_, h_ in ((0, 0, fw, 1), (0, fh - 1, fw, 1), (0, 0, 1, fh), (fw - 1, 0, 1, fh)):
            p.fillRect(QRectF(10 * mm + x, 10 * mm + y, w_, h_), Qt.black)
        p.fillRect(QRectF(12 * mm, 12 * mm, 8 * mm, 8 * mm), QColor(255, 0, 0))  # top-left mark
        if grey_text:
            p.setPen(QColor(170, 170, 170))
            p.setFont(QFont("sans-serif", 9))
            for k in range(12):
                p.drawText(QRectF(14 * mm, (24 + 6 * k) * mm, 70 * mm, 6 * mm),
                           "The quick brown fox jumps over the lazy dog")
        else:
            for k in range(i):
                p.fillRect(QRectF(20 * mm, (25 + 8 * k) * mm, 60 * mm, 5 * mm), Qt.black)
        if centre:
            cx, cy = r.width() / 2, r.height() / 2
            p.fillRect(QRectF(cx - 15 * mm, cy - 15 * mm, 30 * mm, 20 * mm), Qt.black)
            p.fillRect(QRectF(cx - 15 * mm, cy + 5 * mm, 30 * mm, 10 * mm), QColor(255, 0, 0))
    p.end()


def _print_bold_pdf(path, width):
    """A hand-written PDF: text filled and stroked `width` pt wide (mode 2),
    as the Bold text option makes it."""
    lines = [b"BT /F1 12 Tf 2 Tr %.3f w 1 j 30 %d Td (The quick brown fox jumps) Tj ET"
             % (width, 380 - 14 * i) for i in range(20)]
    content = b"\n".join(lines)
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 297.64 419.53] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objs) + 1, xref)
    with open(path, "wb") as f:
        f.write(out)


def _print_exif(orientation=None, xres=None, unit=2, big_endian=False):
    """A JPEG APP1 EXIF segment with Orientation and XResolution."""
    e = ">" if big_endian else "<"
    entries = []
    if orientation is not None:
        entries.append((0x0112, 3, 1, struct.pack(e + "HH", orientation, 0)))
    count = len(entries) + (2 if xres is not None else 0)
    data_at = 8 + 2 + 12 * count + 4
    extra = b""
    if xres is not None:
        entries.append((0x011A, 5, 1, struct.pack(e + "I", data_at)))
        entries.append((0x0128, 3, 1, struct.pack(e + "HH", unit, 0)))
        extra = struct.pack(e + "II", int(xres * 100), 100)
    entries.sort()
    tiff = (b"MM\0*" if big_endian else b"II*\0") + struct.pack(e + "IH", 8, count)
    tiff += b"".join(struct.pack(e + "HHI", t, k, c) + v for t, k, c, v in entries)
    body = b"Exif\0\0" + tiff + struct.pack(e + "I", 0) + extra
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def _print_jpeg(img, exif=b"", jfif=True):
    """`img` as JPEG bytes; without its JFIF header (where Qt writes 96 dpi)
    unless `jfif`, with `exif` after the SOI marker."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "JPG", 95)
    data = bytes(ba)
    if not jfif and data[2:4] == b"\xff\xe0":
        data = data[:2] + data[4 + struct.unpack(">H", data[4:6])[0]:]
    return data[:2] + exif + data[2:]


def _print_two_colours(w, h, dpi=None):
    """Left half red, right half blue."""
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QColor, QImage, QPainter
    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(QColor(255, 0, 0))
    p = QPainter(img)
    p.fillRect(QRect(w // 2, 0, w - w // 2, h), QColor(0, 0, 255))
    p.end()
    if dpi:
        img.setDotsPerMeterX(round(dpi / 0.0254))
        img.setDotsPerMeterY(round(dpi / 0.0254))
    return img


class _PrintFakeSubmit:
    """Takes jobs instead of CUPS."""

    def __init__(self, on_submit=None):
        self.jobs = []       # (queue, stream, title)
        self.cancelled = []
        self.on_submit = on_submit

    def submit(self, queue, path, title):
        with open(path, "rb") as f:
            self.jobs.append((queue, f.read(), title))
        if self.on_submit:
            self.on_submit()
        return 100 + len(self.jobs)

    def cancel(self, job_id):
        self.cancelled.append(job_id)


def _print_ink(img, step=2):
    """How dark a picture is: the sum of 255 - lightness of every `step`th
    pixel of every `step`th row."""
    return sum(255 - img.pixelColor(x, y).lightness()
               for y in range(0, img.height(), step) for x in range(0, img.width(), step))


def _print_unlike(big, small):
    """How unlike two pictures of a sheet are: `big` smoothly scaled to the
    size of `small`, the mean difference of their lightness (0..255)."""
    from PySide6.QtCore import Qt
    a = big.scaled(small.width(), small.height(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    n = total = 0
    for y in range(0, small.height(), 3):
        for x in range(0, small.width(), 3):
            total += abs(a.pixelColor(x, y).lightness() - small.pixelColor(x, y).lightness())
            n += 1
    return total / n


def _print_stream_dots(stream):
    """(job fields, pages, [_Dots]) of a decoded stream."""
    with tempfile.TemporaryDirectory() as tmp:
        job, pages, _ = decode(stream, pbm_dir=tmp)
        dots = []
        for i in range(len(pages)):
            with open(os.path.join(tmp, "page-%03d.pbm" % (i + 1)), "rb") as f:
                dots.append(_Dots(f.read()))
    return job, pages, dots


class PrintLayout(unittest.TestCase):
    """Page ranges, placement and sheet sizes (printlayout.py, no Qt)."""

    L = _printlayout()

    def test_page_ranges(self):
        parse = self.L.parse_page_ranges
        self.assertEqual(parse("", 4), [0, 1, 2, 3])
        self.assertEqual(parse("  All ", 3), [0, 1, 2])
        self.assertEqual(parse("1-3, 5", 6), [0, 1, 2, 4])
        self.assertEqual(parse("8-", 9), [7, 8])
        self.assertEqual(parse("-2", 9), [0, 1])
        self.assertEqual(parse("-", 3), [0, 1, 2])
        self.assertEqual(parse("2 – 4;1 1", 5), [0, 1, 2, 3])
        self.assertEqual(parse("3,2,3", 3), [1, 2])
        self.assertEqual(parse(",4", 4), [3])
        errors = {"x": "“x” is not a page or a range such as 2-5.",
                  "1-2-3": "“1-2-3” is not a page or a range such as 2-5.",
                  "0": "Pages are numbered from 1.",
                  "2-0": "Pages are numbered from 1.",
                  "4": "This document has 3 pages.",
                  "2-99999999999999999999": "This document has 3 pages.",
                  "3-1": "“3-1”: put the lower page number first.",
                  ",": "No pages chosen."}
        for text, msg in errors.items():
            with self.assertRaises(self.L.PageRangeError, msg=text) as e:
                parse(text, 3)
            self.assertEqual(str(e.exception), msg)
        with self.assertRaises(self.L.PageRangeError) as e:
            parse("2", 1)
        self.assertEqual(str(e.exception), "This document has 1 page.")

    def test_polish(self):
        # A page count after "ma" takes the accusative ("1 stronę"); Bold
        # text's and Scanned text's "Off" is Android's "Wyłączone", the
        # printer's own settings' "Wył."
        msgfmt = shutil.which("msgfmt")
        if not msgfmt:
            self.skipTest("msgfmt not installed")
        import gettext
        with tempfile.TemporaryDirectory() as tmp:
            mo = os.path.join(tmp, "pl.mo")
            subprocess.run([msgfmt, "--check", "-o", mo,
                            os.path.join(ROOT, "gui", "po", "pl.po")], check=True)
            with open(mo, "rb") as f:
                pl = gettext.GNUTranslations(f)
        self.assertEqual([pl.ngettext("This document has %d page.",
                                      "This document has %d pages.", n) % n
                          for n in (1, 3, 5, 22)],
                         ["Ten dokument ma 1 stronę.", "Ten dokument ma 3 strony.",
                          "Ten dokument ma 5 stron.", "Ten dokument ma 22 strony."])
        self.assertEqual(pl.pgettext("print option", "Off"), "Wyłączone")
        self.assertEqual(pl.gettext("Off"), "Wył.")

    def test_describe_and_order(self):
        self.assertEqual(self.L.describe_pages([0, 1, 2, 4, 6, 7]), "1–3, 5, 7–8")
        self.assertEqual(self.L.describe_pages([3]), "4")
        self.assertEqual(self.L.page_order([0, 2, 3], True), [3, 2, 0])
        self.assertEqual(self.L.page_order([0, 2, 3], False), [0, 2, 3])

    def test_placement(self):
        L = self.L
        A4, A6 = L.Paper.A4, L.Paper.A6
        hm = L.HARDWARE_MARGIN_PT
        self.assertAlmostEqual(hm, 4.62 * 72 / 25.4)

        def box(pl, w, h):
            return pl.matrix.map_rect(L.Rect(0, 0, w, h))
        # Auto, the sheet's size: edge to edge, nothing clipped
        pl = L.Placement.of(595.0, 842.0, A4, L.Scale.AUTO)
        self.assertEqual(pl.clip, L.Rect(0, 0, A4.width_pt, A4.height_pt))
        for a, b in zip(box(pl, 595.0, 842.0), pl.clip):
            self.assertAlmostEqual(a, b, places=6)
        # Fit: Letter on A4, centred inside the hardware margin
        pl = L.Placement.of(612, 792, A4, L.Scale.FIT)
        b = box(pl, 612, 792)
        self.assertEqual(pl.clip, L.Rect(hm, hm, A4.width_pt - hm, A4.height_pt - hm))
        self.assertAlmostEqual(b.left, hm)
        self.assertAlmostEqual(b.right, A4.width_pt - hm)
        self.assertAlmostEqual(b.center_y, A4.height_pt / 2)
        self.assertFalse(pl.rotated)
        # a landscape page turns: its top-left corner lands bottom-left
        pl = L.Placement.of(842, 595, A4, L.Scale.AUTO)
        self.assertTrue(pl.rotated)
        x, y = pl.matrix.map(0, 0)
        self.assertAlmostEqual(x, 0, places=4)
        self.assertAlmostEqual(y, A4.height_pt, places=4)
        x, y = pl.matrix.map(842, 0)  # top-right corner: top-left of the sheet
        self.assertAlmostEqual(x, 0, places=4)
        self.assertAlmostEqual(y, 0, places=4)
        self.assertFalse(L.Placement.of(842, 595, A4, L.Scale.FIT, L.Orientation.PORTRAIT).rotated)
        self.assertTrue(L.Placement.of(100, 200, A4, L.Scale.FIT, L.Orientation.LANDSCAPE).rotated)
        # Actual: its own size, centred; the margin counts but never below the hardware's
        pl = L.Placement.of(100, 50, A6, L.Scale.ACTUAL, L.Orientation.PORTRAIT, margin=1)
        b = box(pl, 100, 50)
        self.assertAlmostEqual(b.width, 100)
        self.assertAlmostEqual(b.center_x, A6.width_pt / 2)
        self.assertAlmostEqual(pl.clip.left, hm)
        # Fill covers the area inside the margin
        m = 20 * L.MM_PT
        pl = L.Placement.of(100, 100, A6, L.Scale.FILL, margin=m)
        b = box(pl, 100, 100)
        self.assertAlmostEqual(b.height, A6.height_pt - 2 * m)
        self.assertGreater(b.width, pl.clip.width)
        # fits(): an item at its own size inside the margin
        self.assertTrue(L.fits(200, 300, A6, hm, L.Orientation.AUTO))
        self.assertFalse(L.fits(300, 500, A6, hm, L.Orientation.AUTO))
        self.assertTrue(L.fits(380, 250, A6, hm, L.Orientation.AUTO))  # turned
        self.assertFalse(L.fits(380, 250, A6, hm, L.Orientation.PORTRAIT))

    def test_sheet_pixels_match_the_encoder(self):
        L = self.L
        self.assertEqual(L.sheet_pixels(L.Paper.A4, 600), (4961, 7016))
        self.assertEqual(L.sheet_pixels(L.Paper.A4, 1200), (9922, 7016))
        page = b"P5\n1 1\n255\n\xff"
        for paper in L.Paper:
            for xdpi in (600, 1200):
                r = subprocess.run([ENCODER, "-r", str(xdpi), "-s", "%.4fx%.4f" % (
                    paper.width_pt, paper.height_pt)], input=page, capture_output=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                m = re.search(rb"page 1: (\d+)x(\d+) (\S+)", r.stderr)
                self.assertEqual(L.sheet_pixels(paper, xdpi),
                                 (int(m.group(1)), int(m.group(2))), (paper, xdpi))
                self.assertEqual(L.sheet_geometry(paper.width_pt, paper.height_pt,
                                                  xdpi).paper, m.group(3).decode())
        with self.assertRaises(ValueError):
            L.sheet_geometry(842, 595, 1200)  # landscape sheets: 600 dpi only


class PrintDocuments(unittest.TestCase):
    """What a file is, text pages, photo dpi, PDFs (printdoc.py, offscreen Qt)."""

    @classmethod
    def setUpClass(cls):
        cls.qapp, cls.L, cls.D, cls.J = _print_modules()
        cls.tmp = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def path(self, name, data=None):
        p = os.path.join(self.tmp.name, name)
        if data is not None:
            with open(p, "wb" if isinstance(data, bytes) else "w") as f:
                f.write(data)
        return p

    def error(self, paths):
        with self.assertRaises(self.D.DocumentError) as e:
            self.D.load(paths)
        return str(e.exception)

    def test_text_decoding(self):
        D = self.D
        t = D.read_text(self.path("u.txt", "Zażółć\tx\r\nb\rc\x0cd\x07e\x1b\n".encode()))
        self.assertEqual((t.text, t.charset), ("Zażółć  x\nb\nc\x0cd" + "e\n", "UTF-8"))
        t = D.read_text(self.path("bom.txt", b"\xef\xbb\xbfab\tc"))
        self.assertEqual((t.text, t.charset), ("ab      c", "UTF-8"))
        t = D.read_text(self.path("le.txt", b"\xff\xfe" + "Łódź\n".encode("utf-16-le")))
        self.assertEqual((t.text, t.charset), ("Łódź\n", "UTF-16LE"))
        t = D.read_text(self.path("be.txt", b"\xfe\xff" + "x\ty".encode("utf-16-be")))
        self.assertEqual((t.text, t.charset), ("x       y", "UTF-16BE"))
        t = D.read_text(self.path("cp.txt", "café – ok".encode("cp1252")))
        self.assertEqual((t.text, t.charset), ("café – ok", "Windows-1252"))
        self.assertEqual(D.normalize_text("﻿1\t|\n1234567\t|\r\n\t\f\tx"),
                         "1       |\n1234567 |\n        \f        x")
        self.assertIsNone(D.read_text(self.path("nul.bin", b"abc\0def")))
        self.assertIsNone(D.read_text(self.path("ctl.bin", bytes(range(1, 9)) * 20)))
        doc = D.load([self.path("cp.txt"), self.path("u.txt")])
        self.assertEqual(doc.kind, "text")
        self.assertEqual(doc.note, "Only the first file is printed.\n"
                                   "Read as Windows-1252 text (it is not UTF-8).")
        big = self.path("big.txt", b"a" * ((5 << 20) + 1))
        self.assertEqual(self.error([big]), "Text files over 5 MB are not printed.")
        self.assertEqual(self.error([self.path("empty.txt", " \n\t\n")]), "The file is empty.")
        self.assertEqual(self.error([self.path("nul.bin")]),
                         "This is not a PDF, a photo or a text file.")
        self.assertEqual(self.error([self.path("p.html", "<p>x</p>")]),
                         "Web pages print from the browser's own Print menu.")
        self.assertIn("missing.txt", self.error([self.path("missing.txt")]))
        self.assertEqual(D.from_text("a\r\nb", "Note").text, "a\nb")
        with self.assertRaises(D.DocumentError):
            D.from_text(" \r\n", "Note")

    def test_text_pages(self):
        D, L = self.D, self.L
        A6 = L.Paper.A6
        st = D.TextStyle()

        def pages(text, style=st, paper=A6):
            return D.TextPages(text, "t.txt", paper, style).page_count
        self.assertEqual(pages("a\fb\fc"), 3)
        self.assertEqual(pages("a\fb\f"), 2)    # a final page break
        self.assertEqual(pages("a\fb\f\n"), 2)
        self.assertEqual(pages("\f"), 1)
        self.assertEqual(pages(""), 1)
        lines = "\n".join("line %d" % i for i in range(200))
        n10 = pages(lines)
        self.assertGreater(n10, 3)
        self.assertLess(pages(lines, D.TextStyle(size_pt=8)), n10)
        self.assertGreater(pages(lines, D.TextStyle(size_pt=16)), n10)
        self.assertLess(pages(lines, D.TextStyle(header=False)), n10 + 1)
        self.assertLess(pages(lines, paper=L.Paper.A4), n10)
        one_line = pages("x")
        self.assertGreater(pages("x" * 5000), one_line)          # wraps anywhere
        self.assertGreater(pages(("word " * 2000).strip()), one_line)
        with self.assertRaises(D.DocumentError) as e:
            D.TextPages("x", "t", A6, D.TextStyle(margin_pt=130))
        self.assertEqual(str(e.exception), "The margins leave no room for text on A6 paper.")
        # the header: file name, "Page N of M" and a rule above the text
        doc = D.from_text(lines, "notes.txt")
        sheet = {}
        for header in (True, False):
            styles = D.Styles(text=D.TextStyle(header=header))
            with doc.open(A6, styles) as src:
                img = D.render_sheet(src, 1, A6, 620, 874)
            sheet[header] = img
        mm = 620 / 105

        def ink(img, y0_mm, y1_mm):
            return sum(img.pixelColor(x, y).lightness() < 128
                       for y in range(int(y0_mm * mm), int(y1_mm * mm))
                       for x in range(0, 620, 2))
        # 15 mm margin; the header (8 pt) and its rule end at 18.7 mm, the
        # text starts 4 mm below
        self.assertGreater(ink(sheet[True], 15, 18), 20)
        self.assertEqual(ink(sheet[True], 19.2, 22.2), 0)
        self.assertGreater(ink(sheet[False], 19.2, 22.2), 20)
        # A line of 700 000 letters wraps onto pages full of lines (its
        # advance, 33.6 M layout units, wraps round in Qt's fixed point:
        # it was taken for one short line, the rest of it dropped).
        long_doc = D.from_text("a" * 700000, "long.txt")
        self.assertGreater(long_doc.page_count(A6, D.Styles()), 800)
        with long_doc.open(A6, D.Styles()) as src:
            layouts = []
            real = src.pages._layout
            with mock.patch.object(src.pages, "_layout",
                                   lambda para: layouts.append(len(para)) or real(para)):
                bands = list(D.sheet_bands(src, 5, A6, 620, 874, rows=40))
        self.assertEqual(layouts, [700000])  # laid out once for its 22 bands
        sheet6 = b"".join(bands)
        inked = [min(sheet6[y * 1860 + 450:(y + 1) * 1860 - 450]) < 128 for y in range(874)]
        lines = sum(1 for y in range(1, 874) if inked[y] and not inked[y - 1])
        self.assertGreater(lines, 20)  # the header, then a page of lines

    def test_image_dpi(self):
        D = self.D
        png = self.path("p.png")
        _print_two_colours(30, 20, dpi=200).save(png)
        self.assertAlmostEqual(D.image_dpi(png), 200, delta=0.01)
        jfif = self.path("j.jpg", _print_jpeg(_print_two_colours(30, 20, dpi=300)))
        self.assertEqual(D.image_dpi(jfif), 300)
        exif = self.path("e.jpg", _print_jpeg(_print_two_colours(30, 20), _print_exif(1, 150), jfif=False))
        self.assertEqual(D.image_dpi(exif), 150)
        cm = self.path("c.jpg", _print_jpeg(_print_two_colours(30, 20), _print_exif(1, 100, unit=3,
                                                                  big_endian=True), jfif=False))
        self.assertAlmostEqual(D.image_dpi(cm), 254)
        none = self.path("n.jpg", _print_jpeg(_print_two_colours(30, 20), jfif=False))
        self.assertEqual(D.image_dpi(none), 0)
        low = self.path("l.jpg", _print_jpeg(_print_two_colours(30, 20), _print_exif(1, 10), jfif=False))
        self.assertEqual(D.image_dpi(low), 0)  # implausible
        self.assertEqual(D.image_dpi(self.path("t.txt", "text")), 0)

    def test_photos(self):
        D, L = self.D, self.L
        turned = self.path("turned.jpg", _print_jpeg(_print_two_colours(300, 200), _print_exif(6, 72), jfif=False))
        flat = self.path("flat.jpg", _print_jpeg(_print_two_colours(200, 100), jfif=False))  # no dpi
        doc = D.load([turned])
        self.assertEqual((doc.kind, doc.name, doc.note), ("photos", "turned.jpg", ""))
        p = doc.photos[0]
        self.assertEqual((p.width, p.height, p.dpi), (200, 300, 72))  # EXIF 6: turned
        pdf = self.path("doc.pdf")
        _print_make_pdf(pdf, 1)
        doc = D.load([turned, self.path("t.txt", "text"), pdf, flat])
        self.assertEqual((doc.name, doc.note), ("2 photos", "2 items are not photos and will be skipped."))
        binary = self.path("data.bin", bytes(range(256)) * 4)
        self.assertEqual(self.error([binary, pdf]), "None of these is a photo.")
        self.assertEqual(self.error([binary]), "This is not a PDF, a photo or a text file.")
        # the photo is drawn the right way up: red on top
        with D.load([turned]).open(L.Paper.A6, D.Styles()) as src:
            img = D.render_preview(src, 0, L.Paper.A6, 100)
        self.assertGreater(img.pixelColor(50, 40).red(), 200)
        self.assertGreater(img.pixelColor(50, 100).blue(), 200)
        # Actual size: the dpi notes
        actual = D.Styles(photo=D.PhotoStyle(size=L.Scale.ACTUAL))
        self.assertEqual(D.load([flat]).remarks(L.Paper.A6, actual),
                         "The file does not say its resolution, so the photo is fitted to the page.")
        big = self.path("big.png")
        _print_two_colours(1200, 1800, dpi=100).save(big)
        self.assertEqual(D.load([big]).remarks(L.Paper.A6, actual),
                         "At 100 dpi the photo is 305 × 457 mm, larger than the printable "
                         "area: its edges are cut.")
        self.assertEqual(D.load([big]).remarks(L.Paper.A6, D.Styles()), "")
        self.assertEqual(D.load([big, flat, turned]).remarks(L.Paper.A6, actual),
                         "1 of the photos does not say its resolution and is fitted to the page.\n"
                         "1 of the photos is larger than the printable area at its own "
                         "resolution: the edges are cut.")
        # decoded smaller (the preview; big photos): still turned by its EXIF
        src = D.ImagesSource(D.load([turned]).photos, D.PhotoStyle(), max_side=60)
        img = src._load(0)
        self.assertEqual((img.width(), img.height(), src._scale_down), (50, 75, 4.0))
        self.assertGreater(img.pixelColor(25, 10).red(), 200)   # red on top
        self.assertGreater(img.pixelColor(25, 65).blue(), 200)
        # the bands for the encoder are RGB (not Qt's BGR words)
        upright = self.path("upright.png")
        _print_two_colours(60, 100).save(upright)
        with D.load([upright]).open(L.Paper.A6, D.Styles()) as src:
            band = list(D.sheet_bands(src, 0, L.Paper.A6, 124, 175, rows=60))[1]
        row = band[30 * 124 * 3:31 * 124 * 3]
        self.assertEqual((tuple(row[36 * 3:37 * 3]), tuple(row[88 * 3:89 * 3])),
                         ((255, 0, 0), (0, 0, 255)))

    def test_file_names(self):
        # A file name need not be UTF-8: Qt cannot open such a name (the
        # file is opened here), CUPS cannot take it as a title (its stray
        # bytes are shown as U+FFFD). A folder is said to be one.
        D, J, L = self.D, self.J, self.L
        folder = os.fsencode(self.path("names"))
        os.makedirs(folder, exist_ok=True)
        try:
            open(os.path.join(folder, b"r\xe9sum\xe9.txt"), "wb").close()
        except OSError:
            self.skipTest("the file system takes only UTF-8 names")
        made = {"txt": "hello\n".encode()}
        png = self.path("names.png")
        _print_two_colours(30, 20).save(png)
        with open(png, "rb") as f:
            made["png"] = f.read()
        if D.HAVE_PDF:
            pdf = self.path("names.pdf")
            _print_make_pdf(pdf, 2)
            with open(pdf, "rb") as f:
                made["pdf"] = f.read()
        kinds = {"txt": "text", "png": "photos", "pdf": "pdf"}
        for ext, data in made.items():
            raw = os.path.join(folder, b"r\xe9sum\xe9." + ext.encode())
            with open(raw, "wb") as f:
                f.write(data)
            doc = D.load([os.fsdecode(raw)])
            self.assertEqual((doc.kind, doc.name), (kinds[ext], "r\ufffdsum\ufffd." + ext))
            with doc.open(L.Paper.A6, D.Styles()) as src:
                img = D.render_preview(src, 0, L.Paper.A6, 240)
            self.assertLess(min(img.pixelColor(x, y).lightness() for x in range(240)
                                for y in range(0, 120)), 200, ext)  # drawn
            if ext == "pdf":
                self.assertEqual(doc.pages, 2)
        job = J.PrintJob(D.from_text("x", "t"), D.Styles(), J.PrintOptions(), "Q",
                         title="r\udce9sum\udce9.txt")
        self.assertEqual(job.title, "r?sum?.txt")
        self.assertEqual(self.error([os.fsdecode(folder)]), "“names” is a folder, not a file.")

    def test_pdfs_and_passwords(self):
        D, L = self.D, self.L
        if not D.HAVE_PDF:
            self.skipTest("QtPdf not installed")
        pdf = self.path("three.pdf")
        _print_make_pdf(pdf, 3)
        doc = D.load([pdf, self.path("t.txt", "x")])
        self.assertEqual((doc.kind, doc.name, doc.pages, doc.note),
                         ("pdf", "three.pdf", 3, "Only the first file is printed."))
        with open(pdf, "rb") as f:
            noext = self.path("scan0001", f.read())
        self.assertEqual(D.load([noext]).kind, "pdf")  # told by its content
        self.assertEqual(self.error([self.path("bad.pdf", b"%PDF-1.4 rubbish")]),
                         "The file is not a PDF, or it is damaged.")
        corpus = os.path.join(ROOT, "android", "app", "src", "test", "resources", "pdf")
        locked = os.path.join(corpus, "q_r4_aes128_meta.pdf")
        with self.assertRaises(D.PasswordNeeded) as e:
            D.load([locked])
        lk = e.exception.locked
        self.assertEqual(lk.name, "q_r4_aes128_meta.pdf")
        self.assertEqual(str(e.exception), "“q_r4_aes128_meta.pdf” is protected by a password.")
        for wrong in ("", "user-r"):
            with self.assertRaises(D.WrongPassword) as e:
                D.unlock(lk, wrong)
            self.assertEqual(str(e.exception), "Wrong password.")
        doc = D.unlock(lk, "user-r4")
        self.assertEqual((doc.pages, doc.password), (3, "user-r4"))
        with doc.open(L.Paper.A4, D.Styles()) as src:
            img = D.render_preview(src, 0, L.Paper.A4, 120)
        self.assertLess(min(img.pixelColor(x, y).lightness() for x in range(0, 120, 3)
                            for y in range(0, 170, 3)), 128)  # it has content
        self.assertEqual(D.load([os.path.join(corpus, "q_r6_owner_only.pdf")]).pages, 3)
        # pypdf stores R6 passwords SASLprep'd (NFKC): "ﬁle pass" -> "file pass"
        sasl = os.path.join(corpus, "p_r6_saslprep.pdf")
        with self.assertRaises(D.PasswordNeeded) as e:
            D.load([sasl])
        self.assertGreater(D.unlock(e.exception.locked, "ﬁle pass").pages, 0)

    def test_pdf_placement_on_the_sheet(self):
        D, L = self.D, self.L
        if not D.HAVE_PDF:
            self.skipTest("QtPdf not installed")
        A6 = L.Paper.A6
        portrait = self.path("portrait.pdf")
        _print_make_pdf(portrait, 1)
        land = self.path("land.pdf")
        _print_make_pdf(land, 1, landscape=True)
        w, h = 620, 874  # A6 at 150 dpi
        mm = w / 105.0

        def red(img, x_mm, y_mm):
            c = img.pixelColor(int(x_mm * mm), int(y_mm * mm))
            return c.red() > 200 and c.green() < 80

        def dark(img, x_mm, y_mm):
            return img.pixelColor(int(x_mm * mm), int(y_mm * mm)).lightness() < 100
        with D.load([portrait]).open(A6, D.Styles()) as src:
            img = D.render_sheet(src, 0, A6, w, h)
        self.assertTrue(red(img, 16, 16))                  # edge to edge: Auto, same size
        self.assertTrue(dark(img, 50, 27.5))               # the first bar
        # Fit: scaled into the margins, still the top-left mark near the corner
        with D.load([portrait]).open(A6, D.Styles(pdf_scale=L.Scale.FIT)) as src:
            img = D.render_sheet(src, 0, A6, w, h)
        self.assertTrue(red(img, 19, 21))   # scale 0.912, 6.5 mm from the top
        self.assertFalse(red(img, 16, 16))
        self.assertFalse(dark(img, 2, 2))
        # a landscape page is turned: its top-left mark lands at the bottom-left
        with D.load([land]).open(A6, D.Styles()) as src:
            img = D.render_sheet(src, 0, A6, w, h)
            self.assertTrue(red(img, 16, 148 - 16))
            self.assertFalse(red(img, 16, 16))
            # 1200 x 600: the same page drawn twice as wide
            wide = D.render_sheet(src, 0, A6, 2 * w, h)
        self.assertTrue(red(wide.scaled(w, h), 16, 148 - 16))
        with D.load([land]).open(A6, D.Styles(pdf_orientation=L.Orientation.PORTRAIT)) as src:
            img = D.render_sheet(src, 0, A6, w, h)
        self.assertFalse(red(img, 16, 148 - 16))
        # Actual size of a big page: only its middle shows, within the
        # margins; rendered only there (QtPdf's clip), as a whole render shows it
        for landscape in (False, True):
            big = self.path("big%d.pdf" % landscape)
            _print_make_pdf(big, 1, size_mm=(420, 594), landscape=landscape, centre=True)
            styles = D.Styles(pdf_scale=L.Scale.ACTUAL)
            with D.load([big]).open(A6, styles) as src:
                img = D.render_sheet(src, 0, A6, w, h)
                with mock.patch.object(D, "_WHOLE_PAGE_LIMIT", 1e9):
                    whole = D.render_sheet(src, 0, A6, w, h)
            self.assertFalse(red(img, 16, 16))
            self.assertFalse(dark(img, 2, 70))
            self.assertTrue(dark(img, 52.5, 70))       # the square at the centre
            if landscape:   # turned: the red bar to the right of the square
                self.assertTrue(red(img, 62, 74))
            else:           # the red bar below it
                self.assertTrue(red(img, 52.5, 84))
            differ = sum(img.pixel(x, y) != whole.pixel(x, y)
                         for y in range(0, h, 2) for x in range(0, w, 2))
            self.assertLess(differ, w * h / 4 * 0.01, landscape)

    def test_bold_preview_is_supersampled(self):
        # pdfium draws strokes thinner than a pixel 1 px wide: at preview
        # size a 0.4 pt and a 0.66 pt outline look alike and far too bold.
        D, L = self.D, self.L
        if not D.HAVE_PDF:
            self.skipTest("QtPdf not installed")
        A6 = L.Paper.A6

        def ink(width, ss):
            path = self.path("bold-%s.pdf" % width)
            _print_bold_pdf(path, width)
            with D.load([path]).open(A6, D.Styles()) as src:
                img = D.render_preview(src, 0, A6, 240, ss)
            return sum(255 - img.pixelColor(x, y).lightness()
                       for y in range(img.height()) for x in range(img.width()))
        thin1, wide1 = ink(0.4, 1), ink(0.66, 1)
        thin8, wide8 = ink(0.4, 8), ink(0.66, 8)
        self.assertLess(abs(thin1 - wide1), 0.05 * wide1)   # both clamped to a pixel
        self.assertGreater(wide8, thin8 * 1.1)              # told apart when supersampled
        self.assertLess(thin8, thin1 * 0.8)


class PrintEncoder(unittest.TestCase):
    """ricoh-sp1xx-encode: install target and preview mode (-G, -P)."""

    def test_install_and_uninstall(self):
        with tempfile.TemporaryDirectory() as dest:
            r = subprocess.run(["make", "-s", "-C", ROOT, "install", "DESTDIR=" + dest,
                                "INSTALL_STRIP="], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            enc = os.path.join(dest, "usr", "bin", "ricoh-sp1xx-encode")
            self.assertTrue(os.access(enc, os.X_OK))
            g = subprocess.run([enc, "-G"], input=b"P5\n2 1\n255\n\x10\xf0",
                               capture_output=True)
            self.assertEqual(g.stdout, b"P5\n2 1\n255\n\x10\xf0")
            r = subprocess.run(["make", "-s", "-C", ROOT, "uninstall", "DESTDIR=" + dest],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            self.assertFalse(os.path.exists(enc))

    def test_preview_prints_like_scanned_text(self):
        # The grey of -G, printed with Scanned text off, gives exactly the
        # dots of the page printed with Scanned text: it is the grey the
        # print pipeline halftones.
        p = _Page(*A6, bg=232, grain=6)
        p.text(150, 300, 2300, 900, 140)
        p.text(150, 1700, 2300, 2100, 200, scale=4)
        p.rect(300, 1200, 2000, 1500, 60)
        for data in (p.ppm(), p.pgm()):
            for level in SCAN_LEVELS:
                grey = run_encoder(data, "-G", "-S", level)
                self.assertTrue(grey.startswith(b"P5\n%d %d\n255\n" % A6))
                self.assertEqual(_no_stamp(run_encoder(grey, "-s", A6_PT, "-S", "Off")),
                                 _no_stamp(run_encoder(data, "-s", A6_PT, "-S", level)),
                                 level)
        # at 1200 x 600 dpi too
        wide = _Page(2 * A6[0], A6[1], bg=230, grain=5)
        wide.text(300, 300, 4600, 700, 150, scale=8)
        data = wide.pgm()
        grey = run_encoder(data, "-G", "-r", "1200", "-S", "Bold")
        self.assertEqual(_no_stamp(run_encoder(grey, "-r", "1200", "-s", A6_PT)),
                         _no_stamp(run_encoder(data, "-r", "1200", "-s", A6_PT, "-S", "Bold")))

    def test_preview_grey_and_box_filter(self):
        import random
        rnd = random.Random(3)
        w, h = 301, 203
        rgb = bytes(rnd.randrange(256) for _ in range(w * h * 3))
        data = b"P6\n%d %d\n255\n" % (w, h) + rgb
        grey = bytes((74 * rgb[i] + 155 * rgb[i + 1] + 27 * rgb[i + 2]) >> 8
                     for i in range(0, len(rgb), 3))
        self.assertEqual(run_encoder(data, "-G"), b"P5\n%d %d\n255\n" % (w, h) + grey)
        ow, oh = 37, 25
        small = bytearray()
        for oy in range(oh):
            y0, y1 = oy * h // oh, (oy + 1) * h // oh
            for ox in range(ow):
                x0, x1 = ox * w // ow, (ox + 1) * w // ow
                s = sum(grey[y * w + x] for y in range(y0, y1) for x in range(x0, x1))
                n = (x1 - x0) * (y1 - y0)
                small.append((s + n // 2) // n)
        out = run_encoder(data + data, "-G", "-P", "%dx%d" % (ow, oh))
        page = b"P5\n%d %d\n255\n" % (ow, oh) + bytes(small)
        self.assertEqual(out, page + page)  # one per page
        # a page smaller than the preview: pixels repeat
        self.assertEqual(run_encoder(b"P5\n1 1\n255\n\x80", "-G", "-P", "2x2"),
                         b"P5\n2 2\n255\n\x80\x80\x80\x80")
        # 1-bit pages: black and white, never processed (as when printing)
        bits = pbm(16, 2, lambda x, y: x < 4)
        self.assertEqual(run_encoder(bits, "-G", "-S", "Bolder"),
                         b"P5\n16 2\n255\n" + (b"\0" * 4 + b"\xff" * 12) * 2)
        for bad in ([b"P6\n4 4\n255\nxx", "-G"], [b"", "-G"], [b"P5\n1 1\n255\n\0", "-G", "-P", "0x3"]):
            r = subprocess.run([ENCODER, *bad[1:]], input=bad[0], capture_output=True)
            self.assertNotEqual(r.returncode, 0, bad)

    def test_rgb_pages_print_as_the_filters_rgb_rasters(self):
        # The app sends RGB like Android's RGB24 strips; the encoder's P6
        # path and the CUPS filter's RGB rasters share render_page.
        if not os.access(FILTER, os.X_OK):
            self.skipTest("no filter built")
        w, h = A6
        p = _Page(w, h, bg=240, grain=4)
        p.text(150, 300, 2300, 900, 120)
        p.rect(300, 1200, 2000, 1500, 90)
        rgb = p.ppm().split(b"\n", 3)[3]
        ppd = os.path.join(ROOT, "ppd", "out", "Ricoh-SP_112SU.ppd")
        with tempfile.TemporaryDirectory() as tmp:
            ras = os.path.join(tmp, "page.ras")
            with open(ras, "wb") as f:
                f.write(cups_raster(w, h, "RGB", rgb))
            for opts, args in (("", []), ("RicohScanText=Bold RicohHalftone=Text",
                                          ["-S", "Bold", "-h", "Text"])):
                env = dict(os.environ, PPD=ppd)
                env.pop("CONTENT_TYPE", None)
                r = subprocess.run([FILTER, "1", "user", "title", "1", opts, ras],
                                   capture_output=True, env=env)
                self.assertEqual(r.returncode, 0, r.stderr)
                filt = decode(r.stdout)[1]
                ours = decode(run_encoder(p.ppm(), "-s", A6_PT, *args))[1]
                self.assertEqual([pg["chunks"] for pg in ours],
                                 [pg["chunks"] for pg in filt], opts)


class PrintJobs(unittest.TestCase):
    """Documents printed through printjob.PrintJob with a fake CUPS: the
    captured streams decode to the right pages, sizes and dots."""

    @classmethod
    def setUpClass(cls):
        cls.qapp, cls.L, cls.D, cls.J = _print_modules()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.pdf = os.path.join(cls.tmp.name, "four.pdf")
        cls.grey = os.path.join(cls.tmp.name, "grey.pdf")
        if cls.D.HAVE_PDF:
            _print_make_pdf(cls.pdf, 4)
            _print_make_pdf(cls.grey, 1, grey_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": ENCODER})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def need_pdf(self):
        if not self.D.HAVE_PDF:
            self.skipTest("QtPdf not installed")

    def print_doc(self, doc, styles=None, pages=None, submit=None, progress=None, **opts):
        opts.setdefault("paper", self.L.Paper.A6)
        fake = submit or _PrintFakeSubmit()
        job = self.J.PrintJob(doc, styles or self.D.Styles(), self.J.PrintOptions(**opts),
                              "Ricoh_SP_112SU", pages=pages, submitter=fake)
        result = job.run(progress)
        return job, result, fake

    def stream(self, doc, **kw):
        job, result, fake = self.print_doc(doc, **kw)
        self.assertEqual(result.status, "queued", result.message)
        self.assertEqual(len(fake.jobs), 1)
        queue, data, title = fake.jobs[0]
        self.assertEqual((queue, title), ("Ricoh_SP_112SU", doc.name))
        return result, _print_stream_dots(data)

    def test_pdf_pages_order_and_options(self):
        self.need_pdf()
        D, L = self.D, self.L
        doc = D.load([self.pdf])
        seen = []
        result, (job, pages, dots) = self.stream(doc, progress=seen.append)
        self.assertEqual(result.message, "Sent to CUPS as job 101 (4 pages).")
        self.assertEqual([(p.phase, p.page, p.pages) for p in seen],
                         [("render", i, 4) for i in range(1, 5)] + [("send", 0, 0)])
        self.assertEqual(seen[0].text, "Preparing page 1 of 4…")
        self.assertEqual(seen[-1].text, "Sending to CUPS…")
        self.assertEqual(job["FILENAME"], "four.pdf")
        self.assertEqual(job["USERNAME"], self.J._user())
        self.assertEqual(len(pages), 4)
        for p in pages:
            f = p["fields"]
            self.assertEqual((f["PAPER"], f["PAPERWIDTH"], f["PAPERLENGTH"], f["RESOLUTION"],
                              f["MEDIATYPE"], f["COPIES"]),
                             ("A6", "2480", "3496", "600", "PLAINRECYCLE", "1"))
        counts = [d.count(0, 0, d.w, d.h) for d in dots]
        self.assertEqual(counts, sorted(counts))  # page i has i bars
        bar = 60 / 25.4 * 600 * 5 / 25.4 * 600  # a black bar, all dots
        for a, b in zip(counts, counts[1:]):
            self.assertAlmostEqual(b - a, bar, delta=0.03 * bar)
        # range and last page first: 2-4 backwards
        _, (_, pages, dots) = self.stream(doc, pages=[3, 2, 1])
        self.assertEqual([d.count(0, 0, d.w, d.h) for d in dots], counts[:0:-1])
        # copies collated, toner save, paper type
        _, (_, pages, dots) = self.stream(doc, pages=[0, 1], copies=2, toner_save=True,
                                          media_type="Thick")
        saved = [d.count(0, 0, d.w, d.h) for d in dots]
        self.assertEqual(len(pages), 4)
        self.assertEqual(saved[:2], saved[2:])
        self.assertTrue(all(p["fields"]["MEDIATYPE"] == "CARDSTOCK" for p in pages))
        self.assertLess(saved[0], counts[0] * 0.75)
        _, (_, pages, dots) = self.stream(doc, pages=[0, 1], copies=2, collate=False)
        self.assertEqual([p["fields"]["COPIES"] for p in pages], ["2", "2"])
        # 1200 x 600 dpi: twice as many columns, about twice the dots
        _, (_, pages, dots) = self.stream(doc, pages=[3], xdpi=1200)
        f = pages[0]["fields"]
        self.assertEqual((f["PAPERWIDTH"], f["PAPERLENGTH"], f["RESOLUTION"]),
                         ("4961", "3496", "1200"))
        self.assertAlmostEqual(dots[0].count(0, 0, dots[0].w, dots[0].h) / counts[3], 2,
                               delta=0.1)

    def test_scanned_text_reaches_the_stream(self):
        self.need_pdf()
        doc = self.D.load([self.grey])
        _, (_, _, off) = self.stream(doc)
        _, (_, _, bold) = self.stream(doc, scan_text="Bold")
        n_off, n_bold = (d[0].count(0, 0, d[0].w, d[0].h) for d in (off, bold))
        self.assertGreater(n_bold, n_off * 1.3)  # faded text printed solid
        # the preview shows it: encoder preview mode, darker than the plain one
        J, L = self.J, self.L
        p0 = J.prepare(doc, L.Paper.A6, self.D.Styles(), scan_level=0)
        p2 = J.prepare(doc, L.Paper.A6, self.D.Styles(), scan_level=2)
        self.assertEqual((p2.preview.width(), p2.preview.height()), (480, 677))
        self.assertEqual(p2.preview_note, "")

        def ink(img):
            return sum(255 - img.pixelColor(x, y).lightness()
                       for y in range(0, img.height(), 2) for x in range(0, img.width(), 2))
        self.assertGreater(ink(p2.preview), ink(p0.preview) * 1.2)
        with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": "/nonexistent/encoder"}):
            p = J.prepare(doc, L.Paper.A6, self.D.Styles(), scan_level=2)
        self.assertEqual(p.preview_note, "Preview without Scanned text")
        self.assertEqual(J.preview_label(p), "Preview\nPreview without Scanned text")

    def test_bold_text(self):
        self.need_pdf()
        try:
            from ricoh_monitor import pdfbold  # noqa: F401 - the PDF rewrite
        except ImportError:
            self.skipTest("pdfbold not available")
        D, J, L = self.D, self.J, self.L
        A6 = L.Paper.A6
        doc = D.load([self.grey])
        _, (_, _, off) = self.stream(doc)
        bold = D.Styles(pdf_bold=3)
        _, (_, _, thick) = self.stream(doc, styles=bold)
        n_off, n_bold = (d[0].count(0, 0, d[0].w, d[0].h) for d in (off, thick))
        self.assertGreater(n_bold, n_off * 1.2)
        self.assertEqual((doc.remarks(A6, bold), doc.no_text_to_bold(bold)), ("", False))
        work = doc.work_dir()
        self.assertTrue(os.path.exists(os.path.join(work, "bold-3.pdf")))
        doc.close()
        self.assertFalse(os.path.exists(work))
        # no text at all (bars): the original prints, and the notes say why
        bars = D.load([self.pdf])
        p = J.prepare(bars, A6, D.Styles(pdf_bold=2))
        self.assertEqual(p.remarks, "This PDF has no text to make bold (scanned pages are "
                                    "pictures, and some PDFs draw their letters as shapes). "
                                    "Try Scanned text in Printer settings for scanned pages.")
        self.assertTrue(bars.no_text_to_bold(D.Styles(pdf_bold=2)))
        _, (_, _, plain) = self.stream(bars, pages=[0])
        _, (_, _, same) = self.stream(bars, pages=[0], styles=D.Styles(pdf_bold=2))
        self.assertEqual(plain[0].bits, same[0].bits)
        bars.close()

    def test_photo_and_text(self):
        D, L = self.D, self.L
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QColor, QImage, QPainter
        # a 1-inch black square at 300 dpi, Actual size: 600 x 600 printer dots
        img = QImage(600, 450, QImage.Format_RGB32)
        img.fill(QColor(255, 255, 255))
        p = QPainter(img)
        p.fillRect(QRect(150, 75, 300, 300), QColor(0, 0, 0))
        p.end()
        img.setDotsPerMeterX(round(300 / 0.0254))
        img.setDotsPerMeterY(round(300 / 0.0254))
        path = os.path.join(self.tmp.name, "square.png")
        img.save(path)
        doc = D.load([path])
        actual = D.Styles(photo=D.PhotoStyle(size=L.Scale.ACTUAL))
        _, (_, pages, dots) = self.stream(doc, styles=actual)
        d = dots[0]
        self.assertAlmostEqual(d.count(0, 0, d.w, d.h), 600 * 600, delta=0.02 * 600 * 600)
        cx, cy = d.w // 2, d.h // 2
        self.assertGreater(d.count(cx - 250, cy - 250, cx + 250, cy + 250), 0.99 * 500 * 500)
        # Fit: as large as the printable area (turned: the photo is landscape)
        _, (_, _, dots) = self.stream(doc)
        self.assertGreater(dots[0].count(0, 0, d.w, d.h), 4 * 600 * 600)
        # text: header and lines, a page per form feed
        text = D.from_text("first page\n" + "line\n" * 10 + "\fsecond page", "notes")
        _, (_, pages, dots) = self.stream(text, pages=[1, 0])
        self.assertEqual(len(pages), 2)
        n = [x.count(0, 0, x.w, x.h) for x in dots]
        self.assertGreater(n[1], n[0] * 2)  # page 1 (11 lines) printed second
        self.assertGreater(n[0], 1000)

    def test_cancel(self):
        self.need_pdf()
        doc = self.D.load([self.pdf])
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        saved = tempfile.tempdir
        tempfile.tempdir = work.name  # where the job's stream is made
        self.addCleanup(setattr, tempfile, "tempdir", saved)
        jobs = []

        def stop_on_page_2(p):
            if p.phase == "render" and p.page == 2:
                jobs[0].cancel()
        fake = _PrintFakeSubmit()
        job = self.J.PrintJob(doc, self.D.Styles(), self.J.PrintOptions(paper=self.L.Paper.A6),
                              "Q", submitter=fake)
        jobs.append(job)
        r = job.run(stop_on_page_2)
        self.assertEqual((r.status, r.message, r.job_id), ("cancelled", "Cancelled.", None))
        self.assertEqual(fake.jobs, [])
        self.assertFalse(job.cancel())  # nothing left to stop
        # cancelled while CUPS takes it: the queued job is cancelled
        late = _PrintFakeSubmit(on_submit=lambda: job2.cancel())
        job2 = self.J.PrintJob(doc, self.D.Styles(), self.J.PrintOptions(paper=self.L.Paper.A6),
                               "Q", pages=[0], submitter=late)
        r = job2.run()
        self.assertEqual((r.status, r.job_id, late.cancelled), ("cancelled", 101, [101]))
        self.assertEqual(os.listdir(work.name), [])  # no stream left behind

    def test_checked_and_cancelled_late(self):
        self.need_pdf()
        doc = self.D.load([self.pdf])
        # asked right before CUPS: a scan started there meanwhile
        asked = []

        def check():
            asked.append(True)
            return "Wait until the scan has finished."
        fake = _PrintFakeSubmit()
        job = self.J.PrintJob(doc, self.D.Styles(), self.J.PrintOptions(paper=self.L.Paper.A6),
                              "Q", pages=[0], submitter=fake, check=check)
        r = job.run()
        self.assertEqual((r.status, r.job_id, r.message, asked, fake.jobs),
                         ("failed", None, "Printing failed: Wait until the scan has finished.",
                          [True], []))
        _, r, fake = self.print_doc(doc, pages=[0])
        self.assertEqual(r.status, "queued")
        # cancelled while CUPS took it, and CUPS refused to cancel it: it is
        # queued (and can be cancelled again), the message says both
        jobs = []

        class Refusing(_PrintFakeSubmit):
            def cancel(self, job_id):
                raise self.J.SubmitError("The job could not be cancelled: server busy")
        Refusing.J = self.J
        late = Refusing(on_submit=lambda: jobs[0].cancel())
        jobs.append(self.J.PrintJob(doc, self.D.Styles(), self.J.PrintOptions(paper=self.L.Paper.A6),
                                    "Q", pages=[0], submitter=late))
        r = jobs[0].run()
        self.assertEqual((r.status, r.job_id, r.error),
                         ("queued", 101, "The job could not be cancelled: server busy"))
        self.assertEqual(r.message, "Sent to CUPS as job 101 (1 page). The job could not be "
                                    "cancelled: server busy")

    def test_queued_job_can_be_cancelled(self):
        self.need_pdf()
        doc = self.D.load([self.pdf])
        fake = _PrintFakeSubmit()
        job = self.J.PrintJob(doc, self.D.Styles(), self.J.PrintOptions(paper=self.L.Paper.A6),
                              "Q", pages=[0], submitter=fake)
        self.assertEqual(job.run().job_id, 101)
        self.assertTrue(job.cancel())
        self.assertEqual(fake.cancelled, [101])

    def test_encoder_errors(self):
        self.need_pdf()
        doc = self.D.load([self.pdf])
        fail = os.path.join(self.tmp.name, "failing-encoder")
        with open(fail, "w") as f:
            f.write("#!/bin/sh\ncat >/dev/null\necho 'page 1: fine' >&2\n"
                    "echo 'ERROR: Out of memory for Scanned text on a 1x1 page: print "
                    "with RicohScanText=Off.' >&2\nexit 1\n")
        os.chmod(fail, 0o755)
        with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": fail}):
            _, r, fake = self.print_doc(doc, pages=[0], scan_text="Bold")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.message, "Printing failed: The print stream could not be made: "
                                    "Not enough memory to print this page with Scanned text: "
                                    "try it off.")
        self.assertEqual(fake.jobs, [])
        with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": "/nonexistent/encoder"}):
            _, r, _ = self.print_doc(doc, pages=[0])
        self.assertEqual(r.message, "Printing failed: The ricoh-sp1xx-encode tool is not installed.")

    def test_encoder_path(self):
        J = self.J
        with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": "/x/enc"}):
            self.assertEqual(J.encoder_path(), "/x/enc")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RICOH_SP1XX_ENCODE", None)
            self.assertEqual(J.encoder_path(), os.path.abspath(ENCODER))
            with mock.patch.object(J.os, "access", return_value=False), \
                    mock.patch.object(J.shutil, "which", return_value=None):
                self.assertRaises(J.EncoderMissing, J.encoder_path)
        args = J.encoder_args(J.PrintOptions(copies=3, xdpi=1200, toner_save=True,
                                             collate=False, scan_text="Bolder",
                                             halftone="Text", media_type="Thin"), "T", "u")
        self.assertEqual(args, ["-r", "1200", "-s", "595.2756x841.8898", "-m", "Thin",
                                "-h", "Text", "-S", "Bolder", "-n", "3", "-U", "u",
                                "-T", "T", "-t", "-u"])

    def test_cups_submission(self):
        J = self.J
        cupsq = sys.modules["ricoh_monitor.cupsq"]
        calls = []

        class Conn:
            def printFile(self, *a):  # noqa: N802 - pycups naming
                calls.append(("printFile",) + a)
                return 77

            def cancelJob(self, job):  # noqa: N802
                calls.append(("cancelJob", job))
        fake_cups = types.SimpleNamespace(Connection=Conn, IPPError=type("IPPError", (Exception,), {}))
        with mock.patch.object(cupsq, "cups", fake_cups):
            s = J.CupsSubmitter()
            self.assertEqual(s.submit("Q", "/tmp/x.prn", "Doc"), 77)
            s.cancel(77)
            s.submit("Q", "/tmp/x.prn", "r\udce9sum\udce9.txt")  # not UTF-8
        # one copy said explicitly (the stream has the copies; a default of
        # the queue would make the backend send it again)
        self.assertEqual(calls, [("printFile", "Q", "/tmp/x.prn", "Doc",
                                  {"raw": "true", "copies": "1"}),
                                 ("cancelJob", 77),
                                 ("printFile", "Q", "/tmp/x.prn", "r?sum?.txt",
                                  {"raw": "true", "copies": "1"})])
        # without pycups: lp -o raw (-n 1 over the user's lpoptions) and
        # cancel (fakes on PATH); lp's answer read in English, whatever the
        # user's language (this lp answers in German unless LC_ALL=C)
        with tempfile.TemporaryDirectory() as bin_dir:
            log = os.path.join(bin_dir, "log")
            with open(os.path.join(bin_dir, "lp"), "w") as f:
                f.write('#!/bin/sh\necho "lp $*" >> "%s"\n'
                        'if [ -e "%s/mute" ]; then exit 0; fi\n'
                        'if [ "$LC_ALL" = C ]; then echo "request id is Ricoh-SP-112-42 (1 file(s))"\n'
                        'else echo "Anfrage-ID ist Ricoh-SP-112-42 (1 Datei(en))"; fi\n'
                        % (log, bin_dir))
            with open(os.path.join(bin_dir, "cancel"), "w") as f:
                f.write('#!/bin/sh\necho "cancel $*" >> "%s"\n' % log)
            for name in ("lp", "cancel"):
                os.chmod(os.path.join(bin_dir, name), 0o755)
            with mock.patch.object(cupsq, "cups", None), \
                    mock.patch.dict(os.environ, {"PATH": bin_dir + os.pathsep + os.environ["PATH"],
                                                 "LC_ALL": "de_DE.UTF-8", "LANG": "de_DE.UTF-8"}):
                s = J.CupsSubmitter()
                self.assertEqual(s.submit("Q", "/tmp/x.prn", "Doc"), 42)
                s.cancel(42)
                # no job number in its answer: an error, not job 0
                open(os.path.join(bin_dir, "mute"), "w").close()
                with self.assertRaises(J.SubmitError) as e:
                    s.submit("Q", "/tmp/x.prn", "Doc")
                self.assertEqual(str(e.exception), "CUPS did not take the job: lp did not say "
                                                   "the job's number: ?")
            with open(log) as f:
                self.assertEqual(f.read().splitlines(),
                                 ["lp -d Q -t Doc -n 1 -o raw /tmp/x.prn", "cancel 42",
                                  "lp -d Q -t Doc -n 1 -o raw /tmp/x.prn"])
        failing = types.SimpleNamespace(Connection=lambda: (_ for _ in ()).throw(RuntimeError("cupsd down")),
                                        IPPError=type("IPPError", (Exception,), {}))
        with mock.patch.object(cupsq, "cups", failing):
            with self.assertRaises(J.SubmitError) as e:
                J.CupsSubmitter().submit("Q", "/tmp/x.prn", "Doc")
        self.assertEqual(str(e.exception), "CUPS did not take the job: cupsd down")

    def test_large_preview(self):
        # The preview window's picture: the sheet at 300 dpi, drawn as the
        # preview is, with the same settings (printjob.make_large).
        D, J, L = self.D, self.J, self.L
        A4, A6 = L.Paper.A4, L.Paper.A6
        self.assertEqual(J.LARGE_DPI, 300)
        self.assertEqual(J.large_size(A4), (2480, 3507))  # height rounded as the preview's
        self.assertEqual(J.large_size(A6), (1240, 1748))
        # Bold PDFs are drawn as finely as they print: the 480-pixel preview
        # as before (8x), the large picture 2x, a 600-dpi one as it is.
        for paper in L.Paper:
            w = J.large_size(paper)[0]
            self.assertEqual(J.bold_supersample(paper, D.PREVIEW_PX), 8, paper)
            self.assertEqual(J.bold_supersample(paper, w), 2, paper)
            self.assertEqual(J.bold_supersample(paper, L.sheet_pixels(paper, 600)[0]), 1, paper)
            self.assertEqual(J.bold_supersample(paper, 2 * w + 2), 1, paper)
            self.assertEqual(J.bold_supersample(paper, 100), 8, paper)  # at most
        # Text: the same page as the preview, larger.
        text = D.from_text("first page\n" + "line\n" * 10 + "\fsecond page", "notes")
        big, note = J.make_large(text, A4, D.Styles(), 0)
        small, _ = J.make_preview(text, A4, D.Styles(), 0)
        self.assertEqual((big.width(), big.height(), note), (2480, 3507, ""))
        self.assertLess(_print_unlike(big, small), 4)
        with self.assertRaises(D.Cancelled):
            J.make_large(text, A4, D.Styles(), 0, stop=lambda: True)
        # Photos: decoded at the print's size, not the preview's.
        png = os.path.join(self.tmp.name, "large.png")
        _print_two_colours(60, 40).save(png)
        photo = D.load([png])
        with mock.patch.object(photo, "open", wraps=photo.open) as opened:
            img, _ = J.make_large(photo, A6, D.Styles(), 0)
            J.make_preview(photo, A6, D.Styles(), 0)
        self.assertEqual((img.width(), img.height()), (1240, 1748))
        self.assertEqual([c.args[2] for c in opened.call_args_list],
                         [D.PRINT_IMAGE_SIDE, D.PREVIEW_IMAGE_SIDE])
        self.assertLess(_print_unlike(img, J.make_preview(photo, A6, D.Styles(), 0)[0]), 4)
        if not D.HAVE_PDF:
            return
        # A PDF page, Auto-fitted on A4 as in the preview.
        doc = D.load([self.pdf])
        big, note = J.make_large(doc, A4, D.Styles(), 2)
        small, _ = J.make_preview(doc, A4, D.Styles(), 2)
        self.assertEqual((big.width(), big.height(), note), (2480, 3507, ""))
        self.assertLess(_print_unlike(big, small), 4)
        self.assertGreater(_print_unlike(J.make_large(doc, A4, D.Styles(), 0)[0], small), 6)
        # Bold text: supersampled 2x (the preview 8x); the bold copy is not
        # what is tested here, so the original is drawn.
        with mock.patch.object(doc, "_bold", return_value=None), \
                mock.patch.object(J, "render_preview", wraps=J.render_preview) as drawn:
            J.make_large(doc, A6, D.Styles(pdf_bold=2), 0)
            J.make_preview(doc, A6, D.Styles(pdf_bold=2), 0)
        self.assertEqual([(c.args[3], c.args[4]) for c in drawn.call_args_list],
                         [(1240, 2), (480, 8)])
        # Scanned text: through the encoder at 600 dpi, darker; without the
        # encoder the plain picture, and the note says so.
        grey = D.load([self.grey])
        plain, _ = J.make_large(grey, A6, D.Styles(), 0)
        dark, note = J.make_large(grey, A6, D.Styles(), 0, scan_level=2)
        self.assertEqual((dark.width(), dark.height(), note), (1240, 1748, ""))
        self.assertGreater(_print_ink(dark, 3), _print_ink(plain, 3) * 1.2)
        with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": "/nonexistent/encoder"}):
            img, note = J.make_large(grey, A6, D.Styles(), 0, scan_level=2)
        self.assertEqual((img.width(), img.height(), note),
                         (1240, 1748, "Preview without Scanned text"))
        with self.assertRaises(D.Cancelled):
            J.make_large(grey, A6, D.Styles(), 0, scan_level=2, stop=lambda: True)

    def test_page_titles(self):
        J = self.J
        self.assertEqual(J.page_title("pdf", 4, [0, 1, 2, 3], 1), "Page 2 of 4")
        self.assertEqual(J.page_title("text", 4, [2, 1], 0), "Page 3 (1 of 2 to print)")
        self.assertEqual(J.page_title("pdf", 4, [3, 2, 1, 0], 3), "Page 1 (4 of 4 to print)")
        self.assertEqual(J.page_title("pdf", 4, [1], 0), "Page 2 (1 of 1 to print)")
        self.assertEqual(J.page_title("photos", 3, [0, 1, 2], 2), "Photo 3 of 3")
        self.assertEqual(J.page_title("pdf", 1, [0], 0), "Preview")

    def test_prepare(self):
        self.need_pdf()
        J, L, D = self.J, self.L, self.D
        doc = D.load([self.pdf])
        p = J.prepare(doc, L.Paper.A6, D.Styles(), "2-3", True)
        self.assertEqual((p.count, p.order, p.reversed, p.range_error, p.error),
                         (4, [2, 1], True, None, None))
        self.assertEqual((p.preview.width(), p.preview.height()), (480, 677))
        self.assertEqual(J.summary_text(doc, p),
                         "Ready: four.pdf (4 pages)\nPrinting pages 2–3, last page first.")
        self.assertEqual(J.preview_label(p), "Preview of page 3, the first to print")
        p = J.prepare(doc, L.Paper.A6, D.Styles(), "5")
        self.assertEqual((p.order, p.range_error, p.preview), (None, "This document has 4 pages.", None))
        p = J.prepare(doc, L.Paper.A6, D.Styles(), "", True)
        self.assertEqual(J.summary_text(doc, p),
                         "Ready: four.pdf (4 pages)\nPrinting all pages, last page first.")
        with mock.patch.object(doc, "no_text_to_bold", return_value=True), \
                mock.patch.object(doc, "remarks", return_value="This PDF has no text to make bold."):
            p = J.prepare(doc, L.Paper.A6, D.Styles(pdf_bold=2))
            self.assertEqual(p.remarks, "This PDF has no text to make bold. Try Scanned text in "
                                        "Printer settings for scanned pages.")
            p = J.prepare(doc, L.Paper.A6, D.Styles(pdf_bold=2), scan_level=1)
            self.assertEqual(p.remarks, "This PDF has no text to make bold.")
        with self.assertRaises(D.Cancelled):
            J.prepare(doc, L.Paper.A6, D.Styles(), stop=lambda: True)
        text = D.from_text("x", "note")
        with mock.patch.object(text, "page_count", side_effect=D.DocumentError("broken")):
            p = J.prepare(text, L.Paper.A6, D.Styles())
        self.assertEqual(J.summary_text(text, p), "note: cannot prepare the pages: broken")
        png = os.path.join(self.tmp.name, "one.png")
        _print_two_colours(40, 30).save(png)
        p = J.prepare(D.load([png]), L.Paper.A6, D.Styles(), "7", True)  # no page ranges
        self.assertEqual((p.order, p.range_error, p.reversed), ([0], None, False))
        self.assertEqual(J.preview_label(p), "Preview")


# ---------------------------------------------------------------------------
# The Print tab: gui/ricoh_monitor/printpanel.py, and its place in the window.

def _print_panel_module():
    _print_modules()  # QApplication, offscreen
    sys.path.insert(0, os.path.join(ROOT, "gui"))
    try:
        from ricoh_monitor import printpanel
        return printpanel
    finally:
        sys.path.pop(0)


#: The line under the preview that says it opens larger.
CLICK = "\nClick the preview to see it larger"


def _print_slow_encoder(path):
    """An encoder that reads nothing: a job stays at its first page."""
    with open(path, "w") as f:
        f.write("#!/bin/sh\nexec sleep 60\n")
    os.chmod(path, 0o755)


def _print_text_file(path):
    with open(path, "w") as f:
        f.write("first page\n" + "line\n" * 10 + "\fsecond page\n")


def _print_preview_module():
    _print_modules()  # QApplication, offscreen
    sys.path.insert(0, os.path.join(ROOT, "gui"))
    try:
        from ricoh_monitor import previewwindow
        return previewwindow
    finally:
        sys.path.pop(0)


def _print_mouse(qapp, widget, kind, pos, buttons=None):
    """Sends a left-button mouse event ("press", "move", "release",
    "double") at `pos` (x, y) to `widget`."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    types = {"press": QEvent.MouseButtonPress, "move": QEvent.MouseMove,
             "release": QEvent.MouseButtonRelease, "double": QEvent.MouseButtonDblClick}
    at = QPointF(*pos)
    button = Qt.NoButton if kind == "move" else Qt.LeftButton
    if buttons is None:
        buttons = Qt.NoButton if kind == "release" else Qt.LeftButton
    qapp.sendEvent(widget, QMouseEvent(types[kind], at, widget.mapToGlobal(at), button,
                                       buttons, Qt.NoModifier))


def _print_key(qapp, widget, key, modifiers=None):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    qapp.sendEvent(widget, QKeyEvent(QEvent.KeyPress, key, modifiers or Qt.NoModifier))


class _PrintTabHelpers:
    """Waiting for the Print tab (`self.qapp`)."""

    def wait_for(self, cond, panel, timeout=30):
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                self.fail("timed out; the tab says: %r / %r" % (
                    panel.doc_text.text(), panel.message.text()))
            self.qapp.processEvents()
            time.sleep(0.005)

    def ready(self, panel):
        """The document is open and prepared for the settings shown."""
        p = panel
        self.wait_for(lambda: not p.loading and p.doc is not None and
                      not p.prepare_timer.isActive() and
                      p.prepared is not None and
                      p.prepared[0] == p.prepare_gen, p)
        return p.prepared[1]

    def printed(self, panel):
        """Print pressed: wait until the job ended."""
        panel.print_btn.click()
        self.wait_for(lambda: panel.job is None and not panel.checking,
                      panel)

    def leftovers(self, folder):
        return [f for f in os.listdir(folder) if f.startswith("ricoh-print-")]


class PrintTab(_PrintTabHelpers, unittest.TestCase):
    """The Print tab on its own (offscreen Qt): documents, settings, the
    preview and printing into a fake CUPS (nothing is printed)."""

    @classmethod
    def setUpClass(cls):
        cls.qapp, cls.L, cls.D, cls.J = _print_modules()
        cls.P = _print_panel_module()
        cls.tmp = tempfile.TemporaryDirectory()
        t = cls.tmp.name
        cls.pdf = os.path.join(t, "four.pdf")
        if cls.D.HAVE_PDF:
            _print_make_pdf(cls.pdf, 4)
        cls.photos = []
        for i, (w, h) in enumerate(((60, 40), (30, 50))):
            path = os.path.join(t, "photo%d.png" % (i + 1))
            _print_two_colours(w, h, dpi=72).save(path)
            cls.photos.append(path)
        cls.text = os.path.join(t, "notes.txt")
        _print_text_file(cls.text)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.conf = os.path.join(self.dir, "conf.ini")
        self.warnings = []
        for patch in (
                mock.patch.dict(os.environ, {"RICOH_MONITOR_CONFIG": self.conf,
                                             "RICOH_SP1XX_ENCODE": ENCODER}),
                mock.patch.object(self.P.QMessageBox, "warning",
                                  lambda parent, title, text:
                                  self.warnings.append(text))):
            patch.start()
            self.addCleanup(patch.stop)
        self.panel = self.new_panel()

    def new_panel(self):
        p = self.P.PrintPanel()
        p.submitter = self.fake = _PrintFakeSubmit()
        p.set_printer({"connected": True, "serial": "X"}, self.queue("Q"))
        self.addCleanup(self.close_panel, p)
        return p

    def close_panel(self, p):
        p.shutdown()
        p.deleteLater()
        self.qapp.processEvents()

    def queue(self, name):
        cupsq = sys.modules["ricoh_monitor.cupsq"]
        return cupsq.Queue(name=name, make_model=MODEL,
                           uri="ricohsp://RICOH/SP%20112SU?serial=X")

    def need_pdf(self):
        if not self.D.HAVE_PDF:
            self.skipTest("QtPdf not installed")

    def open(self, *paths, panel=None):
        p = panel or self.panel
        self.assertTrue(p.open_paths(list(paths)))
        return self.ready(p)

    def settle(self):
        from PySide6.QtCore import QThreadPool
        for _ in range(4):
            QThreadPool.globalInstance().waitForDone(10000)
            self.qapp.processEvents()

    def rows(self, *widgets):
        return [self.panel.format_form.isRowVisible(w) for w in widgets]

    def test_pdf_photos_and_text(self):
        p = self.panel
        self.assertFalse(p.format_box.isVisibleTo(p))
        self.assertIn("drop it on this tab", p.doc_text.text())
        self.assertFalse(p.print_btn.isEnabled())
        self.assertFalse(p.cancel_btn.isVisibleTo(p))
        if self.D.HAVE_PDF:
            r = self.open(self.pdf)
            self.assertEqual(p.format_box.title(), "PDF settings")
            self.assertEqual(self.rows(p.pages_edit, p.pdf_scale, p.pdf_bold,
                                       p.photo_size, p.text_font, p.reverse),
                             [True, True, True, False, False, True])
            self.assertEqual(p.doc_text.text(), "Ready: four.pdf (4 pages)")
            self.assertEqual(p.preview_text.text(),
                             "Preview of page 1, the first to print" + CLICK)
            self.assertEqual((r.order, p.preview.img.width()),
                             ([0, 1, 2, 3], 480))
            self.assertTrue(p.print_btn.isEnabled())
            self.assertEqual(p.target_note.text(), "Queue: Q")
        r = self.open(*self.photos)  # several photos: one per page
        self.assertEqual(p.format_box.title(), "Photo settings")
        self.assertEqual(self.rows(p.pages_edit, p.photo_size, p.photo_margin,
                                   p.pdf_scale, p.text_font, p.reverse),
                         [False, True, True, False, False, False])
        self.assertEqual(p.doc_text.text(), "Ready: 2 photos (2 pages)")
        self.assertEqual(r.order, [0, 1])
        self.assertTrue(p.print_btn.isEnabled())
        self.open(self.photos[0], self.text)  # decided by the first file
        self.assertEqual(p.doc_text.text(), "Ready: photo1.png (1 page)\n"
                         "1 item is not a photo and will be skipped.")
        self.assertEqual(p.preview_text.text(), "Preview" + CLICK)
        r = self.open(self.text)
        self.assertEqual(p.format_box.title(), "Text settings")
        self.assertEqual(self.rows(p.pages_edit, p.text_font, p.text_size,
                                   p.text_header, p.reverse, p.pdf_scale),
                         [True, True, True, True, True, False])
        self.assertEqual(p.doc_text.text(), "Ready: notes.txt (2 pages)")
        self.assertTrue(p.print_btn.isEnabled())
        html = os.path.join(self.dir, "page.html")
        with open(html, "w") as f:
            f.write("<html><body>hello</body></html>\n")
        self.assertTrue(p.open_paths([html]))
        self.wait_for(lambda: not p.loading, p)
        self.assertEqual(p.doc_text.text(), "Cannot open the document: Web "
                         "pages print from the browser's own Print menu.")
        self.assertIsNone(p.doc)
        self.assertFalse(p.format_box.isVisibleTo(p))
        self.assertFalse(p.print_btn.isEnabled())

    def test_settings_are_remembered(self):
        D, J, L = self.D, self.J, self.L
        p = self.panel
        # Android's defaults
        self.assertEqual(
            [p.paper_box.currentText(), p.quality.currentText(),
             p.halftone.currentText(), p.scan_text.currentText(),
             p.media.currentText(), p.copies.value(),
             p.toner_save.isChecked(), p.pdf_scale.currentText(),
             p.pdf_bold.currentText(), p.photo_size.currentText(),
             p.photo_margin.currentText(), p.text_font.currentText(),
             p.text_size.currentText(), p.text_margin.currentText(),
             p.text_header.isChecked()],
            ["A4", "600 dpi", "Photo (smooth greys)", "Off",
             "Plain & Recycled", 1, False, "Auto (100 % on matching paper)",
             "Off", "Fit to page", "Minimum (4.6 mm)", "Monospace", "10 pt",
             "15 mm", True])
        self.assertEqual((p.options(), p.styles()),
                         (J.PrintOptions(), D.Styles()))
        # The wheel over a choice not being edited scrolls the settings.
        from PySide6.QtCore import QPoint, QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        wheel = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0),
                            QPoint(0, -120), Qt.NoButton, Qt.NoModifier,
                            Qt.NoScrollPhase, False)
        self.qapp.sendEvent(p.paper_box, wheel)
        self.assertEqual(p.paper_box.currentIndex(), 0)
        for box, i in ((p.paper_box, 6), (p.quality, 1), (p.halftone, 1),
                       (p.scan_text, 2), (p.media, 5), (p.pdf_scale, 1),
                       (p.pdf_orientation, 2), (p.pdf_bold, 3),
                       (p.photo_size, 2), (p.photo_orientation, 1),
                       (p.photo_margin, 3), (p.text_font, 2),
                       (p.text_size, 0), (p.text_margin, 3)):
            box.setCurrentIndex(i)
        p.copies.setValue(3)
        p.toner_save.setChecked(True)
        p.text_header.setChecked(False)
        p.pages_edit.setText("2-3")
        p.reverse.setChecked(True)
        options = J.PrintOptions(paper=L.Paper.A6, copies=3, xdpi=1200,
                                 halftone="Text", toner_save=True,
                                 scan_text="Bold", media_type="Thick")
        styles = D.Styles(
            pdf_scale=L.Scale.FIT, pdf_orientation=L.Orientation.LANDSCAPE,
            pdf_bold=3, photo=D.PhotoStyle(L.Scale.ACTUAL,
                                           L.Orientation.PORTRAIT,
                                           D.margin_pt(20)),
            text=D.TextStyle(D.TextFont.SERIF, 8.0, D.margin_pt(25), False))
        self.assertEqual((p.options(), p.styles()), (options, styles))
        again = self.new_panel()
        self.assertEqual((again.options(), again.styles()), (options, styles))
        # The page range and Last page first are the document's.
        self.assertEqual((again.pages_edit.text(), again.reverse.isChecked()),
                         ("", False))
        p.prefs.sync()
        with open(self.conf) as f:
            conf = f.read()
        self.assertIn("[print]", conf)
        self.assertNotIn("2-3", conf)
        self.open(self.text)
        self.assertEqual((p.pages_edit.text(), p.reverse.isChecked()),
                         ("", False))
        p.pages_edit.setText("2")
        p.reverse.setChecked(True)
        self.ready(p)
        self.open(self.text)  # opened again: all pages, first page first
        self.assertEqual((p.pages_edit.text(), p.reverse.isChecked()),
                         ("", False))

    def test_preview_follows_the_settings(self):
        self.need_pdf()
        L, P = self.L, self.P
        p = self.panel
        self.open(self.pdf)
        self.assertEqual((p.preview.img.width(), p.preview.img.height()),
                         (480, 679))  # on A4
        # The Pages field is read 400 ms after typing.
        p.pages_edit.setText("2")
        self.assertTrue(p.prepare_timer.isActive())
        self.assertEqual(p.prepare_timer.interval(), 400)
        self.assertFalse(p.print_btn.isEnabled())  # until prepared again
        self.ready(p)
        self.assertEqual(p.preview_text.text(),
                         "Preview of page 2, the first to print" + CLICK)
        # A result overtaken by a newer change is dropped.
        real = P.printjob.prepare
        calls, gate = [], threading.Event()
        self.addCleanup(gate.set)

        def prepare(doc, paper, styles, *a, **kw):
            calls.append(paper)
            if len(calls) == 1:  # held, then finished despite the change
                gate.wait(10)
                kw["stop"] = None
            return real(doc, paper, styles, *a, **kw)
        with mock.patch.object(P.printjob, "prepare", prepare):
            p.paper_box.setCurrentIndex(1)  # Letter: held
            self.wait_for(lambda: calls, p)
            self.assertFalse(p.print_btn.isEnabled())
            p.paper_box.setCurrentIndex(6)  # A6
            self.ready(p)
            self.assertEqual(len(calls), 2)
            gate.set()
            self.settle()
        self.assertEqual(calls, [L.Paper.LETTER, L.Paper.A6])
        self.assertEqual(p.preview.img.height(), 677)  # A6's, not Letter's
        self.assertTrue(p.print_btn.isEnabled())
        # Scanned text: drawn by the encoder, else said so under it
        with mock.patch.dict(os.environ,
                             {"RICOH_SP1XX_ENCODE": "/nonexistent/encoder"}):
            p.scan_text.setCurrentIndex(2)
            self.ready(p)
        self.assertEqual(p.preview_text.text(),
                         "Preview of page 2, the first to print\n"
                         "Preview without Scanned text" + CLICK)
        p.scan_text.setCurrentIndex(1)
        self.ready(p)
        self.assertEqual(p.preview_text.text(),
                         "Preview of page 2, the first to print" + CLICK)
        # Bold text on a PDF of bars: a note says why nothing gets bolder
        # (or why the bold copy failed); it still prints.
        p.scan_text.setCurrentIndex(0)
        p.pdf_bold.setCurrentIndex(2)
        self.ready(p)
        self.assertTrue("This PDF has no text to make bold" in
                        p.doc_text.text() or "could not be made bold" in
                        p.doc_text.text(), p.doc_text.text())
        self.assertTrue(p.print_btn.isEnabled())
        if "no text to make bold" in p.doc_text.text():
            self.assertTrue(p.doc_text.text().endswith(
                "Try Scanned text in Printer settings for scanned pages."))

    def test_a_wrong_page_range_disables_print(self):
        self.need_pdf()
        p = self.panel
        self.open(self.pdf)
        for text, error in (
                ("9", "This document has 4 pages."),
                ("3-2", "“3-2”: put the lower page number first."),
                ("x", "“x” is not a page or a range such as 2-5."),
                ("0", "Pages are numbered from 1.")):
            p.pages_edit.setText(text)
            r = self.ready(p)
            self.assertEqual((r.range_error, p.range_error.text()),
                             (error, error))
            self.assertTrue(p.format_form.isRowVisible(p.range_error))
            self.assertFalse(p.print_btn.isEnabled())
            self.assertEqual(p.doc_text.text(), "Ready: four.pdf (4 pages)")
            self.assertIsNone(p.preview.img)
            p.print_now()  # nothing happens
            self.assertIsNone(p.job)
        p.pages_edit.setText("2-3")
        p.reverse.setChecked(True)
        self.ready(p)
        self.assertFalse(p.format_form.isRowVisible(p.range_error))
        self.assertEqual(p.doc_text.text(), "Ready: four.pdf (4 pages)\n"
                         "Printing pages 2–3, last page first.")
        self.assertEqual(p.preview_text.text(),
                         "Preview of page 3, the first to print" + CLICK)
        self.assertTrue(p.print_btn.isEnabled())

    def test_print_gives_the_stream_of_the_settings(self):
        self.need_pdf()
        J, L, P = self.J, self.L, self.P
        p = self.panel
        self.open(self.pdf)
        p.paper_box.setCurrentIndex(6)  # A6, the PDF's own size
        p.quality.setCurrentIndex(1)    # 1200 x 600 dpi
        p.media.setCurrentIndex(5)      # Heavy (card stock)
        p.copies.setValue(2)
        p.toner_save.setChecked(True)
        p.pages_edit.setText("2-3")
        p.reverse.setChecked(True)
        self.ready(p)
        made, real = [], P.printjob.PrintJob

        def job(*a, **kw):
            made.append(real(*a, **kw))
            return made[-1]
        busy = []
        p.busy_changed.connect(busy.append)
        with mock.patch.object(P.printjob, "PrintJob", job):
            p.print_btn.click()
        self.assertEqual([w.isEnabled() for w in (
            p.print_btn, p.choose_btn, p.paper_box, p.pages_edit, p.copies)],
            [False] * 5)
        self.assertTrue(p.cancel_btn.isVisibleTo(p))
        self.assertTrue(p.progress.isVisibleTo(p))
        self.wait_for(lambda: p.job is None, p)
        self.assertEqual((busy, self.warnings), ([True, False], []))
        self.assertEqual(p.message.text(), "Sent to CUPS as job 101 (4 pages).")
        j = made[0]
        self.assertEqual((j.queue, j.title, j.pages), ("Q", "four.pdf", [2, 1]))
        self.assertEqual(j.options, J.PrintOptions(
            paper=L.Paper.A6, copies=2, xdpi=1200, toner_save=True,
            media_type="Thick"))
        queue, data, title = self.fake.jobs[0]
        self.assertEqual((queue, title), ("Q", "four.pdf"))
        fields, pages, dots = _print_stream_dots(data)
        self.assertEqual(fields["FILENAME"], "four.pdf")
        self.assertEqual(len(pages), 4)  # 2 pages, 2 copies collated
        for pg in pages:
            f = pg["fields"]
            self.assertEqual((f["PAPER"], f["PAPERWIDTH"], f["RESOLUTION"],
                              f["MEDIATYPE"]),
                             ("A6", "4961", "1200", "CARDSTOCK"))
        n = [d.count(0, 0, d.w, d.h) for d in dots]
        self.assertGreater(n[0], n[1])  # page 3 (3 bars) first
        self.assertEqual(n[:2], n[2:])
        self.assertTrue(p.print_btn.isEnabled())
        self.assertFalse(p.progress.isVisibleTo(p))
        # Without toner save the page takes about twice the dots.
        p.toner_save.setChecked(False)
        p.copies.setValue(1)
        self.printed(p)
        _, pages, plain = _print_stream_dots(self.fake.jobs[1][1])
        self.assertEqual(len(pages), 2)
        self.assertLess(n[0], plain[0].count(0, 0, plain[0].w,
                                             plain[0].h) * 0.75)
        # Queued: Cancel cancels the job in CUPS.
        self.assertEqual(p.cancel_btn.text(), "Cancel job")
        p.cancel_btn.click()
        self.wait_for(lambda: p.queued is None, p)
        self.assertEqual(self.fake.cancelled, [102])
        self.assertEqual(p.message.text(), "Cancelled.")
        self.assertFalse(p.cancel_btn.isVisibleTo(p))

    def test_cancel_while_rendering(self):
        p = self.panel
        self.open(self.text)
        slow = os.path.join(self.dir, "slow-encoder")
        _print_slow_encoder(slow)
        saved = tempfile.tempdir
        tempfile.tempdir = self.dir  # where the job's stream is made
        self.addCleanup(setattr, tempfile, "tempdir", saved)
        with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": slow}):
            p.print_btn.click()
            self.wait_for(lambda: p.message.text() ==
                          "Preparing page 1 of 2…", p)
            self.assertEqual((p.progress.maximum(), p.progress.value()), (2, 0))
            self.assertEqual(p.cancel_btn.text(), "Cancel")
            self.assertFalse(p.text_size.isEnabled())
            p.cancel_btn.click()
            self.assertEqual(p.message.text(), "Cancelling…")
            self.assertFalse(p.cancel_btn.isEnabled())
            self.wait_for(lambda: p.job is None, p)
        self.assertEqual(p.message.text(), "Cancelled.")
        self.assertEqual((self.fake.jobs, self.fake.cancelled, self.warnings),
                         ([], [], []))
        self.assertFalse(p.cancel_btn.isVisibleTo(p))
        self.assertTrue(p.print_btn.isEnabled())
        self.assertTrue(p.text_size.isEnabled())
        self.assertEqual(self.leftovers(self.dir), [])
        # A failing encoder: the error needs attention.
        with mock.patch.dict(os.environ,
                             {"RICOH_SP1XX_ENCODE": "/nonexistent/encoder"}):
            self.printed(p)
        failed = ("Printing failed: The ricoh-sp1xx-encode tool is not "
                  "installed.")
        self.assertEqual((p.message.text(), self.warnings), (failed, [failed]))

    def test_cancel_job_always_ends(self):
        p = self.panel
        self.open(self.text)
        self.printed(p)
        self.assertEqual(p.cancel_btn.text(), "Cancel job")
        p.jobs_listed("Q", {101})  # CUPS lists it
        gate = threading.Event()
        self.addCleanup(gate.set)
        real = self.fake.cancel
        self.fake.cancel = lambda job: (gate.wait(10), real(job))
        p.cancel_btn.click()
        self.assertEqual(p.message.text(), "Cancelling…")
        p.jobs_listed("Q", set())  # and then no longer (cancelled meanwhile)
        gate.set()
        self.wait_for(lambda: p.cancelling is None, p)
        self.assertEqual((p.message.text(), self.fake.cancelled), ("Cancelled.", [101]))
        self.assertFalse(p.cancel_btn.isVisibleTo(p))
        # CUPS refuses, and another printer is selected meanwhile: the
        # refusal is still shown
        self.printed(p)
        gate2 = threading.Event()
        self.addCleanup(gate2.set)
        refusal = "The job could not be cancelled: not possible"

        def refuse(job):
            gate2.wait(10)
            raise self.J.SubmitError(refusal)
        self.fake.cancel = refuse
        p.cancel_btn.click()
        p.set_printer({"connected": True, "serial": "Y"}, self.queue("R"))
        gate2.set()
        self.wait_for(lambda: p.cancelling is None, p)
        self.assertEqual((p.message.text(), self.warnings), (refusal, [refusal]))
        self.assertTrue(p.print_btn.isEnabled())

    def test_cancel_refused_while_queued(self):
        # Cancel pressed while CUPS takes the job, and CUPS refuses to
        # cancel it: it is queued, and Cancel job stays for it.
        p = self.panel
        self.open(self.text)
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.fake.on_submit = lambda: gate.wait(10)
        refusal = "The job could not be cancelled: server busy"

        def refuse(job):
            raise self.J.SubmitError(refusal)
        self.fake.cancel = refuse
        p.print_btn.click()
        self.wait_for(lambda: len(self.fake.jobs) == 1, p)
        p.cancel_btn.click()
        self.assertEqual(p.message.text(), "Cancelling…")
        self.wait_for(lambda: p.job.cancelled, p)  # before CUPS answered
        gate.set()
        self.wait_for(lambda: p.job is None and p.cancelling is None, p)
        self.assertEqual(p.message.text(), "Sent to CUPS as job 101 (2 pages). " + refusal)
        self.assertEqual(self.warnings, [refusal])
        self.assertEqual((p.queued[:2], p.cancel_btn.text()), (["Q", 101], "Cancel job"))
        self.assertTrue(p.cancel_btn.isEnabled())
        self.fake.cancel = self.fake.cancelled.append  # now it can
        p.cancel_btn.click()
        self.wait_for(lambda: p.queued is None, p)
        self.assertEqual((p.message.text(), self.fake.cancelled), ("Cancelled.", [101]))

    def test_printer_changes_while_printing(self):
        # The job goes to the queue it started on: the tab says so while it
        # is sent; then it is on that printer's Status tab, not cancelled
        # here while another printer is selected.
        p = self.panel
        self.open(self.text)
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.fake.on_submit = lambda: gate.wait(10)
        p.print_btn.click()
        self.wait_for(lambda: len(self.fake.jobs) == 1, p)
        p.set_printer({"connected": True, "serial": "Y"}, self.queue("R"))
        self.assertEqual(p.target_note.text(), "Queue: Q")
        gate.set()
        self.wait_for(lambda: p.job is None, p)
        self.assertEqual(p.message.text(), "Sent to CUPS as job 101 (2 pages).\nQueue: Q")
        self.assertIsNone(p.queued)
        self.assertFalse(p.cancel_btn.isVisibleTo(p))
        self.assertEqual(p.target_note.text(), "Queue: R")
        # A print server is asked first, and the printer changes meanwhile:
        # not printed, and the tab says so.
        ask = threading.Event()
        self.addCleanup(ask.set)
        p.server_busy = lambda host: (ask.wait(10), None)[1]
        p.set_printer({"connected": True, "remote": {"host": "h", "port": 631,
                                                     "queue": "S"}}, self.queue("Qh"))
        p.print_btn.click()
        self.assertTrue(p.checking)
        p.set_printer({"connected": True, "serial": "X"}, self.queue("Q"))
        ask.set()
        self.wait_for(lambda: not p.checking, p)
        self.assertEqual(p.message.text(), "Not printed: the printer or the document "
                                           "changed meanwhile.")
        self.assertEqual(len(self.fake.jobs), 1)
        self.assertTrue(p.print_btn.isEnabled())

    def test_scans_are_checked_right_before_cups(self):
        # This app starts scanning the printer while the pages render: the
        # job does not go to CUPS (the scan would reset the printer).
        p = self.panel
        self.open(self.text)
        scanning = []
        p.scanning_on = lambda entry: bool(scanning)
        gate = threading.Event()
        self.addCleanup(gate.set)
        real = self.P.printjob.PrintJob.run

        def run(job, progress=None):
            gate.wait(10)
            return real(job, progress)
        with mock.patch.object(self.P.printjob.PrintJob, "run", run):
            p.print_btn.click()
            self.assertIs(p.printing_to(), p.printer)  # the Scan tab asks
            scanning.append(True)
            p.scan_changed()
            gate.set()
            self.wait_for(lambda: p.job is None, p)
        failed = "Printing failed: Wait until the scan has finished."
        self.assertEqual((self.fake.jobs, p.message.text(), self.warnings),
                         ([], failed, [failed]))
        self.assertIsNone(p.printing_to())
        # A print server's scanner: asked when Print is pressed, and again
        # right before the job goes to CUPS.
        scanning.clear()
        p.scan_changed()
        answers = [None, "scanning"]
        p.server_busy = lambda host: answers.pop(0)
        p.set_printer({"connected": True, "remote": {"host": "h", "port": 631,
                                                     "queue": "S"}}, self.queue("Qh"))
        self.printed(p)
        self.assertEqual(p.message.text(), "Printing failed: The scanner of the print "
                         "server at h is in use: print when the scan has finished.")
        self.assertEqual((answers, self.fake.jobs), ([], []))
        answers[:] = [None, "printing"]  # printing there: fine
        self.printed(p)
        self.assertEqual([j[0] for j in self.fake.jobs], ["Qh"])

    def test_no_queue_no_print(self):
        p = self.panel
        self.open(self.text)
        self.assertTrue(p.print_btn.isEnabled())
        usb = {"connected": True, "serial": "X"}
        p.set_printer(usb, None)
        self.assertFalse(p.print_btn.isEnabled())
        why = ("This printer has no CUPS queue: run install.sh, or connect a "
               "print server (Print server…).")
        self.assertEqual((p.target_note.text(), p.print_btn.toolTip()),
                         (why, why))
        p.print_now()
        self.assertIsNone(p.job)
        p.set_printer({"connected": True, "remote": {
            "host": "h", "port": 631, "queue": "Q"}}, None)
        self.assertEqual(p.target_note.text(), "No printer on this computer "
                         "prints to it: add it with Print server….")
        p.set_printer(None, None)
        self.assertTrue(p.target_note.text().startswith("No printer found."))
        self.assertFalse(p.print_btn.isEnabled())
        # no queue known because CUPS cannot be asked: that is the reason
        down = "The CUPS queues cannot be read: CUPS (cupsd) is not running."
        p.set_printer(usb, None, down)
        self.assertEqual((p.target_note.text(), p.print_btn.isEnabled()), (down, False))
        p.set_printer(usb, self.queue("Q"))
        self.assertTrue(p.print_btn.isEnabled())
        # This app scans on that printer.
        p.scanning_on = lambda entry: entry is usb
        p.scan_changed()
        self.assertFalse(p.print_btn.isEnabled())
        self.assertEqual(p.target_note.text(),
                         "Wait until the scan has finished.")
        p.scanning_on = lambda entry: False
        p.scan_changed()
        self.assertTrue(p.print_btn.isEnabled())
        self.assertEqual(self.fake.jobs, [])

    def test_password(self):
        self.need_pdf()
        p = self.panel
        src = os.path.join(ROOT, "android", "app", "src", "test", "resources",
                           "pdf", "q_r4_aes128_meta.pdf")  # AES-128
        path = os.path.join(self.dir, "invoice.pdf")
        shutil.copy(src, path)
        p.open_paths([path])
        self.wait_for(lambda: p.password_dialog is not None, p)
        dlg = p.password_dialog
        self.assertTrue(dlg.isVisible())
        self.assertEqual(p.doc_text.text(),
                         "“invoice.pdf” is protected by a password.")
        self.assertFalse(p.print_btn.isEnabled())
        self.assertIsNone(p.preview.img)
        p.show_larger()
        self.assertIsNone(p.viewer)
        dlg.open_btn.click()  # nothing typed
        self.wait_for(lambda: dlg.open_btn.isEnabled(), p)
        self.assertEqual(dlg.status.text(), "Enter the password.")
        dlg.field.setText("owner-r5")
        dlg.open_btn.click()
        self.assertEqual(dlg.status.text(), "Checking…")
        self.assertFalse(dlg.open_btn.isEnabled())
        self.wait_for(lambda: dlg.open_btn.isEnabled(), p)
        self.assertEqual(dlg.status.text(), "Wrong password. Try again.")
        self.assertTrue(dlg.isVisible())
        dlg.reject()  # Cancel
        self.assertIsNone(p.password_dialog)
        self.assertFalse(p.loading)
        self.assertEqual(p.doc_text.text(),
                         "Not opened: “invoice.pdf” needs its password.")
        # A newer document replaces one waiting for its password.
        p.open_paths([path])
        self.wait_for(lambda: p.password_dialog is not None, p)
        dlg = p.password_dialog
        self.assertTrue(p.open_paths([self.text]))
        self.assertIsNone(p.password_dialog)
        self.assertFalse(dlg.isVisible())
        self.ready(p)
        self.assertEqual(p.doc_text.text(), "Ready: notes.txt (2 pages)")
        # The user password opens it, and it prints.
        p.open_paths([path])
        self.wait_for(lambda: p.password_dialog is not None, p)
        dlg = p.password_dialog
        dlg.field.setText("user-r4")
        dlg.field.returnPressed.emit()
        self.ready(p)
        self.assertIsNone(p.password_dialog)
        self.assertEqual(p.doc_text.text(), "Ready: invoice.pdf (3 pages)")
        self.assertEqual(p.doc.password, "user-r4")
        # Inspect the unlocked document, including another page, without
        # asking for a second password, changing the range or queuing a job.
        opened = p.doc
        w = self.larger()
        self.assertEqual(w.view.image.width(), 2480)
        self.assertLess(_print_unlike(w.view.image, p.preview.img), 4)
        w.in_btn.click()
        zoom = w.view.zoom.scale
        w.next_btn.click()
        self.wait_for(lambda: not w.drawing(), p)
        self.assertEqual(w.page_label.text(), "Page 2 of 3")
        self.assertEqual(w.view.zoom.scale, zoom)
        self.assertGreater(_print_ink(w.view.image, 8), 0)
        w.close_btn.click()
        self.assertIsNone(p.viewer)
        self.assertIsNone(p.password_dialog)
        self.assertIs(p.doc, opened)
        self.assertEqual(p.pages_edit.text(), "")
        self.assertEqual(self.fake.jobs, [])
        p.pages_edit.setText("1")
        self.ready(p)
        self.printed(p)
        _, pages, dots = _print_stream_dots(self.fake.jobs[0][1])
        self.assertEqual(len(pages), 1)
        self.assertGreater(dots[0].count(0, 0, dots[0].w, dots[0].h), 1000)

    def test_drop_files_and_text(self):
        from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
        from PySide6.QtGui import QDragEnterEvent, QDropEvent
        p = self.panel

        def drop(md):
            enter = QDragEnterEvent(QPoint(5, 5), Qt.CopyAction, md,
                                    Qt.LeftButton, Qt.NoModifier)
            p.dragEnterEvent(enter)
            if not enter.isAccepted():
                return False
            ev = QDropEvent(QPointF(5, 5), Qt.CopyAction, md, Qt.LeftButton,
                            Qt.NoModifier)
            p.dropEvent(ev)
            return ev.isAccepted()
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(x) for x in self.photos])
        self.assertTrue(drop(md))
        self.ready(p)
        self.assertEqual(p.doc_text.text(), "Ready: 2 photos (2 pages)")
        md = QMimeData()
        md.setText("Dear printer,\nhello.\n")
        self.assertTrue(drop(md))
        self.ready(p)
        self.assertEqual((p.doc.kind, p.doc_text.text()),
                         ("text", "Ready: Dropped text (1 page)"))
        p.checking = True  # busy (asking a print server): no drops
        self.assertFalse(drop(md))
        p.checking = False
        md = QMimeData()  # a link from a browser is not printed as text
        md.setUrls([QUrl("https://example.org/a.pdf")])
        md.setText("https://example.org/a.pdf")
        self.assertFalse(drop(md))
        md = QMimeData()  # a file's URL as text
        md.setText(QUrl.fromLocalFile(self.text).toString())
        self.assertTrue(drop(md))
        self.ready(p)
        self.assertEqual(p.doc_text.text(), "Ready: notes.txt (2 pages)")
        import urllib.parse
        self.open(*self.photos)
        md = QMimeData()  # file://localhost/..., as some programs write it
        md.setText("file://localhost" + urllib.parse.quote(self.text))
        self.assertTrue(drop(md))
        self.ready(p)
        self.assertEqual(p.doc_text.text(), "Ready: notes.txt (2 pages)")
        md = QMimeData()  # a file on another computer is not printed
        md.setUrls([QUrl("file://elsewhere" + urllib.parse.quote(self.text))])
        self.assertFalse(drop(md))
        # a file name that is not UTF-8: its bytes %-escaped in the URL
        raw = os.path.join(os.fsencode(self.dir), b"caf\xe9.txt")
        try:
            with open(raw, "wb") as f:
                f.write(b"caf\xe9\n")
        except OSError:
            return  # the file system takes only UTF-8 names
        md = QMimeData()
        md.setUrls([QUrl("file://" + urllib.parse.quote(raw))])
        self.assertTrue(drop(md))
        self.ready(p)
        self.assertEqual(p.doc_text.text(), "Ready: caf\ufffd.txt (1 page)\n"
                         "Read as Windows-1252 text (it is not UTF-8).")
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(self.dir)])  # a folder
        self.assertTrue(drop(md))
        self.wait_for(lambda: not p.loading, p)
        self.assertEqual(p.doc_text.text(), "Cannot open the document: “%s” is a "
                         "folder, not a file." % os.path.basename(self.dir))

    def test_qtpdf_hint(self):
        P = self.P

        def pkg(*ids):
            return P.qtpdf_package(set(ids), "/usr/lib/python3/site-packages/"
                                             "PySide6")
        self.assertEqual([pkg("debian"), pkg("ubuntu", "debian"), pkg("arch"),
                          pkg("manjaro", "arch"), pkg("alpine"),
                          pkg("postmarketos", "alpine"), pkg("fedora"),
                          pkg("gentoo")],
                         ["python3-pyside6.qtpdf", "python3-pyside6.qtpdf",
                          "qt6-webengine", "qt6-webengine", "qt6-qtwebengine",
                          "qt6-qtwebengine", "qt6-qtpdf", None])
        self.assertEqual(P.qtpdf_package({"debian"}, "/home/u/venv/lib/"
                                         "python3.13/site-packages/PySide6"),
                         "pip")
        self.assertEqual(P.qtpdf_package({"ubuntu", "debian"},
                                         "/usr/local/lib/python3.12/"
                                         "dist-packages/PySide6"), "pip")
        osr = os.path.join(self.dir, "os-release")
        with open(osr, "w") as f:
            f.write('NAME="Linux Mint"\nID=linuxmint\nID_LIKE="ubuntu '
                    'debian"\n')
        self.assertEqual(P._os_ids(osr), {"linuxmint", "ubuntu", "debian"})
        self.assertEqual(P.qtpdf_hint("qt6-webengine"),
                         "Install the package qt6-webengine.")
        self.assertEqual(P.qtpdf_hint("pip"),
                         "Install the full PySide6 (pip install PySide6).")
        # Without QtPdf PDFs are refused with the hint; the rest prints.
        fake = os.path.join(self.dir, "letter.pdf")
        with open(fake, "wb") as f:
            f.write(b"%PDF-1.4\n%%EOF\n")
        with mock.patch.object(self.D, "HAVE_PDF", False), \
                mock.patch.object(P, "qtpdf_package",
                                  return_value="python3-pyside6.qtpdf"):
            p = self.new_panel()
            self.assertIn("(QtPdf) is not installed. Install the package "
                          "python3-pyside6.qtpdf.", p.doc_text.text())
            self.assertTrue(p.open_paths([fake]))
            self.wait_for(lambda: not p.loading, p)
            self.assertEqual(p.doc_text.text(), "Cannot open the document: "
                             "PDF files cannot be opened: the Qt PDF module "
                             "(QtPdf) is not installed. Install the package "
                             "python3-pyside6.qtpdf.")
            self.open(self.photos[0], panel=p)
            self.assertTrue(p.print_btn.isEnabled())

    # ------------------------------------------------------ the preview window

    def click(self, widget, to=None):
        """A left click in the middle of `widget` (released at `to`)."""
        at = (widget.width() / 2, widget.height() / 2)
        _print_mouse(self.qapp, widget, "press", at)
        _print_mouse(self.qapp, widget, "release", to or at)

    def larger(self, panel=None):
        """Clicks the preview: the preview window, once it drew its page."""
        p = panel or self.panel
        self.click(p.preview)
        w = p.viewer
        self.assertIsNotNone(w)
        self.wait_for(lambda: not w.drawing(), p)
        return w

    def drawn_pages(self):
        """The pages drawn large (make_large's indexes), from now on."""
        made, real = [], self.P.printjob.make_large

        def make_large(doc, paper, styles, index, *a, **kw):
            made.append(index)
            return real(doc, paper, styles, index, *a, **kw)
        patch = mock.patch.object(self.P.printjob, "make_large", make_large)
        patch.start()
        self.addCleanup(patch.stop)
        return made

    def key(self, w, key, modifiers=None):
        """A key on the window's view; then its page drawn."""
        _print_key(self.qapp, w.view, key, modifiers)
        self.wait_for(lambda: not w.drawing(), self.panel)

    def test_preview_window(self):
        self.need_pdf()
        from PySide6.QtCore import Qt
        p = self.panel
        made = self.drawn_pages()
        self.open(self.pdf)
        self.assertEqual(p.preview.toolTip(), "Click the preview to see it larger")
        self.assertEqual(p.preview.cursor().shape(), Qt.PointingHandCursor)
        self.assertEqual(p.preview.focusPolicy(), Qt.StrongFocus)
        # Not when the mouse moved away (a drag).
        self.click(p.preview, (0, 0))
        self.assertIsNone(p.viewer)
        # A click opens it on the first page to print: the preview at once,
        # scaled up, then the page drawn at 300 dpi in the same place.
        self.click(p.preview)
        w = p.viewer
        self.assertTrue(w.isVisible())
        self.assertEqual(w.windowModality(), Qt.WindowModal)
        self.assertEqual(w.windowTitle(), "Preview: four.pdf")
        self.assertEqual(w.view.accessibleName(), "Page as it prints, enlarged")
        self.assertEqual(w.in_btn.accessibleName(), "Zoom in")
        self.assertEqual(w.prev_btn.accessibleName(), "Previous page")
        self.assertEqual(w.view.image.width(), 480)
        self.assertTrue(w.drawing())
        self.assertTrue(w.busy_text.isVisibleTo(w))
        self.assertEqual(w.busy_text.text(), "Drawing the page…")
        z = w.view.zoom
        zoom = (z.scale, z.x, z.y)
        self.wait_for(lambda: not w.drawing(), p)
        self.assertEqual((w.view.image.width(), w.view.image.height()), (2480, 3507))
        self.assertEqual((z.scale, z.x, z.y), zoom)
        self.assertFalse(w.busy_text.isVisibleTo(w))
        self.assertEqual((w.page_label.text(), w.note.text(), made), ("Page 1 of 4", "", [0]))
        self.assertEqual([b.isVisibleTo(w) for b in (w.prev_btn, w.page_label, w.next_btn)],
                         [True, True, True])
        self.assertEqual([b.isEnabled() for b in (w.prev_btn, w.next_btn, w.in_btn,
                                                  w.out_btn, w.fit_btn)],
                         [False, True, True, False, False])
        # Zoomed in, the next page: a white sheet until it is drawn, at the
        # same zoom and place.
        w.in_btn.click()
        w.in_btn.click()
        self.assertAlmostEqual(z.scale, zoom[0] * 1.25 ** 2)
        self.assertEqual([b.isEnabled() for b in (w.out_btn, w.fit_btn)], [True, True])
        zoom = (z.scale, z.x, z.y)
        w.next_btn.click()
        self.assertEqual(w.page_label.text(), "Page 2 of 4")
        self.assertIsNone(w.view.image)
        self.wait_for(lambda: not w.drawing(), p)
        self.assertEqual(w.view.image.width(), 2480)
        self.assertEqual((z.scale, z.x, z.y, made), zoom + ([0, 1],))
        self.assertTrue(w.prev_btn.isEnabled())
        # Keys: End, Home (the preview again at once), PgDn, 0, +, Ctrl+-,
        # Right at fit.
        self.key(w, Qt.Key_End)
        self.assertEqual((w.page_label.text(), w.next_btn.isEnabled()), ("Page 4 of 4", False))
        _print_key(self.qapp, w.view, Qt.Key_Home)
        self.assertEqual((w.page_label.text(), w.view.image.width()), ("Page 1 of 4", 480))
        self.wait_for(lambda: not w.drawing(), p)
        self.key(w, Qt.Key_PageDown)
        self.assertEqual(w.page_label.text(), "Page 2 of 4")
        self.key(w, Qt.Key_0)
        self.assertTrue(z.at_fit())
        fit = z.scale
        self.key(w, Qt.Key_Plus)
        self.assertAlmostEqual(z.scale, fit * 1.25)
        self.key(w, Qt.Key_Minus, Qt.ControlModifier)
        self.assertTrue(z.at_fit())
        self.key(w, Qt.Key_Right)
        self.assertEqual(w.page_label.text(), "Page 3 of 4")
        self.assertEqual(made, [0, 1, 3, 0, 1, 2])
        # Esc closes it; the settings and Print are as they were.
        _print_key(self.qapp, w.view, Qt.Key_Escape)
        self.assertIsNone(p.viewer)
        self.assertFalse(w.isVisible())
        self.assertTrue(p.print_btn.isEnabled())
        self.assertIsNotNone(p.prefs.value("print/previewGeometry"))
        # Enter on the preview opens it too.
        _print_key(self.qapp, p.preview, Qt.Key_Return)
        w = p.viewer
        self.assertIsNotNone(w)
        self.wait_for(lambda: not w.drawing(), p)
        w.close_btn.click()
        self.assertIsNone(p.viewer)

    def test_preview_window_pages_to_print(self):
        self.need_pdf()
        from PySide6.QtCore import Qt
        p = self.panel
        made = self.drawn_pages()
        self.open(self.pdf)
        p.pages_edit.setText("2-3")
        p.reverse.setChecked(True)
        self.ready(p)
        # In print order: the range, last page first.
        w = self.larger()
        self.assertEqual((w.page_label.text(), made), ("Page 3 (1 of 2 to print)", [2]))
        self.key(w, Qt.Key_PageDown)
        self.assertEqual((w.page_label.text(), made), ("Page 2 (2 of 2 to print)", [2, 1]))
        self.key(w, Qt.Key_PageDown)  # the last already
        self.assertEqual((w.page_label.text(), made), ("Page 2 (2 of 2 to print)", [2, 1]))
        self.key(w, Qt.Key_Left)
        self.assertEqual(w.page_label.text(), "Page 3 (1 of 2 to print)")
        # Zoomed in, the arrows move the page instead.
        w.view.zoom_by(4)
        x = w.view.zoom.x
        self.key(w, Qt.Key_Left)
        self.assertEqual(w.page_label.text(), "Page 3 (1 of 2 to print)")
        self.assertGreater(w.view.zoom.x, x)
        w.close_btn.click()
        # One page to print: no Previous and Next; its name stays.
        p.pages_edit.setText("4")
        self.ready(p)
        w = self.larger()
        self.assertEqual(w.page_label.text(), "Page 4 (1 of 1 to print)")
        self.assertEqual([b.isVisibleTo(w) for b in (w.prev_btn, w.page_label, w.next_btn)],
                         [False, True, False])
        self.key(w, Qt.Key_PageDown)
        self.assertEqual(made[-2:], [2, 3])
        w.reject()
        # Photos: every one, by its number, on the paper chosen.
        p.paper_box.setCurrentIndex(6)  # A6
        self.open(*self.photos)
        w = self.larger()
        self.assertEqual(w.page_label.text(), "Photo 1 of 2")
        self.assertEqual((w.view.image.width(), w.view.image.height()), (1240, 1748))
        w.next_btn.click()
        self.wait_for(lambda: not w.drawing(), p)
        self.assertEqual(w.page_label.text(), "Photo 2 of 2")
        w.reject()
        # A one-page document: the window's title says it all.
        self.open(self.photos[0])
        w = self.larger()
        self.assertEqual(w.windowTitle(), "Preview: photo1.png")
        self.assertEqual([b.isVisibleTo(w) for b in (w.prev_btn, w.page_label, w.next_btn)],
                         [False, False, False])

    def test_preview_skips_superseded_pages(self):
        self.need_pdf()
        p = self.panel
        self.open(self.pdf)
        requests = []

        # Hold the first draw open and deliver it late, after skipping
        # ahead. There should only ever be one large image in flight.
        def defer(work, done, fail):
            requests.append((work, done))

        with mock.patch.object(self.P, "_submit", defer):
            self.click(p.preview)
            w = p.viewer
            work, done = requests.pop()
            first = work()
            for _ in range(3):
                w.next_btn.click()
            self.assertEqual(w.index, 3)
            self.assertEqual(requests, [])
            done(first)
            self.assertTrue(w.drawing())
            self.assertIsNone(w.view.image)
            self.assertEqual(len(requests), 1)
            work, done = requests.pop()
            with mock.patch.object(self.J, "make_large", wraps=self.J.make_large) as render:
                done(work())
                self.assertEqual(render.call_args.args[3], 3)
            self.assertFalse(w.drawing())
            self.assertEqual(w.view.image.width(), 2480)
            w.reject()
            self.assertFalse(p._uses)

    def test_preview_window_closes(self):
        D, P = self.D, self.P
        p = self.panel
        self.open(self.text)
        # Not on a preview that a change made stale, nor without a preview.
        p.text_size.setCurrentIndex(0)
        self.click(p.preview)
        self.assertIsNone(p.viewer)
        self.ready(p)
        p.pages_edit.setText("9")
        self.ready(p)
        self.click(p.preview)
        self.assertIsNone(p.viewer)
        p.pages_edit.setText("")
        self.ready(p)
        # A change closes it, and its draw stops.
        gate, began, stops = threading.Event(), threading.Event(), []
        self.addCleanup(gate.set)
        real = P.printjob.make_large

        def held(doc, paper, styles, index, scan_level=0, stop=None):
            began.set()
            gate.wait(10)
            stops.append(stop())
            return real(doc, paper, styles, index, scan_level, stop)
        with mock.patch.object(P.printjob, "make_large", held):
            self.click(p.preview)
            w = p.viewer
            self.assertTrue(w.drawing())
            self.wait_for(began.is_set, p)
            p.prepare()
            self.assertIsNone(p.viewer)
            self.assertFalse(w.isVisible())
            gate.set()
            self.settle()
        self.assertEqual(stops, [True])
        self.ready(p)
        # So does a new document.
        w = self.larger()
        self.assertTrue(p.open_paths([self.text]))
        self.assertIsNone(p.viewer)
        self.assertFalse(w.isVisible())
        self.ready(p)
        # It opens while a job prints, and leaves the job alone.
        slow = os.path.join(self.dir, "slow-encoder")
        _print_slow_encoder(slow)
        with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": slow}):
            p.print_btn.click()
            self.wait_for(lambda: p.message.text() == "Preparing page 1 of 2…", p)
            w = self.larger()
            self.assertEqual(w.view.image.width(), 2480)
            w.reject()
            self.assertTrue(p.printing())
            p.cancel_btn.click()
            self.wait_for(lambda: p.job is None, p)
        self.assertEqual(p.message.text(), "Cancelled.")
        # What cannot be drawn: the note says why, what is shown stays.
        with mock.patch.object(P.printjob, "make_large", side_effect=MemoryError):
            w = self.larger()
        self.assertEqual(w.note.text(), "This page cannot be shown larger: not enough memory.")
        self.assertEqual(w.view.image.width(), 480)
        with mock.patch.object(P.printjob, "make_large",
                               side_effect=D.DocumentError("the page is broken")):
            w.next_btn.click()
            self.wait_for(lambda: not w.drawing(), p)
        self.assertEqual(w.note.text(), "Cannot draw this page: the page is broken")
        self.assertIsNone(w.view.image)
        w.reject()
        # Scanned text without the encoder: the plain picture, and why.
        with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": "/nonexistent/encoder"}):
            p.scan_text.setCurrentIndex(1)
            self.ready(p)
            w = self.larger()
        self.assertEqual((w.note.text(), w.view.image.width()),
                         ("Preview without Scanned text", 2480))
        w.reject()
        # Quitting closes it, and its draw stops.
        gate.clear()
        began.clear()
        del stops[:]
        with mock.patch.object(P.printjob, "make_large", held):
            self.click(p.preview)
            w = p.viewer
            self.wait_for(began.is_set, p)
            p.shutdown(wait=False)
            self.assertIsNone(p.viewer)
            self.assertFalse(w.isVisible())
            gate.set()
            self.settle()
        self.assertEqual(stops, [True])


class PrintZoom(unittest.TestCase):
    """The preview window's zoom: previewwindow.ZoomState's math and
    ZoomView's wheel, drag, double-click and drawing (offscreen Qt)."""

    @classmethod
    def setUpClass(cls):
        cls.qapp = _print_modules()[0]
        cls.W = _print_preview_module()

    def assertStays(self, z, point, at):  # noqa: N802 - unittest naming
        x, y = z.to_view(*point)
        self.assertAlmostEqual(x, at[0], places=6)
        self.assertAlmostEqual(y, at[1], places=6)

    def test_touchscreen_pinch(self):
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QWidget
        try:
            from PySide6.QtTest import QTest
        except ImportError:
            self.skipTest("PySide6.QtTest not installed")
        # Like the preview window, with the view offset from the screen origin.
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        parent.resize(640, 780)
        v = self.W.ZoomView((2480, 3507), parent)
        v.setGeometry(80, 60, 500, 700)
        parent.show()
        self.qapp.processEvents()
        z = v.zoom
        point = z.to_content(250, 349)
        dev = QTest.createTouchDevice()
        seq = QTest.touchEvent(v, dev, False)
        seq.press(0, QPoint(190, 349), v).press(1, QPoint(310, 349), v).commit()
        for span in range(80, 201, 20):
            x = 250 + (span - 80) // 4
            a, b = QPoint(x - span, 349), QPoint(x + span, 349)
            seq.move(0, a, v).move(1, b, v).commit()
            self.qapp.processEvents()
        self.assertGreater(z.scale, 1.5 * z.fit_scale())
        self.assertStays(z, point, (280, 349))
        end = z.scale
        seq.release(0, a, v).release(1, b, v).commit()
        self.qapp.processEvents()
        self.assertAlmostEqual(z.scale, end)
        self.assertStays(z, point, (280, 349))

    def test_fit_and_limits(self):
        Z = self.W.ZoomState
        z = Z((2480, 3507), (516, 716))  # A4 at 300 dpi
        fit = min(500 / 2480, 700 / 3507)  # 8 pixels round it
        self.assertAlmostEqual(z.scale, fit)
        self.assertTrue(z.at_fit())
        self.assertAlmostEqual(z.y, 8)
        self.assertAlmostEqual(z.x, (516 - 2480 * fit) / 2)  # centred
        self.assertEqual((z.min_scale(), z.max_scale()), (fit, 2.0))
        z.zoom_by(0.5, 200, 300)  # never smaller than fit
        self.assertEqual(z.scale, fit)
        self.assertTrue(z.at_fit())
        z.zoom_by(1000, 200, 300)  # until 1 pixel of the picture is 2 of the screen
        self.assertEqual(z.scale, 2.0)
        self.assertFalse(z.at_fit())
        self.assertEqual(Z((2480, 3507), (516, 716), most=1.0).max_scale(), 1.0)  # HiDPI 2x
        small = Z((100, 50), (516, 516))  # or 4 x fit, whichever is more
        self.assertEqual((small.scale, small.max_scale()), (5.0, 20.0))

    def test_zoom_about_a_point(self):
        z = self.W.ZoomState((2480, 3507), (516, 716))
        for factor, at in ((2.0, (300, 400)), (1.7, (100, 600)), (1.5, (480, 30)),
                           (0.8, (258, 358))):
            point = z.to_content(*at)
            z.zoom_by(factor, *at)
            self.assertStays(z, point, at)
        z.zoom_to(1.0, 258, 358)
        self.assertEqual(z.scale, 1.0)

    def test_clamp(self):
        z = self.W.ZoomState((2480, 3507), (516, 716))
        x, y = z.x, z.y
        z.pan_by(50, 50)  # at fit it does not move
        self.assertEqual((z.x, z.y), (x, y))
        z.zoom_to(1.0, 258, 358)
        z.pan_by(10 ** 6, 10 ** 6)  # no gap opens at the left or the top
        self.assertEqual((z.x, z.y), (0, 0))
        z.pan_by(-10 ** 6, -10 ** 6)  # nor at the right or the bottom
        self.assertEqual((z.x, z.y), (516 - 2480, 716 - 3507))
        z.pan_by(30, 40)
        self.assertEqual((z.x, z.y), (516 - 2480 + 30, 716 - 3507 + 40))
        # narrower than the view: centred that way, moved the other
        wide = self.W.ZoomState((2480, 3507), (2000, 716))
        wide.zoom_to(0.5, 1000, 358)
        self.assertEqual(wide.x, (2000 - 1240) / 2)
        y = wide.y
        wide.pan_by(100, -20)
        self.assertEqual((wide.x, wide.y), ((2000 - 1240) / 2, y - 20))

    def test_double_click_and_resize(self):
        z = self.W.ZoomState((2480, 3507), (516, 716))
        fit = z.scale
        point = z.to_content(200, 300)
        self.assertEqual(z.double_click_scale(), 2.5 * fit)
        z.double_click(200, 300)
        self.assertAlmostEqual(z.scale, 2.5 * fit)
        self.assertStays(z, point, (200, 300))
        self.assertEqual(z.double_click_scale(), fit)
        z.double_click(10, 10)  # and back
        self.assertEqual(z.scale, fit)
        self.assertTrue(z.at_fit())
        # resized at fit: fit again
        z.resize(800, 600)
        self.assertAlmostEqual(z.scale, min(784 / 2480, 584 / 3507))
        self.assertTrue(z.at_fit())
        self.assertAlmostEqual(z.y, 8)
        # resized zoomed in: the scale and the point at the centre stay
        z.zoom_to(0.5, 400, 300)
        centre = z.to_content(400, 300)
        z.resize(1000, 900)
        self.assertEqual(z.scale, 0.5)
        self.assertStays(z, centre, (500, 450))
        self.assertFalse(z.at_fit())
        z.resize(3000, 4000)  # 0.5 is now less than fit: fit
        self.assertAlmostEqual(z.scale, min(2984 / 2480, 3984 / 3507))
        self.assertTrue(z.at_fit())
        # the device's limit changes (another screen): kept within it
        z.zoom_to(10, 1500, 2000)
        z.set_most(4.0)
        self.assertEqual(z.scale, 4 * z.fit_scale())

    def test_view(self):
        from PySide6.QtCore import QPoint, QPointF, Qt
        from PySide6.QtGui import QColor, QImage, QNativeGestureEvent, QPointingDevice, QWheelEvent
        v = self.W.ZoomView((2480, 3507))
        self.addCleanup(v.deleteLater)
        v.resize(516, 716)
        v.show()
        self.qapp.processEvents()
        z = v.zoom
        fit = z.scale
        self.assertAlmostEqual(fit, min(500 / 2480, 700 / 3507))
        self.assertEqual(v.cursor().shape(), Qt.ArrowCursor)
        # The preview (480 pixels wide) fills the same sheet, framed, on a
        # dark backdrop; a white sheet while there is no picture.
        small = QImage(480, 679, QImage.Format_RGB888)
        small.fill(QColor(200, 0, 0))
        v.set_image(small)
        shot = v.grab().toImage()
        sheet, w, h = v.sheet_rect()
        left, top = round(sheet.left()), round(sheet.top())
        self.assertEqual(shot.pixelColor(2, 2), QColor(0x30, 0x30, 0x30))
        self.assertEqual(shot.pixelColor(258, 358), QColor(200, 0, 0))
        self.assertEqual(shot.pixelColor(left - 1, 358), QColor(0x9e, 0x9e, 0x9e))
        self.assertEqual(shot.pixelColor(258, top - 1), QColor(0x9e, 0x9e, 0x9e))
        v.set_image(None)
        self.assertEqual(v.grab().toImage().pixelColor(258, 358), QColor(255, 255, 255))
        # The large picture, smaller on screen than its pixels, is smoothed:
        # 1-pixel black and white columns look grey, not striped.
        big = QImage(2480, 3507, QImage.Format_RGB32)
        big.fill(QColor(255, 255, 255))
        for x in range(0, 2480, 2):
            for y in (1000, 1001, 1002):
                big.setPixelColor(x, y, QColor(0, 0, 0))
        from PySide6.QtGui import QPainter
        p = QPainter(big)
        for x in range(0, 2480, 2):
            p.fillRect(x, 1200, 1, 1200, QColor(0, 0, 0))
        p.end()
        v.set_image(big)
        grey = v.grab().toImage().pixelColor(*map(round, z.to_view(1240, 1800)))
        self.assertTrue(90 < grey.lightness() < 170, grey.lightness())
        # A mouse wheel zooms about the cursor (3 notches double it).
        point = z.to_content(300, 400)
        self.qapp.sendEvent(v, QWheelEvent(QPointF(300, 400), QPointF(300, 400), QPoint(0, 0),
                                           QPoint(0, 360), Qt.NoButton, Qt.NoModifier,
                                           Qt.NoScrollPhase, False))
        self.assertAlmostEqual(z.scale, 2 * fit)
        self.assertStays(z, point, (300, 400))
        self.assertEqual(v.cursor().shape(), Qt.OpenHandCursor)
        # zooming on: the smooth copy is made again once it stops
        self.assertTrue(v._settle.isActive())
        stale = v.grab().toImage()  # drawn from the old copy meanwhile
        self.assertFalse(stale.isNull())
        self.assertEqual(v._cache[0][:2], (w, h))
        v._settle.stop()
        v.grab()
        self.assertEqual(v._cache[0][:2], v.sheet_rect()[1:])
        # A touchpad's wheel (pixels) moves it; with Ctrl it zooms.
        x, y = z.x, z.y
        self.qapp.sendEvent(v, QWheelEvent(QPointF(300, 400), QPointF(300, 400), QPoint(0, -30),
                                           QPoint(0, -36), Qt.NoButton, Qt.NoModifier,
                                           Qt.ScrollUpdate, False))
        self.assertEqual((z.x, z.y, z.scale), (x, y - 30, 2 * fit))
        self.qapp.sendEvent(v, QWheelEvent(QPointF(300, 400), QPointF(300, 400), QPoint(0, 30),
                                           QPoint(0, -360), Qt.NoButton, Qt.ControlModifier,
                                           Qt.ScrollUpdate, False))
        self.assertAlmostEqual(z.scale, fit)
        # Some touchpads only supply pixel deltas.
        self.qapp.sendEvent(v, QWheelEvent(QPointF(300, 400), QPointF(300, 400), QPoint(0, 40),
                                           QPoint(), Qt.NoButton, Qt.ControlModifier,
                                           Qt.ScrollUpdate, False))
        self.assertGreater(z.scale, fit)
        v.fit()
        # A touchpad's pinch zooms about the fingers.
        point = z.to_content(250, 300)
        pinch = QNativeGestureEvent(Qt.NativeGestureType.ZoomNativeGesture,
                                    QPointingDevice.primaryPointingDevice(), 2,
                                    QPointF(250, 300), QPointF(250, 300), QPointF(250, 300),
                                    0.5, QPointF())
        self.qapp.sendEvent(v, pinch)
        self.assertAlmostEqual(z.scale, 1.5 * fit)
        self.assertStays(z, point, (250, 300))
        # Dragging moves it (a closed hand meanwhile).
        x, y = z.x, z.y
        _print_mouse(self.qapp, v, "press", (300, 400))
        self.assertEqual(v.cursor().shape(), Qt.ClosedHandCursor)
        _print_mouse(self.qapp, v, "move", (290, 380))
        _print_mouse(self.qapp, v, "release", (290, 380))
        self.assertEqual((z.x, z.y), (x - 10, y - 20))
        self.assertEqual(v.cursor().shape(), Qt.OpenHandCursor)
        # A double-click goes back to fit, another zooms in 2.5x there.
        _print_mouse(self.qapp, v, "double", (200, 300))
        self.assertTrue(z.at_fit())
        point = z.to_content(200, 300)
        _print_mouse(self.qapp, v, "double", (200, 300))
        self.assertAlmostEqual(z.scale, 2.5 * fit)
        self.assertStays(z, point, (200, 300))
        # Zoomed in further than the picture's pixels: still drawn.
        v.zoom_by(100)
        self.assertEqual(z.scale, 2.0)
        self.assertFalse(v.can_zoom_in())
        shot = v.grab().toImage()
        self.assertFalse(shot.isNull())
        # resized at fit: fit again
        v.fit()
        v.resize(600, 500)
        self.qapp.processEvents()
        self.assertAlmostEqual(z.scale, min(584 / 2480, 484 / 3507))

    def test_polish(self):
        msgfmt = shutil.which("msgfmt")
        if not msgfmt:
            self.skipTest("msgfmt not installed")
        import gettext
        with tempfile.TemporaryDirectory() as tmp:
            mo = os.path.join(tmp, "pl.mo")
            subprocess.run([msgfmt, "--check", "-o", mo,
                            os.path.join(ROOT, "gui", "po", "pl.po")], check=True)
            with open(mo, "rb") as f:
                pl = gettext.GNUTranslations(f)
        self.assertEqual(pl.gettext("Page %(page)d (%(position)d of %(count)d to print)")
                         % {"page": 3, "position": 1, "count": 2},
                         "Strona 3 (1. z 2 do wydrukowania)")
        self.assertEqual(pl.gettext("Page %(page)d of %(pages)d") % {"page": 2, "pages": 4},
                         "Strona 2 z 4")
        self.assertEqual(pl.gettext("Photo %(photo)d of %(photos)d") % {"photo": 1, "photos": 3},
                         "Zdjęcie 1 z 3")
        self.assertEqual(pl.gettext("Preview: %s") % "a.pdf", "Podgląd: a.pdf")
        self.assertEqual(pl.gettext("Click the preview to see it larger"),
                         "Kliknij podgląd, aby go powiększyć")
        self.assertEqual(pl.gettext("Drawing the page…"), "Rysowanie strony…")


@unittest.skipUnless(os.path.exists(FAKE_TOOL), "make fake first")
class PrintWindow(_PrintTabHelpers, unittest.TestCase):
    """The Print tab in the window, set up as Monitor is (offscreen Qt, the
    fake tool, CUPS and the print server mocked): it prints to the selected
    printer's queue through a mocked cupsq.print_raw."""

    SERVER, URI, LABEL = Monitor.SERVER, Monitor.URI, Monitor.LABEL
    USB_QUEUE = "Ricoh_SP_112SU"
    USB_URI = "ricohsp://RICOH/SP%20112SU?serial=X000T000000"
    setUpClass = classmethod(Monitor.setUpClass.__func__)
    tearDown, wait, tool = Monitor.tearDown, Monitor.wait, Monitor.tool
    queue, configure, serve = Monitor.queue, Monitor.configure, Monitor.serve
    window, settle = Monitor.window, Monitor.settle

    def setUp(self):
        Monitor.setUp(self)
        t = os.path.dirname(self.conf)
        self.dir = t
        self.text = os.path.join(t, "notes.txt")
        _print_text_file(self.text)
        self.printed_jobs = []
        self.active_jobs = []  # active CUPS jobs, as cupsq.jobs lists them

        def print_raw(queue, path, title):
            with open(path, "rb") as f:
                self.printed_jobs.append((queue, title, f.read()))
            job = 41 + len(self.printed_jobs)
            self.active_jobs.append({"job-id": job, "job-name": title,
                                "job-originating-user-name": "me",
                                "job-state": 3})
            return job
        self.cancelled_jobs = []
        for patch in (
                mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": ENCODER}),
                mock.patch.object(self.app.cupsq, "print_raw", print_raw),
                mock.patch.object(self.app.cupsq, "cancel_raw",
                                  self.cancelled_jobs.append),
                mock.patch.object(self.app.cupsq, "jobs",
                                  lambda name, *a: [] if a else
                                  list(self.active_jobs))):
            patch.start()
            self.addCleanup(patch.stop)

    def usb_printer(self):
        self.usb = self.tool("list")["printers"]
        self.qs = [self.queue(self.USB_QUEUE, self.USB_URI)]

    def test_print_tab_in_the_window(self):
        self.usb_printer()
        self.serve()
        win = self.window()
        self.assertEqual([win.tabs.tabText(i) for i in range(win.tabs.count())],
                         ["Status", "Job Log", "User Tool", "Print Defaults",
                          "System Info", "Scan", "Print"])
        p = win.print_panel
        self.assertEqual(p.queue.name, self.USB_QUEUE)
        self.assertEqual(p.target_note.text(), "Queue: " + self.USB_QUEUE)
        # ricoh-monitor FILE...: the Print tab with the file
        win.open_files([self.text])
        self.assertIs(win.tabs.currentWidget(), p)
        self.ready(p)
        self.printed(p)
        self.assertEqual(p.message.text(), "Sent to CUPS as job 42 (2 pages).")
        queue, title, data = self.printed_jobs[0]
        self.assertEqual((queue, title), (self.USB_QUEUE, "notes.txt"))
        _, pages, _ = _print_stream_dots(data)
        self.assertEqual(len(pages), 2)
        # The Status tab lists it (and can cancel it); the tab's Cancel
        # stays while CUPS has the job.
        self.wait(lambda: win.jobs_table.rowCount() == 1)
        self.assertEqual(win.jobs_table.item(0, 0).text(), "42")
        self.assertEqual(p.cancel_btn.text(), "Cancel job")
        self.active_jobs.clear()  # printed
        win.refresh_queue()
        self.wait(lambda: not p.cancel_btn.isVisibleTo(p))
        # The queue goes: Print is off, and the tab says why.
        self.qs = []
        win._tick()
        self.wait(lambda: p.queue is None)
        self.assertFalse(p.print_btn.isEnabled())
        self.assertEqual(p.target_note.text(), "This printer has no CUPS "
                         "queue: run install.sh, or connect a print server "
                         "(Print server…).")
        # CUPS cannot be asked (no pycups here): that is the reason given
        with mock.patch.object(self.app.cupsq, "available", lambda: False), \
                mock.patch.object(self.app.cupsq, "cups", None):
            win._tick()
            self.wait(lambda: p.cups_problem is not None)
        self.assertEqual(p.target_note.text(), "The CUPS queues cannot be read: "
                         "pycups (the python3-cups package) is not installed.")
        self.assertEqual((self.warnings, self.cancelled_jobs), ([], []))

    def test_not_while_the_printer_scans(self):
        app = self.app
        self.usb_printer()
        self.configure(self.SERVER)
        self.qs.append(self.queue())  # the print server's printer here
        self.serve(busy="scanning")
        win = self.window()
        p = win.print_panel
        win.open_files([self.text])
        self.ready(p)
        self.assertEqual(p.queue.name, self.USB_QUEUE)
        sp = win.scan_panel
        sp.scanners = [{"name": "ricoh2:libusb:001:005", "bus": 1,
                        "address": 5, "host": None, "vendor": "RICOH"},
                       {"name": "net:192.168.88.7:ricoh2:libusb:001:004",
                        "bus": None, "address": None, "host": "192.168.88.7",
                        "vendor": "RICOH"}]
        usb, server = win.printers
        # This app scans on the USB printer: not printed there meanwhile.
        with mock.patch.object(sp, "scanning", return_value=True), \
                mock.patch.object(sp, "scan_device", sp.scanners[0]["name"]):
            self.assertTrue(win.scanning_on(usb))
            self.assertFalse(win.scanning_on(server))
            win._scan_busy(True)
            self.assertFalse(p.print_btn.isEnabled())
            self.assertEqual(p.target_note.text(),
                             "Wait until the scan has finished.")
        with mock.patch.object(sp, "scanning", return_value=True), \
                mock.patch.object(sp, "scan_device", sp.scanners[1]["name"]):
            self.assertEqual((win.scanning_on(usb), win.scanning_on(server)),
                             (False, True))
        win._scan_busy(False)  # the scan ended
        self.assertTrue(p.print_btn.isEnabled())
        # The print server's scanner is in use: asked before printing there.
        win.selector.setCurrentIndex(1)
        self.assertEqual(p.queue.name, self.SERVER["local"])
        p.print_btn.click()
        self.assertEqual(p.message.text(), "Asking the print server at "
                         "192.168.88.7 whether its scanner is in use…")
        self.assertFalse(p.print_btn.isEnabled())
        self.wait(lambda: not p.checking)
        self.assertEqual(p.message.text(), "The scanner of the print server "
                         "at 192.168.88.7 is in use: print when the scan has "
                         "finished.")
        self.assertEqual(self.printed_jobs, [])
        self.assertTrue(p.print_btn.isEnabled())
        # Printing there: the job goes into its queue.
        self.serve(busy="printing")
        self.printed(p)
        self.assertEqual([j[:2] for j in self.printed_jobs],
                         [(self.SERVER["local"], "notes.txt")])

    def test_no_scan_where_the_print_tab_prints(self):
        # The Scan tab does not scan a printer the Print tab prepares a job
        # for (a scan resets the printer: the job would break off), on USB
        # or through a print server, and says why.
        self.usb_printer()
        self.configure(self.SERVER)
        self.qs.append(self.queue())  # the print server's printer here
        self.serve()
        win = self.window()
        p, sp = win.print_panel, win.scan_panel
        usb_dev = "ricoh2:libusb:001:005"
        net_dev = "net:192.168.88.7:ricoh2:libusb:001:004"
        sp.scanners = [{"name": usb_dev, "bus": 1, "address": 5, "host": None,
                        "vendor": "RICOH"},
                       {"name": net_dev, "bus": None, "address": None,
                        "host": "192.168.88.7", "vendor": "RICOH"}]
        sp.folder_edit.setText(self.dir)
        win.open_files([self.text])
        self.ready(p)
        slow = os.path.join(self.dir, "slow-encoder")
        _print_slow_encoder(slow)
        saved = tempfile.tempdir
        tempfile.tempdir = self.dir
        self.addCleanup(setattr, tempfile, "tempdir", saved)

        def scan(dev):
            """The Scan tab's Scan pressed for `dev`: whether it scanned."""
            with mock.patch.object(sp.device_box, "currentData", return_value=dev), \
                    mock.patch.object(self.app.scanner, "scanimage_path",
                                      return_value="/bin/true"), \
                    mock.patch.object(sp, "_scan") as started:
                sp.dev_ready = True
                sp.start()
                self.wait(lambda: not sp.checking)
            return started.called
        refused = ("The Print tab is printing on this printer: scan when the "
                   "job has finished.")
        for index, there, elsewhere in ((0, usb_dev, net_dev), (1, net_dev, usb_dev)):
            win.selector.setCurrentIndex(index)
            self.ready(p)
            with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": slow}):
                p.print_btn.click()
                self.wait(lambda: p.message.text().startswith("Preparing page 1"))
                self.assertEqual((win.printing_on(there), win.printing_on(elsewhere)),
                                 (True, False))
                self.assertFalse(scan(there))
                self.assertEqual(sp.message.text(), refused)
                self.assertTrue(scan(elsewhere))
                p.cancel_btn.click()
                self.wait(lambda: p.job is None)
            self.assertTrue(scan(there))
        self.assertEqual((self.printed_jobs, self.warnings), ([], []))

    def test_quit_while_printing(self):
        self.usb_printer()
        self.serve()
        win = self.window()
        p = win.print_panel
        win.open_files([self.text])
        self.ready(p)
        slow = os.path.join(self.dir, "slow-encoder")
        _print_slow_encoder(slow)
        saved = tempfile.tempdir
        tempfile.tempdir = self.dir
        self.addCleanup(setattr, tempfile, "tempdir", saved)
        with mock.patch.dict(os.environ, {"RICOH_SP1XX_ENCODE": slow}):
            p.print_btn.click()
            self.wait(lambda: p.message.text().startswith("Preparing page 1"))
            job = p.job
            # The job is cancelled first: the Scan tab's shutdown may wait
            # for the workers, and the job would then go to CUPS.
            scan_shutdown, order = win.scan_panel.shutdown, []
            with mock.patch.object(win.scan_panel, "shutdown",
                                   lambda: order.append(job.cancelled) or scan_shutdown()):
                start = time.monotonic()
                win.quitting_now()
            self.assertLess(time.monotonic() - start, 10)
            self.assertEqual(order, [True])
        self.settle()
        self.assertIsNone(p.job)
        self.assertEqual(self.printed_jobs, [])
        self.assertEqual(self.leftovers(self.dir), [])

    def test_command_line(self):
        app = self.app
        here = os.getcwd()
        self.assertEqual(app.file_args(["a.pdf", "-v", "file:///tmp/b%20c.txt",
                                        "file://localhost/tmp/d.txt",
                                        "file://elsewhere/tmp/e.txt",
                                        "file:///tmp/caf%E9.txt", "--", "-x.txt"]),
                         [os.path.join(here, "a.pdf"), "/tmp/b c.txt", "/tmp/d.txt",
                          os.fsdecode(b"/tmp/caf\xe9.txt"), os.path.join(here, "-x.txt")])
        self.assertEqual(app.file_args([]), [])
        argv = ["prog", "-style", "fusion", "r\udce9sum\udce9.pdf", "x.txt"]
        safe = app.qt_argv(argv)
        self.assertEqual(safe[3], "r\ufffdsum\ufffd.pdf")
        self.assertEqual(app.kept_args(argv, safe, ["prog", safe[3], "x.txt"]),
                         ["prog", "r\udce9sum\udce9.pdf", "x.txt"])
        # main(): Qt takes its options, the window gets the files as named
        # (PySide crashed on an argument that is not UTF-8)
        driver = (
            "import json, os, sys\n"
            "sys.path.insert(0, %r)\n"
            "from ricoh_monitor import app\n"
            "from PySide6.QtCore import QTimer\n"
            "got = []\n"
            "class Window:\n"
            "    def show(self):\n"
            "        QTimer.singleShot(0, app.QApplication.quit)\n"
            "    def open_files(self, paths):\n"
            "        got.extend(paths)\n"
            "    def quitting_now(self):\n"
            "        pass\n"
            "app.MainWindow = Window\n"
            "rc = app.main()\n"
            "print(json.dumps([[os.fsencode(f).decode('latin-1') for f in got], rc]))\n"
            % os.path.join(ROOT, "gui"))
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run([sys.executable, "-I", "-c", driver, "-platform", "offscreen",
                                b"r\xe9sum\xe9.pdf", "file://localhost/tmp/a%20b.pdf",
                                "file:///tmp/caf%E9.txt", "-v", "--", "-x.txt"],
                               capture_output=True, cwd=tmp, timeout=120,
                               env=dict(os.environ, RICOH_MONITOR_CONFIG=os.path.join(tmp, "c.ini")))
            self.assertEqual(r.returncode, 0, r.stderr)
            files = [os.path.join(os.fsencode(tmp), b"r\xe9sum\xe9.pdf"), b"/tmp/a b.pdf",
                     b"/tmp/caf\xe9.txt", os.path.join(os.fsencode(tmp), b"-x.txt")]
            self.assertEqual(json.loads(r.stdout), [[f.decode("latin-1") for f in files], 0])
        with open(os.path.join(ROOT, "gui", "ricoh-monitor.desktop")) as f:
            self.assertIn("Exec=ricoh-monitor %F\n", f.read())


if __name__ == "__main__":
    if not os.path.exists(ENCODER):
        sys.exit("build first: make")
    unittest.main(verbosity=2)
