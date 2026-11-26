#!/usr/bin/env python3
"""Minimal PE image reader for dumping driver data tables (no deps).

    from pe import PE
    p = PE("rxeg2io.dll"); p.cstr(0x40a183a8); p.u32(va); p.ptr(va)
"""
import struct
import sys


class PE:
    def __init__(self, path):
        self.data = open(path, "rb").read()
        d = self.data
        e = struct.unpack_from("<I", d, 0x3C)[0]
        assert d[e:e + 4] == b"PE\0\0"
        nsec = struct.unpack_from("<H", d, e + 6)[0]
        optsz = struct.unpack_from("<H", d, e + 20)[0]
        opt = e + 24
        magic = struct.unpack_from("<H", d, opt)[0]
        self.is64 = magic == 0x20B
        self.base = (struct.unpack_from("<Q", d, opt + 24)[0] if self.is64
                     else struct.unpack_from("<I", d, opt + 28)[0])
        self.secs = []
        s = opt + optsz
        for i in range(nsec):
            name = d[s:s + 8].rstrip(b"\0").decode()
            vsz, va, rsz, raw = struct.unpack_from("<IIII", d, s + 8)
            self.secs.append((name, va, max(vsz, rsz), raw, rsz))
            s += 40

    def off(self, va):
        rva = va - self.base
        for name, sva, sz, raw, rsz in self.secs:
            if sva <= rva < sva + sz:
                if rva - sva >= rsz:
                    return None  # bss
                return raw + rva - sva
        raise ValueError(hex(va))

    def read(self, va, n):
        o = self.off(va)
        return b"\0" * n if o is None else self.data[o:o + n]

    def u8(self, va): return self.read(va, 1)[0]
    def u16(self, va): return struct.unpack("<H", self.read(va, 2))[0]
    def i16(self, va): return struct.unpack("<h", self.read(va, 2))[0]
    def u32(self, va): return struct.unpack("<I", self.read(va, 4))[0]
    def i32(self, va): return struct.unpack("<i", self.read(va, 4))[0]

    def ptr(self, va):
        return (struct.unpack("<Q", self.read(va, 8))[0] if self.is64
                else self.u32(va))

    def cstr(self, va, enc="latin-1"):
        if not va:
            return None
        o = self.off(va)
        e = self.data.index(b"\0", o)
        return self.data[o:e].decode(enc)

    def wstr(self, va):
        if not va:
            return None
        o = self.off(va)
        e = o
        while self.data[e:e + 2] != b"\0\0":
            e += 2
        return self.data[o:e].decode("utf-16-le")


if __name__ == "__main__":
    p = PE(sys.argv[1])
    print(hex(p.base), p.is64, p.secs)
