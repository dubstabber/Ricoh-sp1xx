#!/usr/bin/env python3
"""Dump the private DEVMODE option table and PJL lookup tables of rxeg2io.dll.

Usage: dump_io_options.py [path/to/rxeg2io.dll]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pe import PE  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT = os.path.join(HERE, "..", "extracted", "printer", "rxeg2io.dll")


def main():
    p = PE(sys.argv[1] if len(sys.argv) > 1 else DEFAULT)
    print("# Private option table (0x40a20000, 64-byte entries)")
    a = 0x40a20000
    while a < 0x40a20e40:
        t, name = p.u32(a), p.ptr(a + 8)
        if 0 < t < 8 and p.base < name < p.base + 0x40000:
            print("  type=%d %-34s off=0x%03x size=%-3d keyword=%s" % (
                t, p.cstr(name), p.u32(a + 16), p.u32(a + 24),
                p.cstr(p.ptr(a + 32))))
            a += 64
        else:
            a += 8
    print("# MEDIATYPE (0x40a20ec0)")
    for i in range(9):
        e = 0x40a20ec0 + 16 * i
        print("  %-16s -> %s" % (p.cstr(p.ptr(e)), p.cstr(p.ptr(e + 8))))
    print("# MEDIASOURCE (0x40a20f50)")
    for i in range(3):
        e = 0x40a20f50 + 16 * i
        print("  %3d -> %s" % (p.u32(e), p.cstr(p.ptr(e + 8))))
    print("# PAPER (0x40a20f80), 1/1000 inch")
    for i in range(15):
        e = 0x40a20f80 + 16 * i
        print("  %5d x %5d -> %s" % (p.u32(e), p.u32(e + 4), p.cstr(p.ptr(e + 8))))


if __name__ == "__main__":
    main()
