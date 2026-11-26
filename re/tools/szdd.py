#!/usr/bin/env python3
"""Expand MS-DOS COMPRESS.EXE (SZDD) files, e.g. Windows driver ``*.dl_``.

Usage: szdd.py OUTDIR FILE...   (the missing last character is restored)
"""
import os
import struct
import sys

MAGIC = b"SZDD\x88\xf0\x27\x33"


def expand(data: bytes) -> bytes:
    if data[:8] != MAGIC or data[8:9] != b"A":
        raise ValueError("not an SZDD (mode A) file")
    size = struct.unpack_from("<I", data, 10)[0]
    window = bytearray(b" " * 4096)
    pos = 4096 - 16
    out = bytearray()
    i = 14
    n = len(data)
    while i < n and len(out) < size:
        ctrl = data[i]
        i += 1
        for bit in range(8):
            if i >= n or len(out) >= size:
                break
            if ctrl & (1 << bit):
                b = data[i]
                i += 1
                out.append(b)
                window[pos] = b
                pos = (pos + 1) & 0xFFF
            else:
                if i + 1 >= n:
                    break
                lo, hi = data[i], data[i + 1]
                i += 2
                mpos = lo | ((hi & 0xF0) << 4)
                mlen = (hi & 0x0F) + 3
                for k in range(mlen):
                    b = window[(mpos + k) & 0xFFF]
                    out.append(b)
                    window[pos] = b
                    pos = (pos + 1) & 0xFFF
    return bytes(out[:size])


def main(argv):
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    outdir = argv[1]
    os.makedirs(outdir, exist_ok=True)
    for path in argv[2:]:
        data = open(path, "rb").read()
        name = os.path.basename(path)
        if data[:8] != MAGIC:
            continue
        last = chr(data[9]) if data[9] else ""
        if name.endswith("_"):
            name = name[:-1] + last
        out = expand(data)
        with open(os.path.join(outdir, name), "wb") as f:
            f.write(out)
        print(f"{path} -> {name} ({len(out)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
