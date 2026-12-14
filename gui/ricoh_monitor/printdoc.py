"""Documents for the Print tab and their pages, ported from the Android app
(Documents.kt, TextPages.kt, Pages.kt): what a file is (one PDF, photos or
one text file), how its pages are laid out, and drawing a page onto a white
sheet at print resolution or as a small preview. No widgets.

Settings (frozen dataclasses, Android's names and defaults)
  Styles(pdf_scale, pdf_orientation, pdf_bold, photo=PhotoStyle(size,
  orientation, margin_pt), text=TextStyle(font, size_pt, margin_pt, header))
  TextFont, BOLD_STRENGTHS, and the Print tab's choices PDF_SCALES,
  PHOTO_SIZES, PHOTO_MARGINS_MM (0 = minimum), TEXT_SIZES, TEXT_MARGINS_MM,
  margin_pt(mm), PREVIEW_PX (480); Paper, Scale, Orientation: printlayout.
  HAVE_PDF: QtPdf is installed (else PDFs raise DocumentError).

Loading (worker thread; may take a while for big files)
  warm_up_pdf()                         pdfium's start-up (seconds), once
  load(paths) -> Document               raises PasswordNeeded, DocumentError
  unlock(locked, password) -> Document  raises WrongPassword, DocumentError
  from_text(text, title) -> Document    a piece of text (drag and drop)
  read_text(path), normalize_text(s), image_dpi(path)   the parts of it
  display_name(path)                    a file's name to show (any bytes)

Document (PdfDocument / PhotoDocument / TextDocument)
  .kind                       "pdf", "photos" or "text"
  .name, .note                title (job title) and a note for the user
  .page_count(paper, styles)  lays a text out (worker thread)
  .open(paper, styles, max_image_side=PRINT_IMAGE_SIDE) -> PageSource
                              (a bold PDF copy is made here, once per level)
  .remarks(paper, styles)     how the settings work out ("" if nothing)
  .no_text_to_bold(styles)    PDFs: Bold text found no text at all
  .close()                    removes its work files (bold copies)

PageSource (context manager; use on one thread)
  .page_count, .page(index, paper, sx, sy, sheet, supersample=1) -> SheetPage
  SelectedPages(source, order) prints some pages in the given order.

Drawing
  sheet_bands(source, index, paper, width, height, stop=None)
      yields the sheet as RGB bands (bytes without row padding), top to
      bottom, for the encoder: a PDF page is rendered whole (QtPdf), photos
      and text are drawn band by band.
  render_sheet(...) -> QImage    the whole sheet (tests, small sizes)
  render_preview(source, index, paper, width=PREVIEW_PX, supersample=1)
      -> QImage, the page on the sheet `width` px wide (the preview: 480;
      the preview window: 300 dpi). Supersample bold PDFs (8 at 480 px,
      printjob.bold_supersample): pdfium draws strokes thinner than a
      pixel 1 px wide.

Threads: everything here may run on a worker thread (QImage/QPainter/
QTextLayout/QPdfDocument), with a QGuiApplication alive for the fonts. A
Document may be shared between threads (its caches are locked); a
PageSource belongs to the thread that opened it.

Errors: DocumentError (str(e) is a translated message for the user) and
its subclasses PasswordNeeded (.locked) and WrongPassword (.detail);
Cancelled when a `stop` callable returned True.
"""
import contextlib
import os
import shutil
import struct
import tempfile
import threading
import unicodedata
import weakref
from dataclasses import dataclass, field
from enum import Enum

from PySide6.QtCore import (QCoreApplication, QMimeDatabase, QPointF, QRect,
                            QRectF, QSize, Qt)
from PySide6.QtGui import (QColor, QFont, QFontMetricsF, QImage, QImageReader,
                           QPainter, QPen, QTextLayout, QTextOption, QTransform)

try:  # Debian and Arch package QtPdf separately: PDFs need it
    from PySide6.QtPdf import QPdfDocument, QPdfDocumentRenderOptions
except ImportError:  # pragma: no cover - depends on the system
    QPdfDocument = QPdfDocumentRenderOptions = None

from .i18n import _, _translation
from .printlayout import (HARDWARE_MARGIN_PT, MM_PT, Affine, Orientation,
                          Placement, Rect, Scale, device_scale, fits,
                          pixel_rect)

ngettext = _translation.ngettext

#: QtPdf (PySide6.QtPdf) is installed: PDFs can be opened.
HAVE_PDF = QPdfDocument is not None

# ------------------------------------------------------------------ settings

#: How much bolder PDF text gets, in em: Off, Slightly bolder, Bold, Extra bold.
BOLD_STRENGTHS = (0.0, 0.02, 0.035, 0.055)

#: Choices of the Print tab, as on Android (PrintPanel.kt).
PDF_SCALES = (Scale.AUTO, Scale.FIT, Scale.ACTUAL)
PHOTO_SIZES = (Scale.FIT, Scale.FILL, Scale.ACTUAL)
PHOTO_MARGINS_MM = (0, 10, 15, 20)  # 0: the printer's minimum (4.6 mm)
TEXT_SIZES = (8.0, 9.0, 10.0, 11.0, 12.0, 14.0, 16.0)
TEXT_MARGINS_MM = (10, 15, 20, 25)

PREVIEW_PX = 480           # preview width in pixels
PREVIEW_IMAGE_SIDE = 600   # photos are decoded this small for it
PRINT_IMAGE_SIDE = 4000    # and about this large for printing
BOLD_PREVIEW_SUPERSAMPLE = 8


def margin_pt(mm):
    """A margin choice in points; 0 mm is the printer's minimum."""
    return HARDWARE_MARGIN_PT if mm == 0 else mm * MM_PT


class TextFont(Enum):
    """Fonts offered for text: (label, fontconfig family)."""
    MONO = ("Monospace", "monospace")
    SANS = ("Sans serif", "sans-serif")
    SERIF = ("Serif", "serif")

    @property
    def label(self):
        return self.value[0]

    @property
    def family(self):
        return self.value[1]


@dataclass(frozen=True)
class TextStyle:
    """How plain text is set on the page."""
    font: TextFont = TextFont.MONO
    size_pt: float = 10.0
    margin_pt: float = 15 * MM_PT
    header: bool = True  # file name and page numbers at the top


