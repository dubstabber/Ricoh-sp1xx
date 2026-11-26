#!/usr/bin/env python3
"""Print-and-scan tone calibration for Ricoh SP 1xx printers.

  calibration.py make OUT.prn [--uncorrected]
      Build a calibration page (21-step ramps for each halftone) as a DDST
      print stream; send it with: lp -d QUEUE -o raw OUT.prn
  calibration.py measure [--uncorrected] SCAN.pnm OUT.json
      Measure a 600 dpi grey scan of the printed page (scanimage --mode Gray
      --resolution 600 --format=pnm). OUT.json has the format read by
      tools/make-dotgain.py (11-point ramps resampled from the 21 steps).

With `make` the rows use tone correction (to verify it); --uncorrected
prints raw screens (to measure dot gain for new curves).
Needs numpy and Pillow; uses build/ddst-encode and tests/ddst_decode.py.
"""
import argparse
import json
import os
import subprocess
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import ddst_decode  # noqa: E402

W, H = 4961, 7016           # A4 at 600 dpi (vendor rounding)
STEPS = 21                  # 0, 5, ..., 100 %
X0, PITCH, PW = 15.0, 8.5, 8.0   # mm
Y0, ROW, PH = 50.0, 32.0, 16.0   # mm
ROWS = [("Photo", True), ("Text", True), ("Graphics", True),
        ("Diffusion", True), ("Photo", False)]


def px(mm):
    return int(round(mm / 25.4 * 600))


def encoder():
    return os.environ.get("DDST_ENCODE", os.path.join(ROOT, "build", "ddst-encode"))


