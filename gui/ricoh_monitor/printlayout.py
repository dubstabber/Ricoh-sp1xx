"""Sheet layout for the Print tab, ported from the Android app (Layout.kt,
Pages.kt): paper sizes, how a page or photo is placed on the sheet, page
ranges typed by the user, and the sheet's size in printer pixels.

Pure Python (no Qt), so it can be used and tested anywhere.

Units: points (1/72 inch) on a portrait sheet, y downwards, origin at the
sheet's top-left corner, as on Android.

API
  Paper                 paper sizes offered (A4, LETTER, ... in Android order)
  HARDWARE_MARGIN_PT    the outer 4.62 mm the printer cannot print
  Scale, Orientation    how an item is sized and turned
  Affine, Rect          a 2-D affine map and a rectangle
  Placement.of(...)     where a w x h (pt) item lands: matrix + clip
  fits(...)             an item at its own size fits the printable area
  parse_page_ranges(text, count) -> [0-based pages]; raises PageRangeError
  describe_pages(pages) -> "1–3, 5"
  page_order(chosen, last_first) -> the order to print
  sheet_pixels(paper, xdpi) -> (width, height) as the driver sends the sheet
  sheet_geometry(width_pt, height_pt, xdpi) -> SheetGeometry (render_geometry)
"""
import math
import re
from collections import namedtuple
from enum import Enum

from .i18n import _, _translation

ngettext = _translation.ngettext

MM_PT = 72.0 / 25.4

#: The printer cannot print the outer 4.62 mm of a sheet.
HARDWARE_MARGIN_PT = 4.62 * MM_PT


class Paper(Enum):
    """Paper sizes offered (as in the PPDs), in points; Android's order."""
    A4 = ("A4", 210 * MM_PT, 297 * MM_PT)
    LETTER = ("Letter", 8.5 * 72, 11.0 * 72)
    LEGAL = ("Legal", 8.5 * 72, 14.0 * 72)
    A5 = ("A5", 148 * MM_PT, 210 * MM_PT)
    B5 = ("B5 (JIS)", 182 * MM_PT, 257 * MM_PT)
    EXECUTIVE = ("Executive", 7.25 * 72, 10.5 * 72)
    A6 = ("A6", 105 * MM_PT, 148 * MM_PT)

    @property
    def label(self):
        return self.value[0]

    @property
    def width_pt(self):
        return self.value[1]

    @property
    def height_pt(self):
        return self.value[2]


class Scale(Enum):
    """How a page or photo is sized on the sheet."""
    AUTO = "auto"      # 1:1 when it is the sheet's size, else FIT
    FIT = "fit"        # as large as fits the printable area
    FILL = "fill"      # covers the printable area; the overflow is cut
    ACTUAL = "actual"  # its own size, centred; what does not fit is cut


class Orientation(Enum):
    """Which way up an item goes on the (portrait) sheet."""
    AUTO = "Auto"            # landscape items are turned
    PORTRAIT = "Portrait"    # never turned
    LANDSCAPE = "Landscape"  # always turned: the item's top at the sheet's left

    @property
    def label(self):
        return self.value


class Rect(namedtuple("Rect", "left top right bottom")):
    """An axis-aligned rectangle (left/top inclusive edges, as floats)."""
    __slots__ = ()

    @property
    def width(self):
        return self.right - self.left

    @property
    def height(self):
        return self.bottom - self.top

    @property
    def center_x(self):
        return (self.left + self.right) / 2

    @property
    def center_y(self):
        return (self.top + self.bottom) / 2

    def is_empty(self):
        return self.right <= self.left or self.bottom <= self.top

    def intersected(self, other):
        """The common part (empty, left >= right, when there is none)."""
        return Rect(max(self.left, other.left), max(self.top, other.top),
                    min(self.right, other.right), min(self.bottom, other.bottom))

    def scaled(self, sx, sy):
        return Rect(self.left * sx, self.top * sy, self.right * sx,
                    self.bottom * sy)