@dataclass(frozen=True)
class PhotoStyle:
    """How photos are put on the sheet (`size` is FIT, FILL or ACTUAL)."""
    size: Scale = Scale.FIT
    orientation: Orientation = Orientation.AUTO
    margin_pt: float = HARDWARE_MARGIN_PT

    def scale_for(self, photo):
        """ACTUAL needs the photo's resolution: without one it is fitted."""
        return Scale.FIT if self.size is Scale.ACTUAL and photo.dpi <= 0 else self.size


@dataclass(frozen=True)
class Styles:
    """The per-format settings of the Print tab."""
    pdf_scale: Scale = Scale.AUTO
    pdf_orientation: Orientation = Orientation.AUTO
    pdf_bold: int = 0  # an index in BOLD_STRENGTHS: 0 is off
    photo: PhotoStyle = field(default_factory=PhotoStyle)
    text: TextStyle = field(default_factory=TextStyle)


# -------------------------------------------------------------------- errors

class DocumentError(Exception):
    """The document cannot be opened or prepared; str(e) is for the user."""


class Cancelled(Exception):
    """A `stop` callable asked to stop."""


@dataclass
class Locked:
    """A PDF that opens only with its password."""
    name: str
    path: str
    note: str = ""


class PasswordNeeded(DocumentError):
    """Raised by load(): ask for the password and call unlock(e.locked, pw)."""

    def __init__(self, locked):
        super().__init__(_("“%s” is protected by a password.") % locked.name)
        self.locked = locked


class WrongPassword(DocumentError):
    """Raised by unlock(); `detail` replaces "Wrong password" when known."""

    def __init__(self, detail=None):
        super().__init__(detail or _("Wrong password."))
        self.detail = detail


def _check(stop):
    if stop is not None and stop():
        raise Cancelled()


# ---------------------------------------------------------------- text files

MAX_TEXT_BYTES = 5 << 20


@dataclass
class DecodedText:
    """`text` has tabs expanded and line ends made "\\n"; `charset` as read."""
    text: str
    charset: str


_BOMS = ((b"\xef\xbb\xbf", "utf-8", "UTF-8"), (b"\xff\xfe", "utf-16-le", "UTF-16LE"),
         (b"\xfe\xff", "utf-16-be", "UTF-16BE"))


def _bom(b):
    for mark, codec, name in _BOMS:
        if b.startswith(mark):
            return mark, codec, name
    return None


def _looks_binary(head):
    """NUL bytes or many control characters (UTF-16 text is told by its BOM)."""
    bom = _bom(head)
    if bom is not None and bom[1] != "utf-8":
        return False
    if b"\0" in head:
        return True
    control = sum(head.count(bytes((c,))) for c in range(1, 32)
                  if c not in (9, 10, 12, 13, 27))
    return control > len(head) // 20


def read_text(path):
    """The file's text (DecodedText), or None if it does not look like text.
    Raises DocumentError for text over 5 MB, OSError if it cannot be read."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(min(size, 65536))
        if _looks_binary(head):
            return None
        if size > MAX_TEXT_BYTES:
            raise DocumentError(_("Text files over %d MB are not printed.")
                                % (MAX_TEXT_BYTES >> 20))
        data = head + f.read()
    bom = _bom(data)
    if bom is not None:
        text = data[len(bom[0]):].decode(bom[1], errors="replace")
        charset = bom[2]
    else:
        try:
            text = data.decode("utf-8")
            charset = "UTF-8"
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
            charset = "Windows-1252"
    if "\0" in text:
        return None
    return DecodedText(normalize_text(text), charset)


_DROP = {c: None for c in list(range(0, 9)) + [11] + list(range(14, 32)) + [127]}


def normalize_text(s):
    """"\\n" line ends, tabs to 8-column stops, form feeds kept, other
    control characters dropped (TextFiles.normalize)."""
    if s.startswith("\ufeff"):
        s = s[1:]
    s = s.replace("\r\n", "\n").replace("\r", "\n").translate(_DROP)
    if "\t" not in s:
        return s
    out = []
    for line in s.split("\n"):
        if "\t" in line:
            line = "\f".join(part.expandtabs(8) for part in line.split("\f"))
        out.append(line)
    return "\n".join(out)


# ----------------------------------------------------------------- image dpi

def image_dpi(path):
    """The resolution an image file records (PNG pHYs, JPEG JFIF, else
    EXIF/TIFF), in dots per inch; 0 if none or implausible (ImageDpi)."""
    try:
        with open(path, "rb") as f:
            dpi = _header_dpi(f)
            if dpi <= 0:
                dpi = _exif_dpi(f)
    except (OSError, struct.error, ValueError):
        return 0.0
    return dpi if 20.0 <= dpi <= 20000.0 else 0.0


def _header_dpi(f):
    sig = f.read(8)
    if sig[:4] == b"\x89PNG":
        pos = 8
        while True:
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                return 0.0
            length, kind = struct.unpack(">I4s", hdr)
            if kind == b"pHYs" and length >= 9:
                x, _y, unit = struct.unpack(">IIB", f.read(9))
                return x * 0.0254 if unit == 1 else 0.0  # per metre
            if kind in (b"IDAT", b"IEND"):
                return 0.0
            pos += 12 + length
    if sig[:2] == b"\xff\xd8":
        pos = 2
        while True:
            f.seek(pos)
            b = f.read(1)
            if b != b"\xff":
                return 0.0
            marker = f.read(1)
            while marker == b"\xff":  # fill bytes
                marker = f.read(1)
            if not marker:
                return 0.0
            marker = marker[0]
            pos = f.tell()
            if marker == 0x01 or 0xD0 <= marker <= 0xD8:  # no length
                continue
            if marker in (0xDA, 0xD9):  # image data: no more headers
                return 0.0
            length = struct.unpack(">H", f.read(2))[0]
            if marker == 0xE0 and length >= 16:
                if f.read(5) == b"JFIF\0":
                    f.read(2)  # version
                    units = f.read(1)[0]
                    x = struct.unpack(">H", f.read(2))[0]
                    return float(x) if units == 1 else x * 2.54 if units == 2 else 0.0
            pos += length
    return 0.0


def _exif_dpi(f):
    """XResolution/ResolutionUnit of the EXIF data (JPEG APP1, PNG eXIf) or
    of a TIFF file's first directory."""
    f.seek(0)
    head = f.read(8)
    if head[:4] in (b"II*\0", b"MM\0*"):
        f.seek(0)
        return _tiff_dpi(f.read(1 << 20))
    if head[:2] == b"\xff\xd8":
        pos = 2
        while True:
            f.seek(pos)
            m = f.read(4)
            if len(m) < 4 or m[0] != 0xFF or m[1] in (0xDA, 0xD9):
                return 0.0
            length = struct.unpack(">H", m[2:])[0]
            if m[1] == 0xE1:
                body = f.read(length - 2)
                if body.startswith(b"Exif\0\0"):
                    return _tiff_dpi(body[6:])
            pos += 2 + length
    if head[:4] == b"\x89PNG":
        pos = 8
        while True:
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                return 0.0
            length, kind = struct.unpack(">I4s", hdr)
            if kind == b"eXIf":
                return _tiff_dpi(f.read(length))
            if kind == b"IEND":
                return 0.0
            pos += 12 + length
    return 0.0


