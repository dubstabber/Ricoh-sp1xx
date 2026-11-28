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
                                   "FAKESCAN_A_DELAY", "FAKESCAN_RICOH2"]:
            os.environ.pop(k, None)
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

    def test_loose_queue_binds_to_the_only_unbound_printer(self):
        a = {"serial": "A", "connected": True}
        b = {"serial": "B", "connected": True}
        qa = types.SimpleNamespace(name="qa", serial="A")
        loose = types.SimpleNamespace(name="usb", serial=None)
        # B is the one printer without a queue: the loose queue is B's.
        self.assertIs(self.queue_of([a, b], [qa, loose], b), loose)
        self.assertIs(self.queue_of([a, b], [qa, loose], a), qa)
        # Two unbound printers: ambiguous, so neither gets it.
        self.assertIsNone(self.queue_of([a, b], [loose], a))
        self.assertIsNone(self.queue_of([a, b], [loose], b))
        self.assertIs(self.queue_of([a], [loose], a), loose)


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


if __name__ == "__main__":
    if not os.path.exists(ENCODER):
        sys.exit("build first: make")
    unittest.main(verbosity=2)