def render_row(row, mode, corrected):
    """Bilevel bitmap (bool H x W) of one ramp row through the real encoder."""
    g = np.full((H, W), 255, np.uint8)
    top = px(Y0 + ROW * row)
    for k in range(STEPS):
        x = px(X0 + k * PITCH)
        g[top:top + px(PH), x:x + px(PW)] = int(round(255 * (1 - k / (STEPS - 1))))
    args = [encoder(), "-h", mode] + ([] if corrected else ["-N"])
    pgm = b"P5\n%d %d\n255\n" % (W, H) + g.tobytes()
    stream = subprocess.run(args, input=pgm, capture_output=True, check=True).stdout
    _, pages, _ = ddst_decode.parse(stream)
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        problems = []
        ddst_decode.check_page(1, pages[0], tmp, problems)
        if problems:
            raise SystemExit("; ".join(problems))
        with open(os.path.join(tmp, "page-001.pbm"), "rb") as f:
            w, h, bits = ddst_decode.parse_pbm(f.read())
    return np.unpackbits(np.frombuffer(bits, np.uint8).reshape(h, (w + 7) // 8),
                         axis=1)[:, :w].astype(bool)


def labels(uncorrected):
    ps = ["%!PS", "/mm { 72 mul 25.4 div } def",
          "/F { findfont exch scalefont setfont } def",
          "<< /PageSize [595 842] >> setpagedevice 0 setgray",
          "16 /Helvetica-Bold F 15 mm 272 mm moveto (ricoh-sp1xx calibration page) show",
          "9 /Helvetica F 15 mm 265 mm moveto (21 steps 0-100 %% per row. "
          "Scan at 600 dpi grey and run: calibration.py measure) show"]
    for r, (mode, corr) in enumerate(ROWS):
        text = "%s%s" % (mode, "" if corr and not uncorrected else " (raw screen)")
        y = 297 - (Y0 + ROW * r) + 2
        ps.append("10 /Helvetica-Bold F 15 mm %.1f mm moveto (%s) show" % (y, text))
    ps.append("showpage")
    r = subprocess.run(["gs", "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE",
                        "-sDEVICE=pbmraw", "-r600", "-o", "-", "-"],
                       input="\n".join(ps).encode(), capture_output=True, check=True)
    w, h, bits = ddst_decode.parse_pbm(r.stdout)
    arr = np.unpackbits(np.frombuffer(bits, np.uint8).reshape(h, (w + 7) // 8),
                        axis=1)[:, :w].astype(bool)
    out = np.zeros((H, W), bool)
    hh, ww = min(H, arr.shape[0]), min(W, arr.shape[1])
    out[:hh, :ww] = arr[:hh, :ww]
    return out


def cmd_make(a):
    page = labels(a.uncorrected)
    for r, (mode, corr) in enumerate(ROWS):
        page |= render_row(r, mode, corr and not a.uncorrected)
    pbm = b"P4\n%d %d\n" % (W, H) + np.packbits(page, axis=1).tobytes()
    title = "ricoh-sp1xx calibration" + (" (raw)" if a.uncorrected else "")
    stream = subprocess.run([encoder(), "-h", "Threshold", "-T", title],
                            input=pbm, capture_output=True, check=True).stdout
    with open(a.out, "wb") as f:
        f.write(stream)
    print("wrote", a.out)


def load_pnm(path):
    data = open(path, "rb").read()
    fields, pos = [], 0
    while len(fields) < 4:
        end = data.index(b"\n", pos)
        line = data[pos:end]
        pos = end + 1
        if not line.startswith(b"#"):
            fields += line.split()
    w = int(fields[1])
    pixels = np.frombuffer(data[pos:], np.uint8)
    rows = len(pixels) // w      # the ricoh2 backend may deliver a few rows short
    return pixels[:rows * w].reshape(rows, w).astype(float)


def cmd_measure(a):
    img = load_pnm(a.scan)
    mmf = lambda p: p / 600 * 25.4  # noqa: E731
    # Anchor: right edge and top of the darkest (100 %) patch of row 0.
    band = img[px(Y0 - 25):px(Y0 + 30), :]
    cols = np.where((band < 110).sum(axis=0) > px(PH * 0.6))[0]
    if not len(cols):
        raise SystemExit("could not find the calibration patches in the scan")
    right = mmf(cols.max())
    xl = right - PW * 0.7
    sub = img[px(Y0 - 25):px(Y0 + 30), px(xl):px(right - 0.5)]
    rows = np.where((sub < 110).sum(axis=1) > px(PW * 0.4))[0]
    top = mmf(rows.min() + px(Y0 - 25))
    ox = right - (X0 + (STEPS - 1) * PITCH + PW)
    oy = top - Y0
    white = float(np.median(img[px(oy + 240):px(oy + 250), px(ox + 20):px(ox + 190)]))
    grey = {}
    for r, (mode, corr) in enumerate(ROWS):
        vals = []
        for k in range(STEPS):
            x = ox + X0 + k * PITCH
            y = oy + Y0 + ROW * r
            vals.append(float(img[px(y + 3):px(y + PH - 3),
                                  px(x + 1.5):px(x + PW - 1.5)].mean()))
        raw = a.uncorrected or not corr
        grey["%s%s" % (mode, " raw" if raw else "")] = vals
    black = float(np.mean([v[-1] for v in grey.values()]))
    doc = {"description": "Calibration page scan (%s)" % os.path.basename(a.scan),
           "paper_white": white, "solid_black": black,
           "input_percent": [round(100 * k / (STEPS - 1), 1) for k in range(STEPS)],
           "scan_grey": {k: [round(x, 2) for x in v] for k, v in grey.items()},
           "origin_mm": [round(ox, 2), round(oy, 2)]}
    # 11-point view for tools/make-dotgain.py
    doc["scan_grey_11"] = {k: v[::2] for k, v in doc["scan_grey"].items()}
    with open(a.out, "w") as f:
        json.dump(doc, f, indent=1)
    print("origin %.2f,%.2f mm  white %.1f  black %.1f" % (ox, oy, white, black))
    print("%-14s" % "input %", " ".join("%4d" % p for p in range(0, 101, 10)))
    for k, v in grey.items():
        dark = [100 * (white - x) / (white - black) for x in v[::2]]
        print("%-14s" % k, " ".join("%4.0f" % d for d in dark))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make")
    m.add_argument("out")
    m.add_argument("--uncorrected", action="store_true")
    s = sub.add_parser("measure")
    s.add_argument("--uncorrected", action="store_true",
                   help="the page was made with make --uncorrected")
    s.add_argument("scan")
    s.add_argument("out")
    a = ap.parse_args()
    cmd_make(a) if a.cmd == "make" else cmd_measure(a)


if __name__ == "__main__":
    main()