def _tiff_dpi(t):
    if t[:2] == b"II":
        e = "<"
    elif t[:2] == b"MM":
        e = ">"
    else:
        return 0.0
    ifd = struct.unpack(e + "I", t[4:8])[0]
    n = struct.unpack(e + "H", t[ifd:ifd + 2])[0]
    x, unit = 0.0, 2
    for i in range(n):
        tag, kind, _count, value = struct.unpack(e + "HHII", t[ifd + 2 + 12 * i:ifd + 14 + 12 * i])
        if tag == 0x011A and kind == 5:  # XResolution, RATIONAL
            num, den = struct.unpack(e + "II", t[value:value + 8])
            x = num / den if den else 0.0
        elif tag == 0x0128 and kind == 3:  # ResolutionUnit, SHORT
            unit = struct.unpack(e + "H", t[ifd + 10 + 12 * i:ifd + 12 + 12 * i])[0]
    if x <= 0:
        return 0.0
    return x if unit == 2 else x * 2.54 if unit == 3 else 0.0


# ----------------------------------------------------------------- documents

class Document:
    """A document opened to print."""
    kind = ""

    def __init__(self, name, note):
        self.name = name
        self.note = note
        self._lock = threading.RLock()
        self._dir = None
        self._finalizer = None

    def page_count(self, paper, styles):
        """Pages with this paper and these settings."""
        raise NotImplementedError

    def open(self, paper, styles, max_image_side=PRINT_IMAGE_SIDE):
        """The pages to print; photos are decoded at about `max_image_side`."""
        raise NotImplementedError

    def remarks(self, paper, styles):
        """How the settings work out for this document ("" if nothing)."""
        return ""

    def no_text_to_bold(self, styles):
        return False

    def work_dir(self):
        """A private folder for this document's files, made on first use."""
        with self._lock:
            if self._dir is None:
                self._dir = tempfile.mkdtemp(prefix="ricoh-monitor-print-")
                self._finalizer = weakref.finalize(self, shutil.rmtree, self._dir, True)
            return self._dir

    def close(self):
        """Removes the work files (bold copies): call it when the document
        is replaced and no job or preview uses it any more."""
        with self._lock:
            if self._finalizer is not None:
                self._finalizer()
            self._dir = None
            self._finalizer = None


class PdfDocument(Document):
    """A PDF; `password` (or None) opens `path`."""
    kind = "pdf"

    def __init__(self, name, path, note, pages, password=None):
        super().__init__(name, note)
        self.path = path
        self.pages = pages
        self.password = password
        self._bolded = {}      # bold copies made, by level
        self._bold_notes = {}  # what to tell about them (why one failed, say)
        self._no_text = set()  # levels at which there was no text to make bold
        self._making = set()   # levels whose copy is being made (without the lock)
        self._bold_done = threading.Condition(self._lock)  # ... one of them is done
        self._closing = threading.Event()  # close() or cancel(): stop making copies

    def page_count(self, paper, styles):
        return self.pages

    def open(self, paper, styles, max_image_side=PRINT_IMAGE_SIDE):
        if styles.pdf_bold > 0:
            bold = self._bold(styles.pdf_bold)
            if bold is not None:
                return PdfSource(bold, styles.pdf_scale, styles.pdf_orientation)
        return PdfSource(self.path, styles.pdf_scale, styles.pdf_orientation,
                         self.password)

    def remarks(self, paper, styles):
        if styles.pdf_bold <= 0:
            return ""
        with self._lock:
            return self._bold_notes.get(styles.pdf_bold, "")

    def no_text_to_bold(self, styles):
        """Bold text is on and found no text at all to make bold (a scanned PDF)."""
        with self._lock:
            return styles.pdf_bold > 0 and styles.pdf_bold in self._no_text

    def cancel(self):
        """Stops making a bold copy (its process is killed) and makes no
        more: the original prints. For a document being replaced while a
        worker still uses it (close() comes when it is done)."""
        self._closing.set()

    def close(self):
        """Also stops a bold copy being made, and waits (briefly) for it to
        go before its folder does."""
        self._closing.set()
        with self._lock:
            self._bold_done.wait_for(lambda: not self._making, timeout=5)
        super().close()

    def _bold(self, level):
        """The copy with bold text at `level`, made once (worker thread) in
        a child process with memory and time limits; None if it cannot be
        made, and then the original prints. It is made without holding the
        lock (notes and close() do not wait for it); a thread that wants
        the same copy waits for the one making it."""
        from . import pdfbold
        with self._lock:
            while True:
                done = self._bolded.get(level)
                if done is not None and os.path.exists(done):
                    return done
                if self._closing.is_set():
                    return None
                if level in self._bold_notes and level not in self._bolded:
                    return None  # failed already
                if level not in self._making:
                    break
                self._bold_done.wait(1.0)
            self._making.add(level)
            out = os.path.join(self.work_dir(), "bold-%d.pdf" % level)
        strength = BOLD_STRENGTHS[min(max(level, 1), len(BOLD_STRENGTHS) - 1)]
        made = note = None
        no_text = False
        try:
            try:  # an encrypted file is decrypted first (with its password)
                stats = pdfbold.make_isolated(self.path, strength, out,
                                              password=self.password or "",
                                              stop=self._closing.is_set)
            except pdfbold.Encrypted as e:
                result = getattr(e, "result", None)
                reason = getattr(result, "reason", None)
                raise DocumentError(reason or _("the PDF's encryption cannot be removed here"))
            if stats.shows == 0:  # nothing changed: the original prints
                _remove(out)
                note = (_("The text could not be made bold: parts of the PDF could "
                          "not be read. The original prints.") if stats.unreadable > 0 else
                        _("This PDF has no text to make bold (scanned pages are "
                          "pictures, and some PDFs draw their letters as shapes)."))
                no_text = stats.unreadable == 0
            else:
                n = _pdf_page_count(out)
                if n != self.pages:
                    raise DocumentError(_("the bold copy has %(pages)d pages, not "
                                          "%(expected)d") % {"pages": n, "expected": self.pages})
                if stats.unreadable > 0:
                    note = _("Some of the text could not be made bold.")
                made = out
        except pdfbold.Cancelled:
            _remove(out)  # closed: no note, nothing to keep
        except MemoryError:
            _remove(out)
            note = _("The text could not be made bold: the PDF "
                     "is too large. The original prints.")
        except Exception as e:  # noqa: BLE001 - any failure: the original prints
            _remove(out)
            note = _("The text could not be made bold: %s. The "
                     "original prints.") % (str(e) or type(e).__name__)
        finally:
            with self._lock:
                self._making.discard(level)
                if made is not None and self._closing.is_set():
                    _remove(made)  # closed meanwhile
                    made = None
                elif made is not None:
                    self._bolded[level] = made
                if note is not None:
                    self._bold_notes[level] = note
                if no_text:
                    self._no_text.add(level)
                self._bold_done.notify_all()
        return made

