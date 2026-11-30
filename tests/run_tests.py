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


if __name__ == "__main__":
    if not os.path.exists(ENCODER):
        sys.exit("build first: make")
    unittest.main(verbosity=2)
