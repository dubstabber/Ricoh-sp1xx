#!/usr/bin/env python3
"""Parse and verify a Ricoh DDST print stream.

Checks the structure against the Windows driver (re/notes/print-stream.md),
decodes each page's JBIG data with jbgtopbm and recomputes DOTCOUNT.

Usage: ddst_decode.py STREAM [--pbm-dir DIR] [--quiet]
Exit status is non-zero if the stream is malformed.
"""
import argparse
import os
import struct
import subprocess
import sys
import tempfile

UEL = b"\x1b%-12345X"


class StreamError(Exception):
    pass


def parse(data):
    """Return (job_header dict, pages list, trailer ok)."""
    pos = 0
    if not data.startswith(UEL + b"@PJL\r\n"):
        raise StreamError("stream does not start with UEL @PJL")
    pos = len(UEL) + 6
    job = {}
    pages = []
    page = None
    expect_image = 0
    flip_pending = False
    ended = False

    def line():
        nonlocal pos
        end = data.find(b"\r\n", pos)
        if end < 0:
            raise StreamError("unterminated PJL line at %d" % pos)
        text = data[pos:end].decode("ascii")
        pos = end + 2
        return text

    while pos < len(data):
        if data.startswith(UEL, pos):
            if not ended:
                raise StreamError("UEL before EOJ")
            if data[pos + len(UEL):] != b"\r\n":
                raise StreamError("garbage after final UEL")
            return job, pages, True
        text = line()
        if not text.startswith("@PJL"):
            raise StreamError("non-PJL line %r" % text[:40])
        if text == "@PJL EOJ":
            if page is not None:
                raise StreamError("EOJ inside a page")
            ended = True
            continue
        if not text.startswith("@PJL SET "):
            raise StreamError("unexpected %r" % text)
        key, _, value = text[9:].partition("=")
        if key == "MANUALDUPLEX":
            if value != "FLIPSIDE" or page is not None:
                raise StreamError("bad MANUALDUPLEX placement")
            flip_pending = True
        elif key == "PAGESTATUS" and value == "START":
            if page is not None:
                raise StreamError("nested PAGESTATUS=START")
            page = {"fields": {}, "chunks": [], "flip": flip_pending}
            flip_pending = False
        elif key == "PAGESTATUS" and value == "END":
            if page is None:
                raise StreamError("END without START")
            pages.append(page)
            page = None
        elif page is None:
            if pages:
                raise StreamError("job field %s after pages" % key)
            job[key] = value
        elif key == "IMAGELEN":
            n = int(value)
            chunk = data[pos:pos + n]
            if len(chunk) != n:
                raise StreamError("truncated image chunk")
            page["chunks"].append(chunk)
            pos += n
        else:
            page["fields"][key] = value
    raise StreamError("missing final UEL")


def parse_pbm(pbm):
    """Return (width, height, packed bits) of a raw P4 PBM."""
    if pbm[:2] != b"P4":
        raise StreamError("not a P4 PBM")
    pos, values = 2, []
    while len(values) < 2:
        while pbm[pos:pos + 1].isspace():
            pos += 1
        if pbm[pos:pos + 1] == b"#":
            pos = pbm.index(b"\n", pos) + 1
            continue
        start = pos
        while pbm[pos:pos + 1].isdigit():
            pos += 1
        values.append(int(pbm[start:pos]))
    return values[0], values[1], pbm[pos + 1:]


def check_page(index, page, pbm_dir, problems):
    f = page["fields"]
    order = ["COPIES", "MEDIASOURCE", "MEDIATYPE", "PAPER", "PAPERWIDTH",
             "PAPERLENGTH", "RESOLUTION"]
    keys = [k for k in f if k not in ("DOTCOUNT", "PURPOSE")]
    if keys != order:
        problems.append("page %d: field order %s" % (index, keys))
    chunks = page["chunks"]
    if not chunks:
        problems.append("page %d: no image data" % index)
        return None
    if len(chunks[0]) > 65556 or any(len(c) > 65536 for c in chunks[1:]):
        problems.append("page %d: chunk sizes %s" % (index,
                                                   [len(c) for c in chunks]))
    jbig = b"".join(chunks)
    dl, d, p, _, xd, yd, l0, mx, my, order_b, options = struct.unpack(
        ">BBBBIIIBBBB", jbig[:20])
    if (dl, d, p, mx, my, order_b, options, l0) != (0, 0, 1, 0, 0, 3, 0x48, 128):
        problems.append("page %d: BIH %s" % (index, jbig[:20].hex()))
    if xd != int(f["PAPERWIDTH"]) or yd != int(f["PAPERLENGTH"]):
        problems.append("page %d: BIH %dx%d vs PJL %sx%s" % (
            index, xd, yd, f["PAPERWIDTH"], f["PAPERLENGTH"]))
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "p.jbg")
        dst = os.path.join(tmp, "p.pbm")
        with open(src, "wb") as fh:
            fh.write(jbig)
        r = subprocess.run(["jbgtopbm", src, dst], capture_output=True)
        if r.returncode != 0:
            problems.append("page %d: jbgtopbm failed: %s" % (
                index, r.stderr.decode(errors="replace").strip()))
            return None
        with open(dst, "rb") as fh:
            pbm = fh.read()
    w, h, bits = parse_pbm(pbm)
    stride = (w + 7) // 8
    dots = 0
    for y in range(h):
        row = bits[y * stride:(y + 1) * stride]
        dots += sum(bin(b).count("1") for b in row)
    if dots != int(f.get("DOTCOUNT", -1)):
        problems.append("page %d: DOTCOUNT %s, decoded %d" % (
            index, f.get("DOTCOUNT"), dots))
    if pbm_dir:
        os.makedirs(pbm_dir, exist_ok=True)
        with open(os.path.join(pbm_dir, "page-%03d.pbm" % index), "wb") as fh:
            fh.write(pbm)
    return dots


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stream")
    ap.add_argument("--pbm-dir")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    with open(a.stream, "rb") as fh:
        data = fh.read()
    try:
        job, pages, _ = parse(data)
    except StreamError as e:
        print("MALFORMED:", e)
        return 1
    problems = []
    expected_job = ["TIMESTAMP", "FILENAME", "COMPRESS", "USERNAME", "COVER",
                    "HOLD"]
    if list(job) != expected_job:
        problems.append("job fields %s" % list(job))
    if not a.quiet:
        print("job:", job)
    for i, page in enumerate(pages, 1):
        dots = check_page(i, page, a.pbm_dir, problems)
        if not a.quiet:
            f = page["fields"]
            print("page %d:%s %s %sx%s @%s %s/%s copies=%s dots=%s chunks=%s%s" % (
                i, " [FLIPSIDE]" if page["flip"] else "", f.get("PAPER"),
                f.get("PAPERWIDTH"), f.get("PAPERLENGTH"), f.get("RESOLUTION"),
                f.get("MEDIASOURCE"), f.get("MEDIATYPE"), f.get("COPIES"),
                dots, [len(c) for c in page["chunks"]],
                " PURPOSE=" + f["PURPOSE"] if "PURPOSE" in f else ""))
    for p in problems:
        print("PROBLEM:", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