@dataclass
class Photo:
    """A photo: width x height pixels the right way up (after its EXIF
    orientation) and its resolution in dpi (0: the file has none)."""
    path: str
    dpi: float
    width: int
    height: int


class PhotoDocument(Document):
    """Photos, one per page."""
    kind = "photos"

    def __init__(self, name, note, photos):
        super().__init__(name, note)
        self.photos = photos

    def page_count(self, paper, styles):
        return len(self.photos)

    def open(self, paper, styles, max_image_side=PRINT_IMAGE_SIDE):
        return ImagesSource(self.photos, styles.photo, max_image_side)

    def remarks(self, paper, styles):
        st = styles.photo
        if st.size is not Scale.ACTUAL:
            return ""
        no_dpi = sum(1 for p in self.photos if p.dpi <= 0)
        big = [p for p in self.photos if p.dpi > 0 and not fits(
            p.width * 72 / p.dpi, p.height * 72 / p.dpi, paper, st.margin_pt, st.orientation)]
        out = []
        if len(self.photos) == 1:
            if no_dpi == 1:
                out.append(_("The file does not say its resolution, so the photo is "
                             "fitted to the page."))
            if big:
                p = big[0]
                mm = lambda px: int(px * 25.4 / p.dpi + 0.5)  # noqa: E731
                out.append(_("At %(dpi)d dpi the photo is %(w)d × %(h)d mm, larger than "
                             "the printable area: its edges are cut.")
                           % {"dpi": int(p.dpi + 0.5), "w": mm(p.width), "h": mm(p.height)})
        else:
            if no_dpi > 0:
                out.append(ngettext(
                    "%d of the photos does not say its resolution and is fitted to "
                    "the page.",
                    "%d of the photos do not say their resolution and are fitted to "
                    "the page.", no_dpi) % no_dpi)
            if big:
                out.append(ngettext(
                    "%d of the photos is larger than the printable area at its own "
                    "resolution: the edges are cut.",
                    "%d of the photos are larger than the printable area at their own "
                    "resolution: the edges are cut.", len(big)) % len(big))
        return "\n".join(out)


class TextDocument(Document):
    """Plain text, laid out in pages for a paper and style."""
    kind = "text"

    def __init__(self, name, note, text):
        super().__init__(name, note)
        self.text = text
        self._laid_out = None

    def pages(self, paper, style):
        """The text in pages, kept for the last paper and style used."""
        with self._lock:
            t = self._laid_out
            if t is None or t.paper is not paper or t.style != style:
                t = self._laid_out = TextPages(self.text, self.name, paper, style)
            return t

    def page_count(self, paper, styles):
        return self.pages(paper, styles.text).page_count

    def open(self, paper, styles, max_image_side=PRINT_IMAGE_SIDE):
        return TextSource(self.pages(paper, styles.text))


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


# ------------------------------------------------------------------- loading

def display_name(path):
    """The file name of `path` to show (and to title a job with): a name
    that is not UTF-8 (Python keeps its bytes as surrogates, which Qt and
    CUPS cannot take) with its stray bytes replaced."""
    name = os.path.basename(path) or path
    return os.fsencode(name).decode("utf-8", "replace")


@contextlib.contextmanager
def _qt_name(path):
    """A name by which Qt opens `path`. Qt names files in UTF-8: a name
    that is not is opened here, and Qt gets /proc/self/fd/N (open while
    the block runs)."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            yield "/proc/self/fd/%d" % fd
        finally:
            os.close(fd)
        return
    yield path


def _image_reader(name, path):
    """A QImageReader of `name` (from _qt_name(path)): one opened through a
    descriptor gets the file's extension as a hint for its format."""
    if name == path:
        return QImageReader(name)
    ext = os.path.splitext(path)[1][1:].lower().encode("ascii", "ignore")
    return QImageReader(name, ext)


def _mime_type(path):
    with _qt_name(path) as name:
        return QMimeDatabase().mimeTypeForFile(name).name().lower()


def _io_error(path, e):
    return DocumentError("%s: %s" % (display_name(path), e.strerror or e))


def load(paths):
    """Works out what `paths` are (worker thread): one PDF, one text file or
    photos (one per page); only the first file is used unless they are
    photos. Raises PasswordNeeded (ask, then unlock()) or DocumentError."""
    paths = list(paths)
    if not paths:
        raise DocumentError(_("This is not a PDF, a photo or a text file."))
    first = paths[0]
    name = display_name(first)
    try:
        if os.path.isdir(first):
            raise DocumentError(_("“%s” is a folder, not a file.") % name)
        if not os.path.isfile(first):
            raise FileNotFoundError(2, os.strerror(2), first)
        kind = _mime_type(first)
        lower = name.lower()
        only_first = _("Only the first file is printed.") if len(paths) > 1 else ""
        if kind == "application/pdf" or lower.endswith(".pdf"):
            return open_pdf(Locked(name, first, only_first))
        if kind == "text/html" or lower.endswith((".html", ".htm")):
            raise DocumentError(_("Web pages print from the browser's own Print menu."))
        if not kind.startswith("image/"):  # text, or a file of a vague type
            t = read_text(first)
            if t is not None:
                if not t.text.strip():
                    raise DocumentError(_("The file is empty."))
                notes = [only_first, _("Read as Windows-1252 text (it is not UTF-8).")
                         if t.charset == "Windows-1252" else ""]
                return TextDocument(name, "\n".join(n for n in notes if n), t.text)
    except OSError as e:
        raise _io_error(first, e)
    photos = []
    for p in paths:
        photo = _photo(p)
        if photo is not None:
            photos.append(photo)
    if not photos:
        raise DocumentError(_("This is not a PDF, a photo or a text file.") if len(paths) == 1
                            else _("None of these is a photo."))
    skipped = len(paths) - len(photos)
    note = ngettext("%d item is not a photo and will be skipped.",
                    "%d items are not photos and will be skipped.", skipped) % skipped \
        if skipped > 0 else ""
    title = name if len(photos) == 1 else \
        ngettext("%d photo", "%d photos", len(photos)) % len(photos)
    return PhotoDocument(title, note, photos)