class Affine(namedtuple("Affine", "a b c d e f")):
    """x' = a*x + c*y + e, y' = b*x + d*y + f (QTransform's m11 m12 m21 m22
    dx dy). The post_* methods apply a step after this one, like Android's
    Matrix.post*."""
    __slots__ = ()

    @classmethod
    def identity(cls):
        return cls(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    def then(self, o):
        """This map followed by `o`."""
        return Affine(self.a * o.a + self.b * o.c, self.a * o.b + self.b * o.d,
                      self.c * o.a + self.d * o.c, self.c * o.b + self.d * o.d,
                      self.e * o.a + self.f * o.c + o.e,
                      self.e * o.b + self.f * o.d + o.f)

    def post_scale(self, sx, sy):
        return self.then(Affine(sx, 0.0, 0.0, sy, 0.0, 0.0))

    def post_translate(self, tx, ty):
        return self.then(Affine(1.0, 0.0, 0.0, 1.0, tx, ty))

    def post_rotate_ccw(self):
        """Then a quarter turn counter-clockwise on screen (Android's
        postRotate(-90)): (x, y) -> (y, -x)."""
        return self.then(Affine(0.0, -1.0, 1.0, 0.0, 0.0, 0.0))

    def map(self, x, y):
        return (self.a * x + self.c * y + self.e, self.b * x + self.d * y + self.f)

    def map_rect(self, r):
        """The bounding rectangle of `r` mapped."""
        pts = [self.map(x, y) for x in (r.left, r.right) for y in (r.top, r.bottom)]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return Rect(min(xs), min(ys), max(xs), max(ys))

    def to_qtransform(self):
        from PySide6.QtGui import QTransform
        return QTransform(self.a, self.b, self.c, self.d, self.e, self.f)


class Placement(namedtuple("Placement", "matrix clip rotated")):
    """Where a w x h (pt) item lands on the sheet: `matrix` (an Affine) maps
    item points to sheet points, nothing may print outside `clip` (a Rect in
    sheet points); `rotated`: the item is turned a quarter counter-clockwise
    (its top edge at the sheet's left edge)."""
    __slots__ = ()

    @classmethod
    def of(cls, w, h, paper, scale, orientation=Orientation.AUTO,
           margin=HARDWARE_MARGIN_PT):
        """Places the item on `paper` with `margin` (pt, at least the
        hardware margin) around the area it is fitted into, centred."""
        pw, ph = paper.width_pt, paper.height_pt
        if orientation is Orientation.PORTRAIT:
            rotate = False
        elif orientation is Orientation.LANDSCAPE:
            rotate = True
        else:
            rotate = w > h and pw < ph
        iw, ih = (h, w) if rotate else (w, h)
        m = Affine.identity()
        if rotate:  # counter-clockwise like the desktop chain: top edge -> left edge
            m = m.post_rotate_ccw().post_translate(0.0, w)
        same_size = abs(iw - pw) < pw * 0.02 and abs(ih - ph) < ph * 0.02
        if scale is Scale.AUTO and same_size:  # the sheet's own layout, edge to edge
            return cls(m.post_scale(pw / iw, ph / ih), Rect(0.0, 0.0, pw, ph), rotate)
        e = max(margin, HARDWARE_MARGIN_PT)
        box = Rect(e, e, pw - e, ph - e)
        if scale is Scale.ACTUAL:
            s = 1.0
        elif scale is Scale.FILL:
            s = max(box.width / iw, box.height / ih)
        else:  # AUTO, FIT
            s = min(box.width / iw, box.height / ih)
        m = m.post_scale(s, s).post_translate(box.center_x - iw * s / 2,
                                              box.center_y - ih * s / 2)
        return cls(m, box, rotate)


def fits(w, h, paper, margin, orientation):
    """True when a w x h (pt) item at its own size fits the area inside
    `margin` (with half a point of slack)."""
    p = Placement.of(w, h, paper, Scale.ACTUAL, orientation, margin)
    r = p.matrix.map_rect(Rect(0.0, 0.0, w, h))
    slack = 0.5
    return (r.left >= p.clip.left - slack and r.top >= p.clip.top - slack and
            r.right <= p.clip.right + slack and r.bottom <= p.clip.bottom + slack)


# ------------------------------------------------------------- page ranges

class PageRangeError(ValueError):
    """A page range the user typed is wrong; str(e) says why (translated)."""


def page_count_text(count):
    """"1 page", "5 pages" (translated)."""
    return ngettext("%d page", "%d pages", count) % count


_DASH = re.compile(r"[ \t\n\x0b\f\r]*[-–][ \t\n\x0b\f\r]*")
_SEP = re.compile(r"[,; \t\n\x0b\f\r]+")
_PART = re.compile(r"([0-9]*)(-?)([0-9]*)")


def parse_page_ranges(text, count):
    """The chosen pages of a `count`-page document typed as "1-3, 5, 8-",
    as 0-based indexes in ascending order without repeats; blank or "all"
    (or its translation) means every page. Raises PageRangeError."""
    t = _DASH.sub("-", text.strip(" \t\n\x0b\f\r"))
    keyword = _("all")
    if not t or t.lower() in ("all", keyword.lower()):
        return list(range(count))
    chosen = set()
    for part in _SEP.split(t):
        if not part:
            continue
        m = _PART.fullmatch(part)
        if m is None:
            raise PageRangeError(
                _("“%s” is not a page or a range such as 2-5.") % part)
        a, dash, b = m.groups()
        if not a and not b and not dash:
            continue
        first = 1 if not a else int(a)
        if not dash:
            last = first
        elif not b:
            last = count
        else:
            last = int(b)
        if first < 1 or last < 1:
            raise PageRangeError(_("Pages are numbered from 1."))
        if first > count or last > count:
            raise PageRangeError(ngettext("This document has %d page.",
                                          "This document has %d pages.", count) % count)
        if first > last:
            raise PageRangeError(_("“%s”: put the lower page number first.") % part)
        chosen.update(range(first - 1, last))
    if not chosen:
        raise PageRangeError(_("No pages chosen."))
    return sorted(chosen)


def describe_pages(pages):
    """"1–3, 5" for 0-based `pages` in ascending order."""
    out = []
    i = 0
    while i < len(pages):
        j = i
        while j + 1 < len(pages) and pages[j + 1] == pages[j] + 1:
            j += 1
        out.append(str(pages[i] + 1) if j == i else
                   "%d–%d" % (pages[i] + 1, pages[j] + 1))
        i = j + 1
    return ", ".join(out)


def page_order(chosen, last_first=False):
    """The pages to print in order: `chosen` (ascending), reversed for Last
    page first."""
    return list(reversed(chosen)) if last_first else list(chosen)


# ---------------------------------------------------------- sheet geometry

# The driver's paper table (src/ddst.c, from rxeg2io.dll), 1/1000 inch.
_VENDOR_PAPERS = (
    (8500, 11000, "LETTER"), (8268, 11693, "A4"), (5846, 8268, "A5"),
    (4134, 5827, "A6"), (7165, 10118, "JISB5"), (5039, 7165, "JIS B6"),
    (5500, 8500, "INVOICE"), (7677, 10630, "16K"),
    (7757, 10748, "16K_197x273"), (7243, 10237, "16K_184x260"),
    (7248, 10500, "EXECUTIVE"), (8500, 14000, "LEGAL"),
    (8000, 13000, "8x13"), (8500, 13000, "8.5x13"), (8250, 13000, "8.25x13"),
)
# Custom paper limits (src/render.c), 1/1000 inch.
_MIN_W_MIL, _MAX_W_MIL, _MIN_H_MIL, _MAX_H_MIL = 3543, 8504, 5827, 14016

SheetGeometry = namedtuple("SheetGeometry", "paper width height xdpi ydpi landscape")


def _mil_to_px(mil, dpi):
    return (mil * dpi + 500) // 1000 if mil > 0 and dpi > 0 else 0


def sheet_geometry(width_pt, height_pt, xdpi, ydpi=600):
    """The sheet as the driver renders it (src/render.c render_geometry): its
    PJL paper name (None = custom), its size in printer pixels (portrait),
    snapped to the vendor size table. Raises ValueError for sizes or
    resolutions the driver refuses."""
    wmil = int(width_pt * 1000.0 / 72.0 + 0.5)
    hmil = int(height_pt * 1000.0 / 72.0 + 0.5)
    if ydpi != 600 or xdpi not in (600, 1200):
        raise ValueError("Unsupported resolution %dx%d dpi." % (xdpi, ydpi))
    landscape = wmil > hmil
    if landscape:
        wmil, hmil = hmil, wmil
        if xdpi != ydpi:
            raise ValueError("Landscape page sizes are only supported at "
                             "600x600 dpi.")
    name = None
    for w, h, n in _VENDOR_PAPERS:
        if abs(w - wmil) < 100 and abs(h - hmil) < 100:
            name, wmil, hmil = n, w, h
            break
    else:
        if (wmil < _MIN_W_MIL - 20 or wmil > _MAX_W_MIL + 20 or
                hmil < _MIN_H_MIL - 20 or hmil > _MAX_H_MIL + 20):
            raise ValueError("Unsupported paper size %.1fx%.1f mm."
                             % (wmil * 0.0254, hmil * 0.0254))
    return SheetGeometry(name, _mil_to_px(wmil, xdpi), _mil_to_px(hmil, ydpi),
                         xdpi, ydpi, landscape)


def sheet_pixels(paper, xdpi):
    """(width, height) in printer pixels of a `paper` sheet at xdpi x 600
    dpi, exactly as the encoder sizes it (A4: 4961 x 7016 at 600 dpi,
    9922 x 7016 at 1200 x 600)."""
    g = sheet_geometry(paper.width_pt, paper.height_pt, xdpi)
    return g.width, g.height


def device_scale(paper, width_px, height_px):
    """Pixels per point (sx, sy) of a sheet drawn width_px x height_px, as
    Android's Strip computes them."""
    return width_px / paper.width_pt, height_px / paper.height_pt


def pixel_rect(r):
    """The whole pixels a Rect (in pixels) touches: floor/ceil."""
    return (math.floor(r.left), math.floor(r.top), math.ceil(r.right),
            math.ceil(r.bottom))
