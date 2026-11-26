#!/usr/bin/env python3
"""Parse Monotype IME halftone screens ("tHsG" .HFT resources).

Layout (little endian):
  0  char[4] 'tHsG'
  4  u32     plane count N
  8  N x { u16 plane, u16 one, u32 offset, u32 size }
  at offset: u16 width, u16 height, u16 ?, u16 ?, then width*height
             threshold bytes, row-major.
"""
import struct
import sys


def parse(data):
    assert data[:4] == b"tHsG", "not a tHsG halftone"
    n = struct.unpack_from("<I", data, 4)[0]
    planes = []
    for i in range(n):
        plane, one, off, size = struct.unpack_from("<HHII", data, 8 + 12 * i)
        w, h, a, b = struct.unpack_from("<HHHH", data, off)
        cells = data[off + 8: off + 8 + w * h]
        assert len(cells) == w * h and size == 8 + w * h
        planes.append(dict(plane=plane, width=w, height=h, a=a, b=b,
                           cells=cells))
    return planes


if __name__ == "__main__":
    for path in sys.argv[1:]:
        for p in parse(open(path, "rb").read()):
            c = p["cells"]
            print(f"{path}: plane {p['plane']} {p['width']}x{p['height']} "
                  f"({p['a']},{p['b']}) min={min(c)} max={max(c)} "
                  f"distinct={len(set(c))}")