def from_text(text, title):
    """A piece of text dropped or pasted (not a file)."""
    decoded = normalize_text(text)
    if not decoded.strip():
        raise DocumentError(_("The shared text is empty."))
    return TextDocument(title, "", decoded)


# Qt's plugins also read documents and drawings, which are not photos (and
# Android's decoder does not read them).
_NOT_PHOTOS = {b"pdf", b"eps", b"epsf", b"epsi", b"ps", b"svg", b"svgz"}


def _photo(path):
    """The photo at `path`, or None if it is not an image Qt can read."""
    if not os.path.isfile(path):
        return None
    try:
        with _qt_name(path) as name:
            r = _image_reader(name, path)
            if bytes(r.format()).lower() in _NOT_PHOTOS:
                return None
            size = r.size()
            if not size.isValid() or size.width() <= 0 or size.height() <= 0:
                if not r.canRead():
                    return None
                img = r.read()  # some formats tell their size only by reading
                if img.isNull():
                    return None
                size = img.size()
                r = _image_reader(name, path)
            try:
                turned = bool(r.transformation().value & 4)  # EXIF orientations 5..8
            except (AttributeError, TypeError):
                turned = False
    except OSError:
        return None
    w, h = size.width(), size.height()
    if turned:
        w, h = h, w
    return Photo(path, image_dpi(path), w, h)


def _pdf_error(err):
    E = QPdfDocument.Error
    if err == E.FileNotFound:
        return _("The file cannot be read.")
    if err == E.UnsupportedSecurityScheme:
        return _("This PDF's encryption cannot be decrypted here.")
    if err == E.InvalidFileFormat:
        return _("The file is not a PDF, or it is damaged.")
    return _("The PDF cannot be opened.")


def _no_pdf():
    return DocumentError(_("PDF files cannot be opened: the Qt PDF module (QtPdf) "
                           "is not installed."))


# QtPdf initialises pdfium (which scans the system's fonts: seconds) when the
# first QPdfDocument is made and shuts it down with the last: one stays.
_pdfium_keeper = None
_pdfium_lock = threading.Lock()


def warm_up_pdf():
    """Initialises pdfium once for the process (it takes a few seconds on
    systems with many fonts); later PDFs open at once. Any thread."""
    global _pdfium_keeper
    if not HAVE_PDF:
        return
    with _pdfium_lock:
        if _pdfium_keeper is None:
            keeper = QPdfDocument()
            app = QCoreApplication.instance()
            if app is not None:  # it outlives the worker thread that made it
                keeper.moveToThread(app.thread())
            _pdfium_keeper = keeper


def _load_pdf(path, password=None):
    warm_up_pdf()
    d = QPdfDocument()
    if password is not None:
        d.setPassword(password)
    try:
        with _qt_name(path) as name:  # QtPdf keeps a file of its own open
            return d, d.load(name)
    except OSError:
        return d, QPdfDocument.Error.FileNotFound


def _pdf_page_count(path, password=None):
    d, err = _load_pdf(path, password)
    try:
        if err != QPdfDocument.Error.None_:
            raise DocumentError(_pdf_error(err))
        return d.pageCount()
    finally:
        d.close()


def open_pdf(locked):
    """Opens a PDF that may be protected (an empty user password is tried by
    pdfium itself); raises PasswordNeeded if it needs a password."""
    if not HAVE_PDF:
        raise _no_pdf()
    d, err = _load_pdf(locked.path)
    try:
        if err == QPdfDocument.Error.None_:
            return PdfDocument(locked.name, locked.path, locked.note, d.pageCount())
        if err == QPdfDocument.Error.IncorrectPassword:
            raise PasswordNeeded(locked)
        raise DocumentError(_pdf_error(err))
    finally:
        d.close()


def _password_variants(password):
    """As typed, then as SASLprep would store it (NFKC, no-break spaces as
    spaces), which some writers do for AES-256 files."""
    out = [password]
    prepped = unicodedata.normalize("NFKC", password).replace("\u00a0", " ")
    if prepped != password:
        out.append(prepped)
    return out


def unlock(locked, password):
    """Opens `locked` with `password` (worker thread). Raises WrongPassword
    or DocumentError."""
    if not HAVE_PDF:
        raise _no_pdf()
    for pw in _password_variants(password):
        d, err = _load_pdf(locked.path, pw)
        try:
            if err == QPdfDocument.Error.None_:
                return PdfDocument(locked.name, locked.path, locked.note, d.pageCount(), pw)
            if err != QPdfDocument.Error.IncorrectPassword:
                raise DocumentError(_pdf_error(err))
        finally:
            d.close()
    raise WrongPassword()


# -------------------------------------------------------------------- pages

class SheetPage:
    """One page placed on the sheet, ready to be painted band by band."""

    def paint(self, painter, top):
        """Paints onto `painter`'s device, a white band whose first row is
        row `top` of the sheet."""


class PageSource:
    """Pages to print, each placed on the sheet."""
    page_count = 0

    def page(self, index, paper, sx, sy, sheet, supersample=1):
        """Page `index` on a `paper` sheet drawn at (sx, sy) pixels per
        point, `sheet` = (width, height) pixels. `supersample` (PDFs): drawn
        that much larger and averaged down."""
        raise NotImplementedError

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class SelectedPages(PageSource):
    """Some pages of `source`, in the order of `pages` (0-based)."""

    def __init__(self, source, pages):
        self.source = source
        self.pages = list(pages)
        self.page_count = len(self.pages)

    def page(self, index, paper, sx, sy, sheet, supersample=1):
        return self.source.page(self.pages[index], paper, sx, sy, sheet, supersample)

    def close(self):
        self.source.close()


