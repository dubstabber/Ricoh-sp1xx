"""
Writes a PDF anew, a port of the Android app's pdf/PdfCopy.kt: every object
as a plain indirect object (object streams unpacked; xref and object streams
and the linearization dictionary left out), a new cross-reference table, the
trailer kept. Used to write decrypted and bolded copies.
"""
import os
import re
import shutil

from .pdffile import FREE
from .pdfsyntax import PdfDict, PdfError, PdfNumber, PdfStream, write_object

_DROPPED_TRAILER_KEYS = {"Size", "Encrypt", "Prev", "XRefStm", "Type", "W", "Index",
                         "Filter", "DecodeParms", "Length"}
_VERSION = re.compile(rb"%PDF-([0-9]\.[0-9])")


class NoSpace(OSError):
    """The copy does not fit in the free storage."""

    def __init__(self):
        super().__init__("not enough free storage")


def write(pdf, output, extra=None, transform=None):
    """
    Writes [pdf] to the file [output]. Each object goes through [transform]
    (num, gen, obj, compressed): its number, the generation it was written
    with, the object as stored (not to be changed) and whether it came from
    an object stream; it returns the object to write, or None to leave it
    out. [extra] objects ({num: obj}) are added. Streams get a direct, exact
    /Length. Raises PdfError when overlapping objects of a damaged file would
    make the copy grow without end, NoSpace when it would not fit.
    """
    extra = extra or {}
    part = output + ".part"
    runaway = len(pdf.buf) * 16 + (64 << 20) + sum(
        len(o.data) if type(o) is PdfStream else 256 for o in extra.values())
    try:
        free = shutil.disk_usage(os.path.dirname(os.path.abspath(output))).free
    except OSError:
        free = 0
    room = free - (16 << 20)
    try:
        written = []  # (num, offset, gen)
        pos = 0
        with open(part, "wb", buffering=1 << 16) as os_:
            def put(b):
                nonlocal pos
                if pos + len(b) > runaway:
                    raise PdfError("the PDF's objects overlap; it is too large to copy")
                if pos + len(b) > room:
                    raise NoSpace()
                os_.write(b)
                pos += len(b)

            def put_object(num, gen, o):
                obj = _with_length(o) if type(o) is PdfStream else o
                written.append((num, pos, gen))
                bo = bytearray(b"%d %d obj\n" % (num, gen))
                write_object(obj, bo)
                bo += b"\nendobj\n"
                put(bo)

            put(b"%PDF-" + _version(pdf.buf) + b"\n%\xe2\xe3\xcf\xd3\n")
            # plain objects first, then each object stream's members together (decoded once)
            entries = pdf.entries
            order = sorted(entries, key=lambda n: (entries[n].stream, entries[n].index, n))
            for num in order:
                if num in extra:
                    continue
                e = entries.get(num)
                if e is None or e is FREE:
                    continue
                if e.compressed:
                    stored = pdf.load_shared(num, keep=False)
                    if stored is None:
                        continue
                    gen = 0
                else:
                    ind = pdf.object_at(e, keep=False)
                    if ind is None:
                        continue
                    stored = ind.obj
                    # (an encryption key uses the generation the object was written with)
                    gen = ind.gen
                if type(stored) is PdfStream and stored.dict.name("Type") in ("XRef", "ObjStm"):
                    continue
                if type(stored) is PdfDict and stored.get("Linearized") is not None:
                    continue  # its offsets no longer hold
                obj = transform(num, gen, stored, e.compressed) if transform else stored
                if obj is None:
                    continue
                # written as the xref had it (what references use), in an entry's five digits
                put_object(num, min(max(0 if e.compressed else e.gen, 0), 65535), obj)
            for num in sorted(extra):
                put_object(num, 0, extra[num])
            # the table: numbers not written are listed as free (a reference to one is null,
            # as it was in the original); one subsection per run where numbering is very sparse
            xref = pos
            written.sort(key=lambda w: w[0])
            count = len(written)
            mx = written[-1][0] if written else 0

            def line(w):
                return b"%010d %05d n \n" % (w[1], w[2])

            if mx + 1 <= count * 4 + 65536:
                # free entries form a list: 0 -> the first free number -> ... -> 0
                at = [None] * (mx + 1)
                for w in written:
                    at[w[0]] = w
                nxt = [0] * (mx + 1)
                head = 0
                for n in range(mx, 0, -1):
                    if at[n] is None:
                        nxt[n] = head
                        head = n
                put(b"xref\n0 %d\n" % (mx + 1))
                n = 0
                while n <= mx:  # in pieces: there may be a million objects
                    stop = min(mx, n + 4095)
                    chunk = []
                    for m in range(n, stop + 1):
                        if m == 0:
                            chunk.append(b"%010d 65535 f \n" % head)
                        elif at[m] is not None:
                            chunk.append(line(at[m]))
                        else:
                            chunk.append(b"%010d 00000 f \n" % nxt[m])
                    put(b"".join(chunk))
                    n = stop + 1
            else:
                put(b"xref\n0 1\n0000000000 65535 f \n")
                i = 0
                while i < count:
                    j = i
                    while j + 1 < count and written[j + 1][0] == written[j][0] + 1:
                        j += 1
                    put(b"%d %d\n" % (written[i][0], j - i + 1))
                    k = i
                    while k <= j:
                        stop = min(j, k + 4095)
                        put(b"".join(line(written[m]) for m in range(k, stop + 1)))
                        k = stop + 1
                    i = j + 1
            t = PdfDict()
            t.map["Size"] = PdfNumber.of(mx + 1)
            for k, v in pdf.trailer.map.items():
                if k not in _DROPPED_TRAILER_KEYS:
                    t.map[k] = v
            bo = bytearray(b"trailer\n")
            write_object(t, bo)
            bo += b"\nstartxref\n%d\n%%%%EOF\n" % xref
            put(bo)
        os.replace(part, output)
    finally:
        try:
            os.unlink(part)
        except OSError:
            pass


def _with_length(s):
    """[s] with /Length set to its data's size (directly)."""
    ln = s.dict.get("Length")
    if type(ln) is PdfNumber and ln.long == len(s.data):
        return s
    d = PdfDict(dict(s.dict.map))
    d.map["Length"] = PdfNumber.of(len(s.data))
    return PdfStream(d, s.data)


def _version(buf):
    """"1.7" from the header, or 1.7 if it is unreadable."""
    m = _VERSION.search(buf, 0, min(len(buf), 1024))
    return m.group(1) if m else b"1.7"


def max_object_number(pdf):
    """The highest object number in use (for adding objects)."""
    return max(pdf.entries) if pdf.entries else 0
