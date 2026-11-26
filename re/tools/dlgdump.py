#!/usr/bin/env python3
"""Dump raw Win32 DIALOG resources (DLGTEMPLATE / DLGTEMPLATEEX) as text.

    python3 -I dlgdump.py <DIALOG dir or file> [...]

Dependency-free.  Prints the dialog header (style, size, font) and one line
per control: id, class (BUTTON/EDIT/STATIC/LISTBOX/SCROLLBAR/COMBOBOX or a
registered class name), decoded style hints, position/size in dialog units
and the caption (string or ordinal resource id).
"""
import os
import struct
import sys

ATOMS = {0x80: "BUTTON", 0x81: "EDIT", 0x82: "STATIC", 0x83: "LISTBOX",
         0x84: "SCROLLBAR", 0x85: "COMBOBOX"}

BS = {0: "PUSHBUTTON", 1: "DEFPUSHBUTTON", 2: "CHECKBOX", 3: "AUTOCHECKBOX",
      4: "RADIOBUTTON", 5: "3STATE", 6: "AUTO3STATE", 7: "GROUPBOX",
      9: "AUTORADIOBUTTON", 11: "OWNERDRAW"}
SS = {0: "LEFT", 1: "CENTER", 2: "RIGHT", 3: "ICON", 4: "BLACKRECT",
      7: "WHITERECT", 0xE: "BITMAP", 0x10: "ETCHEDHORZ", 0x12: "ETCHEDFRAME"}
CBS = {1: "SIMPLE", 2: "DROPDOWN", 3: "DROPDOWNLIST"}


def sz_or_ord(d, o):
    """Read an sz_Or_Ord field; returns (value, new_offset)."""
    w = struct.unpack_from("<H", d, o)[0]
    if w == 0:
        return None, o + 2
    if w == 0xFFFF:
        return ("#%d" % struct.unpack_from("<H", d, o + 2)[0]), o + 4
    e = o
    while struct.unpack_from("<H", d, e)[0] != 0:
        e += 2
    return d[o:e].decode("utf-16-le"), e + 2


def align4(o):
    return (o + 3) & ~3


def style_hint(cls, style):
    if cls == "BUTTON":
        return BS.get(style & 0xF, "BS_%x" % (style & 0xF))
    if cls == "STATIC":
        return SS.get(style & 0x1F, "SS_%x" % (style & 0x1F))
    if cls == "COMBOBOX":
        return CBS.get(style & 3, "CBS_%x" % (style & 3))
    if cls == "EDIT":
        h = []
        if style & 0x2000:
            h.append("NUMBER")
        if style & 0x0800:
            h.append("READONLY")
        if style & 0x0004:
            h.append("MULTILINE")
        return "|".join(h) or "EDIT"
    return ""


def dump(path):
    d = open(path, "rb").read()
    ex = struct.unpack_from("<HH", d, 0) == (1, 0xFFFF)
    if ex:
        _, _, helpid, exstyle, style, n, x, y, cx, cy = struct.unpack_from(
            "<HHIIIHhhhh", d, 0)
        o = 26
    else:
        style, exstyle, n, x, y, cx, cy = struct.unpack_from("<IIHhhhh", d, 0)
        o = 18
    menu, o = sz_or_ord(d, o)
    cls, o = sz_or_ord(d, o)
    title, o = sz_or_ord(d, o)
    font = ""
    if style & 0x40:  # DS_SETFONT
        pt = struct.unpack_from("<H", d, o)[0]
        o += 2
        if ex:
            o += 4  # weight, italic, charset
        face, o = sz_or_ord(d, o)
        font = "%s %dpt" % (face, pt)
    print("DIALOG %s  %s style=0x%08x ex=0x%x pos=(%d,%d) size=%dx%d items=%d "
          "font=%s title=%r" % (os.path.basename(path), "EX" if ex else "STD",
                                style, exstyle, x, y, cx, cy, n, font, title))
    for _ in range(n):
        o = align4(o)
        if ex:
            helpid, cex, cstyle, x, y, cx, cy, cid = struct.unpack_from(
                "<IIIhhhhI", d, o)
            o += 24
        else:
            cstyle, cex, x, y, cx, cy, cid = struct.unpack_from(
                "<IIhhhhH", d, o)
            o += 18
        w = struct.unpack_from("<H", d, o)[0]
        if w == 0xFFFF:
            c = ATOMS.get(struct.unpack_from("<H", d, o + 2)[0], "?")
            o += 4
        else:
            c, o = sz_or_ord(d, o)
        text, o = sz_or_ord(d, o)
        extra = struct.unpack_from("<H", d, o)[0]
        o += 2 + extra
        if cid == 0xFFFF:
            cid = -1
        vis = "" if cstyle & 0x10000000 else " hidden"
        dis = " disabled" if cstyle & 0x08000000 else ""
        print("  id=%-5d %-18s %-16s (%3d,%3d %3dx%3d) style=0x%08x%s%s text=%r"
              % (cid, c, style_hint(c, cstyle), x, y, cx, cy, cstyle, vis,
                 dis, text))


if __name__ == "__main__":
    for a in sys.argv[1:]:
        if os.path.isdir(a):
            for f in sorted(os.listdir(a), key=lambda s: int(s) if s.isdigit() else s):
                dump(os.path.join(a, f))
                print()
        else:
            dump(a)