class _CanvasPage(SheetPage):
    """Drawn with a QPainter in sheet points: draw(painter, top_pt, bottom_pt)
    paints what lies between those heights (or more)."""

    def __init__(self, draw, sx, sy):
        self.draw = draw
        self.sx, self.sy = sx, sy

    def paint(self, painter, top):
        rows = painter.device().height()
        painter.save()
        painter.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing |
                               QPainter.SmoothPixmapTransform)
        painter.translate(0, -top)
        painter.scale(self.sx, self.sy)
        self.draw(painter, top / self.sy, (top + rows) / self.sy)
        painter.restore()


class _ImagePage(SheetPage):
    """An image at (x, y) on the sheet, shown only within `clip` (x0, y0,
    x1, y1 in sheet pixels)."""

    def __init__(self, image, x, y, clip):
        self.image, self.x, self.y, self.clip = image, x, y, clip

    def paint(self, painter, top):
        x0, y0, x1, y1 = self.clip
        rows = painter.device().height()
        if y1 <= top or y0 >= top + rows:
            return
        painter.save()
        painter.setClipRect(QRect(x0, y0 - top, x1 - x0, y1 - y0))
        painter.drawImage(self.x, self.y - top, self.image)
        painter.restore()


class _BlankPage(SheetPage):
    def paint(self, painter, top):
        pass


# PDF pages larger than this many sheets (Actual size of a big page) are
# rendered only where they show.
_WHOLE_PAGE_LIMIT = 1.5


class PdfSource(PageSource):
    """A PDF rendered by QtPdf (pdfium, as Android's PdfRenderer), each page
    whole at the size it is placed: no strips (pdfium culls bold text by its
    glyph boxes at strip edges). Annotations are not drawn, as in Android's
    print mode. `password` opens a protected file."""

    def __init__(self, path, scale=Scale.AUTO, orientation=Orientation.AUTO,
                 password=None):
        if not HAVE_PDF:
            raise _no_pdf()
        self.scale = scale
        self.orientation = orientation
        self.doc, err = _load_pdf(path, password)
        if err != QPdfDocument.Error.None_:
            self.doc.close()
            raise DocumentError(_pdf_error(err))
        self.page_count = self.doc.pageCount()

    def placement(self, index, paper):
        """(w, h, Placement) of page `index` in points."""
        size = self.doc.pagePointSize(index)
        w, h = size.width(), size.height()
        return w, h, Placement.of(w, h, paper, self.scale, self.orientation)

    def page(self, index, paper, sx, sy, sheet, supersample=1):
        w, h, pl = self.placement(index, paper)
        if w <= 0 or h <= 0:
            return _BlankPage()
        g = _pdf_geometry(w, h, pl, sx, sy, sheet)
        if g is None:
            return _BlankPage()
        page, vis = g
        ss = max(1, int(supersample))
        if ss == 1:
            img, whole = self._render(index, w, h, pl, page, vis, sheet)
        else:  # drawn larger, averaged down to the size placed
            gs = _pdf_geometry(w, h, pl, sx * ss, sy * ss, (sheet[0] * ss, sheet[1] * ss))
            if gs is None:
                return _BlankPage()
            img, whole = self._render(index, w, h, pl, gs[0], gs[1],
                                      (sheet[0] * ss, sheet[1] * ss))
            box = page if whole else vis
            img = img.convertToFormat(QImage.Format_ARGB32_Premultiplied).scaled(
                QSize(box[2] - box[0], box[3] - box[1]), Qt.IgnoreAspectRatio,
                Qt.SmoothTransformation)
        if img.isNull():
            raise DocumentError(_("The page cannot be drawn (out of memory?)."))
        origin = page if whole else vis
        return _ImagePage(img, origin[0], origin[1], vis)

    def _render(self, index, w, h, pl, page, vis, sheet):
        """The page image: whole (True) or only the visible part (False)."""
        X0, Y0, X1, Y1 = page
        PW, PH = X1 - X0, Y1 - Y0
        UW, UH = (PH, PW) if pl.rotated else (PW, PH)  # before turning
        whole = vis == page or PW * PH <= _WHOLE_PAGE_LIMIT * sheet[0] * sheet[1]
        o = QPdfDocumentRenderOptions()
        if whole:
            if pl.rotated:  # top edge to the left edge
                o.setRotation(QPdfDocumentRenderOptions.Rotation.Clockwise270)
            return self.doc.render(index, QSize(PW, PH), o), True
        # the visible part in the unturned page's pixels
        cx0, cy0, cx1, cy1 = (vis[0] - X0, vis[1] - Y0, vis[2] - X0, vis[3] - Y0)
        if pl.rotated:
            r = QRect(UW - cy1, cx0, cy1 - cy0, cx1 - cx0)
        else:
            r = QRect(cx0, cy0, cx1 - cx0, cy1 - cy0)
        o.setScaledSize(QSize(UW, UH))
        o.setScaledClipRect(r)
        img = self.doc.render(index, r.size(), o)
        if pl.rotated and not img.isNull():
            img = img.transformed(QTransform().rotate(-90))
        return img, False

    def close(self):
        if self.doc is not None:
            self.doc.close()
            self.doc = None


def _pdf_geometry(w, h, pl, sx, sy, sheet):
    """((X0, Y0, X1, Y1) of the page, (x0, y0, x1, y1) of what shows) in
    whole sheet pixels, or None if nothing shows."""
    box = pl.matrix.post_scale(sx, sy).map_rect(Rect(0.0, 0.0, w, h))
    X0, Y0, X1, Y1 = (int(round(box.left)), int(round(box.top)),
                      int(round(box.right)), int(round(box.bottom)))
    if X1 <= X0 or Y1 <= Y0:
        return None
    ax0, ay0, ax1, ay1 = pixel_rect(pl.clip.scaled(sx, sy))
    vis = (max(X0, ax0, 0), max(Y0, ay0, 0), min(X1, ax1, sheet[0]), min(Y1, ay1, sheet[1]))
    if vis[2] <= vis[0] or vis[3] <= vis[1]:
        return None
    return (X0, Y0, X1, Y1), vis


