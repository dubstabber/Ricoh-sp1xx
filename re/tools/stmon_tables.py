#!/usr/bin/env python3
"""Dump the static data tables of Ricoh Smart Organizing Monitor v1.03
(RXEG_STMON.exe, English x86, SHA-256 da1acb27...de3ad).

    python3 -I stmon_tables.py RXEG_STMON.exe string.txt [table ...]

tables: models status reqs flags statusreq all  (default: all)

string.txt is the UTF-16LE "id<TAB>text" dump of the string table
(re/extracted/utility/rsrc_en/.rsrc/1028/string.txt).  Addresses are the
ones established in re/notes/status-monitor-protocol.md.
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pe import PE  # noqa: E402

MODEL_TABLE = 0x431068      # 9 x 172-byte model records
MODEL_SIZE = 172
STATUS_REQ = 0x431674       # 3 x 8-byte "status channel" requests
STATUS_TABLE = 0x431690     # 144-byte status records, code "" terminates
STATUS_SIZE = 144
REQ_TABLE = 0x4353A0        # 16-byte vendor request descriptors, id 0xff ends
FLAG_TABLE = 0x4356C0       # 12-byte {group, flag, request id} triples

MODEL_CLASS = {1: "printer", 2: "SU (print+scan)", 0x10: "SF (print+scan+fax)"}
ACCESS = {0: "R", 1: "W", 2: "RW", 3: "end"}


def load_strings(path):
    s = {}
    if not path:
        return s
    txt = open(path, "rb").read().decode("utf-16-le")
    for line in txt.splitlines():
        if "\t" in line:
            k, v = line.split("\t", 1)
            if k.strip().isdigit():
                s[int(k)] = v
    return s


def models(p, S):
    print("# model table @0x%x (%d-byte records)" % (MODEL_TABLE, MODEL_SIZE))
    va = MODEL_TABLE
    i = 0
    while va + MODEL_SIZE <= STATUS_REQ:
        name = p.read(va, 40).split(b"\0")[0].decode()
        short = p.read(va + 0x28, 32).split(b"\0")[0].decode()
        f48, f4c, f50 = struct.unpack("<III", p.read(va + 0x48, 12))
        hw = p.read(va + 0x54, 30).split(b"\0")[0].decode()
        hwmi = p.read(va + 0x72, 30).split(b"\0")[0].decode()
        rest = struct.unpack("<7I", p.read(va + 0x90, 28))
        cls = rest[6]
        print("%d @0x%x %-20s %-9s +48=%d +4c=%d +50=%d hwid=%s hwid_mi=%s "
              "+90..a4=%s class=0x%x (%s)" % (
                  i, va, name, short, f48, f4c, f50, hw, hwmi,
                  list(rest[:6]), cls, MODEL_CLASS.get(cls, "?")))
        va += MODEL_SIZE
        i += 1


def statusreq(p, S):
    print("# status-channel requests @0x%x {u8 bRequest,u8 pad,u16 wValue,"
          "u16 wIndex,u16 wLength}" % STATUS_REQ)
    for i in range(3):
        b, pad, wv, wi, wl = struct.unpack("<BBHHH", p.read(STATUS_REQ + 8 * i, 8))
        print("%d bRequest=0x%02x wValue=0x%04x wIndex=0x%04x wLength=%d"
              % (i, b, wv, wi, wl))


def status(p, S):
    print("# status records @0x%x (%d bytes): code[128], title, detail, "
          "model-mask, bmp main, bmp overlay x3, tray icon" %
          (STATUS_TABLE, STATUS_SIZE))
    va = STATUS_TABLE
    i = 0
    while True:
        code = p.read(va, 128).split(b"\0")[0].decode()
        if not code:
            break
        t, d, mask, b0, b1, b2, b3, ic = struct.unpack("<8H", p.read(va + 128, 16))
        print("%3d @0x%x %s title=%d [%s] detail=%d [%s] mask=0x%x bmp=%d "
              "ovl=%d,%d,%d icon=%d" % (
                  i, va, code, t, S.get(t, ""), d,
                  S.get(d, "").replace("\\n", " / ")[:70], mask, b0, b1, b2,
                  b3, ic))
        va += STATUS_SIZE
        i += 1


def reqs(p, S):
    print("# vendor request table @0x%x {u32 id,u32 access,u8 bRequest,u8 pad,"
          "u16 wValue,u16 wIndex,u16 wLength}" % REQ_TABLE)
    va = REQ_TABLE
    i = 0
    while True:
        rid, acc, b, pad, wv, wi, wl = struct.unpack("<IIBBHHH", p.read(va, 16))
        print("%2d @0x%x id=%-3d access=%-3s bRequest=0x%02x wValue=0x%04x "
              "wIndex=0x%04x wLength=%d" % (i, va, rid, ACCESS.get(acc, acc),
                                            b, wv, wi, wl))
        if rid == 0xFF:
            break
        va += 16
        i += 1


def flags(p, S):
    print("# flag/group table @0x%x {u32 group,u32 flag,u32 request id}"
          % FLAG_TABLE)
    va = FLAG_TABLE
    while True:
        g, f, r = struct.unpack("<III", p.read(va, 12))
        print("@0x%x group=%-3d flag=%-3d req=%d" % (va, g, f, r))
        if g == 0 and f == 0:
            break
        va += 12


def main():
    p = PE(sys.argv[1])
    S = load_strings(sys.argv[2] if len(sys.argv) > 2 else None)
    which = sys.argv[3:] or ["all"]
    for name, fn in (("models", models), ("statusreq", statusreq),
                     ("status", status), ("reqs", reqs), ("flags", flags)):
        if "all" in which or name in which:
            fn(p, S)
            print()


if __name__ == "__main__":
    main()