class ImagesSource(PageSource):
    """Photos, one per page, decoded at most about `max_side` pixels (more
    for big photos), drawn with bilinear filtering like Android."""

    def __init__(self, photos, style=None, max_side=PRINT_IMAGE_SIDE):
        self.photos = photos
        self.style = style or PhotoStyle()
        self.max_side = max_side
        self.page_count = len(photos)
        self._cached = -1
        self._image = None
        self._scale_down = 1.0

    def _load(self, index):
        if index == self._cached:
            return self._image
        self._image = None
        self._cached = index
        path = self.photos[index].path
        try:
            with _qt_name(path) as name:
                r = _image_reader(name, path)
                r.setAutoTransform(True)  # EXIF orientation
                r.setAllocationLimit(1024)  # MB; Qt's 256 refuses big 16-bit photos
                raw = r.size()
                # A4 at 600 dpi is about 5000 x 7000 pixels: no need for more.
                sample = 1
                if raw.isValid():
                    while max(raw.width(), raw.height()) // (sample * 2) >= self.max_side:
                        sample *= 2
                    if sample > 1:
                        r.setScaledSize(QSize(max(1, raw.width() // sample),
                                              max(1, raw.height() // sample)))
                img = r.read()
        except OSError:
            return None
        if img.isNull():
            return None
        if img.format() not in (QImage.Format_RGB32, QImage.Format_ARGB32_Premultiplied):
            img = img.convertToFormat(QImage.Format_ARGB32_Premultiplied
                                      if img.hasAlphaChannel() else QImage.Format_RGB32)
        self._scale_down = (max(raw.width(), raw.height()) / max(img.width(), img.height())
                            if raw.isValid() else 1.0)
        self._image = img
        return img

    def page(self, index, paper, sx, sy, sheet, supersample=1):
        photo = self.photos[index]
        img = self._load(index)
        if img is None:
            raise DocumentError(_("Cannot read image %s") % display_name(photo.path))
        scale = self.style.scale_for(photo)
        # in points for ACTUAL; any unit will do for the others
        unit = self._scale_down * 72.0 / photo.dpi if scale is Scale.ACTUAL else 1.0
        pl = Placement.of(img.width() * unit, img.height() * unit, paper, scale,
                          self.style.orientation, self.style.margin_pt)
        m = Affine(unit, 0.0, 0.0, unit, 0.0, 0.0).then(pl.matrix).to_qtransform()
        clip = QRectF(pl.clip.left, pl.clip.top, pl.clip.width, pl.clip.height)

        def draw(painter, top_pt, bottom_pt):
            painter.setClipRect(clip, Qt.IntersectClip)
            painter.setTransform(m, True)
            painter.drawImage(0, 0, img)
        return _CanvasPage(draw, sx, sy)

    def close(self):
        self._image = None
        self._cached = -1


class TextSource(PageSource):
    """TextPages for printing; it may be shared with the preview."""

    def __init__(self, pages):
        self.pages = pages
        self.page_count = pages.page_count

    def page(self, index, paper, sx, sy, sheet, supersample=1):
        def draw(painter, top_pt, bottom_pt):
            self.pages.draw(index, painter, top_pt, bottom_pt)
        return _CanvasPage(draw, sx, sy)


# --------------------------------------------------------------- text pages

def _text_font(family, pixel_size):
    f = QFont(family)
    f.setStyleHint({"monospace": QFont.TypeWriter, "serif": QFont.Serif}.get(
        family, QFont.SansSerif))
    f.setPixelSize(max(1, int(round(pixel_size))))
    f.setHintingPreference(QFont.PreferNoHinting)  # linear metrics, as Android
    return f


class TextLayoutError(DocumentError):
    """The text cannot be laid out with these settings."""


class TextPages:
    """`text` set in pages for one paper size and style: lines wrap at the
    margins and a form feed starts a new page. Laying out a long text takes
    a while: build it on a worker thread."""
    K = 8                # layout units per point
    HEADER_PT = 8.0
    HEADER_GAP = 4 * MM_PT
    LONG_RUN = 5000      # characters without a space: see _layout

    def __init__(self, text, title, paper, style):
        self.title = title
        self.paper = paper
        self.style = style
        self.margin = max(style.margin_pt, HARDWARE_MARGIN_PT)
        self.header_height = self.HEADER_PT * 1.3 + self.HEADER_GAP if style.header else 0.0
        K = self.K
        self.font = _text_font(style.font.family, style.size_pt * K)
        self.head_font = _text_font("sans-serif", self.HEADER_PT * K)
        self.width = int((paper.width_pt - 2 * self.margin) * K)
        self.height = int((paper.height_pt - 2 * self.margin - self.header_height) * K)
        size = style.size_pt * K
        if self.width < size * 8 or self.height < size * 3:
            raise TextLayoutError(_("The margins leave no room for text on %s paper.")
                                  % paper.label)
        self._option = QTextOption()
        self._option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self._option.setTextDirection(Qt.LayoutDirectionAuto)
        self._anywhere = QTextOption(self._option)
        self._anywhere.setWrapMode(QTextOption.WrapAnywhere)
        self._fm = QFontMetricsF(self.font)
        self._draw_lock = threading.Lock()  # the preview and a job may share it
        self._drawn = threading.local()     # .layouts: see _layout_to_draw
        probe = self._layout("x")
        self._line_height = probe.lineAt(0).height()
        self._pages = []  # [[(paragraph, first line, end line), ...], ...]
        sections = text.split("\f")
        last = len(sections) - 1
        for i, raw in enumerate(sections):
            section = raw[:-1] if raw.endswith("\n") else raw
            if i == last and i > 0 and not section:
                break  # a final page break
            self._add_section(section)

    @property
    def page_count(self):
        return len(self._pages)

    def _layout(self, para):
        layout = QTextLayout(para, self.font)
        # Qt looks for the end of the word for every line it breaks: in a
        # long run with no break that is quadratic (minutes for a line of a
        # few MB), and the run is broken anywhere all the same. Breaking a
        # paragraph with such a run anywhere is quick.
        long_run = len(para) > self.LONG_RUN and \
            max(map(len, para.split()), default=0) > self.LONG_RUN
        layout.setTextOption(self._anywhere if long_run else self._option)
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(self.width)
        layout.endLayout()
        return layout

    def _line_heights(self, para):
        # ASCII that fits the width is one line of the usual height. Every
        # glyph is wider than a layout unit, so a paragraph longer than the
        # width in units cannot fit; and Qt's advance (26.6 fixed point)
        # wraps round for strings of millions of units.
        if para.isascii() and len(para) <= self.width and \
                self._fm.horizontalAdvance(para) <= self.width - self.K:
            return (self._line_height,)
        layout = self._layout(para)
        return tuple(layout.lineAt(i).height() for i in range(layout.lineCount()))

    def _layout_to_draw(self, para):
        """The layout of `para` for drawing: the last two are kept, per
        thread (Qt's layouts belong to the thread that made them), as a
        long paragraph is drawn again for every band of the sheet."""
        kept = getattr(self._drawn, "layouts", None)
        if kept is None:
            kept = self._drawn.layouts = []
        for p, layout in kept:
            if p is para:
                return layout
        layout = self._layout(para)
        kept.insert(0, (para, layout))
        del kept[2:]
        return layout

    def _add_section(self, s):
        """One section between page breaks, a paragraph per line of text.
        A page is a list of (paragraph, first line, end line, height)."""
        page = []
        used = 0.0
        for para in s.split("\n"):
            heights = self._line_heights(para)
            first = 0
            for i, h in enumerate(heights):
                if used > 0 and used + h > self.height:  # the page is full
                    if i > first:
                        page.append((para, first, i, sum(heights[first:i])))
                    self._pages.append(page)
                    page = []
                    used = 0.0
                    first = i
                used += h
            if len(heights) > first:
                page.append((para, first, len(heights), sum(heights[first:])))
        self._pages.append(page)

    def draw(self, index, painter, top_pt=None, bottom_pt=None):
        """Draws page `index` with `painter` in sheet points; paragraphs
        wholly outside top_pt..bottom_pt (sheet points) may be left out."""
        with self._draw_lock:
            self._draw(index, painter, top_pt, bottom_pt)

    def _draw(self, index, painter, top_pt, bottom_pt):
        K = self.K
        y0 = self.margin + self.header_height
        slack = 2 * self._line_height  # accents and descenders beyond the line
        lo = -1e18 if top_pt is None else (top_pt - y0) * K - slack
        hi = 1e18 if bottom_pt is None else (bottom_pt - y0) * K + slack
        painter.save()
        painter.translate(self.margin, y0)
        painter.scale(1.0 / K, 1.0 / K)
        painter.setPen(QColor(0, 0, 0))
        y = 0.0
        for para, first, end, height in self._pages[index]:
            if y > hi:
                break
            if y + height >= lo:
                layout = self._layout_to_draw(para)
                ly = y
                for i in range(first, end):
                    line = layout.lineAt(i)
                    line.draw(painter, QPointF(0, ly - line.y()))
                    ly += line.height()
            y += height
        painter.restore()
        if self.style.header and (top_pt is None or (
                top_pt <= self.margin + self.header_height + 1 and bottom_pt >= self.margin - 1)):
            self._draw_header(index, painter)

    def _draw_header(self, index, painter):
        K = self.K
        right = _("Page %(page)d of %(pages)d") % {"page": index + 1, "pages": self.page_count}
        pw = self.paper.width_pt
        fm = QFontMetricsF(self.head_font)
        right_width = fm.horizontalAdvance(right) / K
        room = pw - 2 * self.margin - right_width - 6 * MM_PT
        name = fm.elidedText(self.title, Qt.ElideMiddle, max(0.0, room) * K)
        baseline = self.margin + self.HEADER_PT
        painter.save()
        painter.setFont(self.head_font)
        painter.setPen(QColor(0, 0, 0))
        painter.scale(1.0 / K, 1.0 / K)
        painter.drawText(QPointF(self.margin * K, baseline * K), name)
        painter.drawText(QPointF((pw - self.margin - right_width) * K, baseline * K), right)
        painter.restore()
        pen = QPen(QColor(0, 0, 0), 0.4)
        pen.setCapStyle(Qt.FlatCap)
        painter.save()
        painter.setPen(pen)
        ry = self.margin + self.HEADER_PT * 1.3
        painter.drawLine(QPointF(self.margin, ry), QPointF(pw - self.margin, ry))
        painter.restore()


# ------------------------------------------------------------------- drawing

BAND_BYTES = 16 << 20  # about this much RGB per band


def band_rows(width, height):
    """Rows per band of a sheet `width` pixels wide (about 16 MB of RGB)."""
    return max(32, min(height, BAND_BYTES // (width * 3)))


def sheet_bands(source, index, paper, width, height, stop=None, rows=None):
    """Page `index` of `source` on a white `paper` sheet of width x height
    pixels, as RGB bands (bytearrays of whole rows, 3 bytes per pixel, no
    padding) from the top. `stop()` (polled between bands) -> Cancelled."""
    _check(stop)
    sx, sy = device_scale(paper, width, height)
    page = source.page(index, paper, sx, sy, (width, height))
    rows = rows or band_rows(width, height)
    for top in range(0, height, rows):
        _check(stop)
        n = min(rows, height - top)
        buf = bytearray(b"\xff") * (width * 3 * n)
        img = QImage(buf, width, n, width * 3, QImage.Format_RGB888)
        p = QPainter(img)
        page.paint(p, top)
        p.end()
        del p, img
        yield buf


def render_sheet(source, index, paper, width, height, stop=None):
    """The whole sheet as one RGB888 QImage (mind the memory at 600 dpi)."""
    img = QImage(width, height, QImage.Format_RGB888)
    img.fill(QColor(255, 255, 255))
    sx, sy = device_scale(paper, width, height)
    page = source.page(index, paper, sx, sy, (width, height))
    _check(stop)
    p = QPainter(img)
    page.paint(p, 0)
    p.end()
    return img


def preview_height(paper, width):
    """The height of a `width`-pixel preview of a `paper` sheet."""
    return int(width * paper.height_pt / paper.width_pt + 0.5)


def render_preview(source, index, paper, width=PREVIEW_PX, supersample=1):
    """A picture of page `index` as it lands on the sheet, `width` pixels
    wide (RGB888). `supersample` (bold PDFs: 8 at 480 px): drawn larger and
    averaged down, for lines thinner than a preview pixel (which pdfium
    draws a whole pixel wide) to look as they print."""
    height = preview_height(paper, width)
    img = QImage(width, height, QImage.Format_RGB888)
    img.fill(QColor(255, 255, 255))
    sx, sy = device_scale(paper, width, height)
    page = source.page(index, paper, sx, sy, (width, height), supersample)
    p = QPainter(img)
    page.paint(p, 0)
    p.end()
    return img
