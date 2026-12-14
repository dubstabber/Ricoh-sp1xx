"""Printing from the Print tab: the encoder, the previews, CUPS and the job
runner. No widgets; the UI runs these on worker threads.

The app renders every page itself at print resolution (printdoc), pipes it
as PPM (P6) into ricoh-sp1xx-encode (src/ddst-encode.c: the driver's C
pipeline - vendor grey weights, tone curve, dot gain, Scanned text,
halftone, toner save, JBIG, collated copies) and queues the finished stream
as a raw job on the printer's local CUPS queue (USB ricohsp:// or a print
server's ricohnet:// queue; raw jobs skip the CUPS filters).

API
  PrintOptions(paper, copies, xdpi, halftone, toner_save, scan_text,
               media_type, collate)    the Printer settings (Android's names)
  HALFTONES, SCAN_TEXT, MEDIA_TYPES, RESOLUTIONS, MAX_COPIES
  encoder_path() -> str                 raises EncoderMissing
  encoder_args(options, title, user) -> [str]

  PrintJob(document, styles, options, queue, pages=None, title=None,
           submitter=None, user=None, check=None)
    .run(progress=None) -> JobResult   worker thread; never raises for
                                        expected failures; check() (on the
                                        worker, right before the stream goes
                                        to CUPS) returns why not, or None
    .cancel() -> bool                  any thread: stops rendering at once;
                                        once queued, cancels the CUPS job
                                        (raises SubmitError if CUPS refuses)
    .cancelled_job                      the CUPS job it cancelled (or None)
  Progress(phase "render"|"send", page, pages, text)  passed to progress()
                                        on the worker thread
  JobResult(status "queued"|"cancelled"|"failed", job_id, sheets, message,
            error)                      message: translated, for the UI
  CupsSubmitter()                       .submit(queue, path, title) -> job
                                        id, .cancel(job_id); tests pass a fake

  prepare(doc, paper, styles, range_text, last_first, scan_level,
          width=PREVIEW_PX, stop=None) -> Prepared
                                        what Android's PrintPanel works out
                                        after each change: page count, order,
                                        range error, remarks, preview + note
  summary_text(doc, prepared), preview_label(prepared)   the texts shown
  make_preview(doc, paper, styles, index, scan_level, width, stop,
               image_side=PREVIEW_IMAGE_SIDE) -> (QImage, note)
  scan_preview(source, index, paper, width, level, stop) -> QImage | None
  bold_supersample(paper, width)        how much larger a bold PDF's preview
                                        is drawn (8 at PREVIEW_PX, 2 at 300 dpi)

  The preview window (previewwindow, opened by a click on the preview):
  LARGE_DPI, large_size(paper) -> (width, height)   its picture of the sheet
  make_large(doc, paper, styles, index, scan_level=0, stop=None)
      -> (QImage, note)                 make_preview at large_size, photos
                                        decoded at print size
  page_title(kind, count, order, i)     "Page 2 of 4", "Photo 1 of 3"...

Threads: PrintJob.run, prepare and the previews block (rendering, the
encoder, CUPS): call them on a worker thread and hand results (and
progress, called on that thread) to the GUI thread with signals. QImages
may cross threads. A Document may serve the previews and a job at once.

Errors: EncoderError (EncoderMissing), SubmitError, printdoc.DocumentError,
printdoc.Cancelled (a `stop` callable returned True). str(e) is for the user.
"""
import getpass
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass

from PySide6.QtGui import QImage

from . import cupsq
from .i18n import _
from .printdoc import (BOLD_PREVIEW_SUPERSAMPLE, PREVIEW_IMAGE_SIDE,
                       PREVIEW_PX, PRINT_IMAGE_SIDE, Cancelled, DocumentError,
                       SelectedPages, _check, preview_height, render_preview,
                       sheet_bands)
from .printlayout import (Paper, PageRangeError, describe_pages,
                          page_count_text, page_order, parse_page_ranges,
                          sheet_pixels)

_HERE = os.path.dirname(os.path.abspath(__file__))

HALFTONES = ("Photo", "Text", "Graphics", "Diffusion", "Threshold")
#: RicohScanText values; the index is the level (0 off, 1..3).
SCAN_TEXT = ("Off", "Darker", "Bold", "Bolder")
MEDIA_TYPES = ("PlainAndRecycle", "Plain", "Recycle", "Thin", "Thick1",
               "Thick", "Envelope", "Transparency")
RESOLUTIONS = (600, 1200)  # 600 x 600 or 1200 x 600 dpi
MAX_COPIES = 99
LARGE_DPI = 300  # the preview window's picture: half the print's resolution


@dataclass(frozen=True)
class PrintOptions:
    """What the user chose for a job (values as in the PPD and on Android)."""
    paper: Paper = Paper.A4
    copies: int = 1
    xdpi: int = 600             # 600 or 1200 (1200 x 600 dpi)
    halftone: str = "Photo"     # HALFTONES
    toner_save: bool = False
    scan_text: str = "Off"      # SCAN_TEXT: scanned pages darker, bolder
    media_type: str = "PlainAndRecycle"  # MEDIA_TYPES
    collate: bool = True

    @property
    def scan_level(self):
        return SCAN_TEXT.index(self.scan_text)


# ------------------------------------------------------------------ encoder

class EncoderError(Exception):
    """The encoder failed; str(e) is for the user."""


class EncoderMissing(EncoderError):
    def __init__(self):
        super().__init__(_("The ricoh-sp1xx-encode tool is not installed."))


class SubmitError(Exception):
    """CUPS did not take (or cancel) the job; str(e) is for the user."""


def encoder_path():
    """$RICOH_SP1XX_ENCODE, then build/ddst-encode of a source checkout,
    then ricoh-sp1xx-encode on PATH. Raises EncoderMissing."""
    env = os.environ.get("RICOH_SP1XX_ENCODE")
    if env:
        return env
    dev = os.path.join(_HERE, "..", "..", "build", "ddst-encode")
    if os.access(dev, os.X_OK):
        return os.path.abspath(dev)
    found = shutil.which("ricoh-sp1xx-encode")
    if not found:
        raise EncoderMissing()
    return found


def encoder_args(options, title, user):
    """ricoh-sp1xx-encode options for a job (pages come as sheet-sized P6)."""
    o = options
    args = ["-r", str(o.xdpi),
            "-s", "%.4fx%.4f" % (o.paper.width_pt, o.paper.height_pt),
            "-m", o.media_type, "-h", o.halftone, "-S", o.scan_text,
            "-n", str(o.copies), "-U", user, "-T", title]
    if o.toner_save:
        args.append("-t")
    if not o.collate:
        args.append("-u")
    return args


class _Encoder:
    """One ricoh-sp1xx-encode process fed with pages on stdin; stderr is
    collected on a thread (one line per page, then errors)."""

    def __init__(self, args, stdout):
        try:
            self.proc = subprocess.Popen([encoder_path()] + args, stdin=subprocess.PIPE,
                                         stdout=stdout, stderr=subprocess.PIPE)
        except OSError as e:
            if isinstance(e, FileNotFoundError):
                raise EncoderMissing()
            raise EncoderError(_("The encoder cannot be started: %s") % e.strerror)
        self.lines = []
        self._err = threading.Thread(target=self._read_errors, daemon=True)
        self._err.start()

    def _read_errors(self):
        for raw in self.proc.stderr:
            self.lines.append(raw.decode("utf-8", "replace").rstrip())

    def write_page(self, width, height, bands):
        """Sends one P6 page: its header, then the bands (bytes)."""
        w = self.proc.stdin
        w.write(b"P6\n%d %d\n255\n" % (width, height))
        for band in bands:
            w.write(band)

    def finish(self):
        """Ends the input and waits: the exit status."""
        try:
            self.proc.stdin.close()
        except OSError:  # it went away: its status says why
            pass
        rc = self.proc.wait()
        self._err.join()
        self.proc.stderr.close()
        return rc

    def kill(self):
        try:
            self.proc.kill()
        except OSError:
            pass

    def error(self, scan_text=False):
        """What went wrong, from its messages."""
        lines = [ln for ln in self.lines if ln and not re.match(r"page \d+: ", ln)]
        errors = [ln[len("ERROR: "):] for ln in lines if ln.startswith("ERROR: ")]
        if scan_text and any("Scanned text" in e for e in errors):
            return _("Not enough memory to print this page with Scanned text: try it off.")
        if errors:
            return errors[-1]
        if lines:
            return lines[-1]
        return _("the encoder stopped (status %d)") % self.proc.returncode


def _read_all(stream, out):
    out.append(stream.read())


def scan_preview(source, index, paper, width=PREVIEW_PX, level=1, stop=None):
    """A preview with Scanned text at `level` (1..3): page `index` drawn at
    600 dpi as it prints, processed by the encoder's preview mode (-G, the
    C code of src/scantext.c) and box-filtered to `width` pixels (RGB888
    QImage). None if that cannot be done (no encoder, out of memory).
    `stop()` (polled between bands) -> Cancelled."""
    height = preview_height(paper, width)
    W, H = sheet_pixels(paper, 600)
    try:
        path = encoder_path()
        proc = subprocess.Popen(
            [path, "-G", "-r", "600", "-S", SCAN_TEXT[level], "-P", "%dx%d" % (width, height)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (EncoderError, OSError):
        return None
    out = []
    reader = threading.Thread(target=_read_all, args=(proc.stdout, out), daemon=True)
    reader.start()
    try:
        proc.stdin.write(b"P6\n%d %d\n255\n" % (W, H))
        for band in sheet_bands(source, index, paper, W, H, stop):
            proc.stdin.write(band)
    except (OSError, ValueError):  # it went away (out of memory?)
        proc.kill()
    except BaseException:  # Cancelled, or a page that cannot be drawn
        proc.kill()
        raise
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        rc = proc.wait()
        reader.join()
        proc.stdout.close()
    data = out[0] if out else b""
    m = re.match(rb"P5\s(\d+)\s(\d+)\s255\s", data)  # one whitespace before the pixels
    if rc != 0 or m is None:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    pixels = data[m.end():]
    if (w, h) != (width, height) or len(pixels) != w * h:
        return None
    img = QImage(pixels, w, h, w, QImage.Format_Grayscale8)
    return img.convertToFormat(QImage.Format_RGB888)


def bold_supersample(paper, width):
    """How much larger a bold PDF's preview `width` pixels wide is drawn
    (render_preview's `supersample`): the least power of two that draws it
    at least as finely as the 600-dpi print (width + 1: `width` was
    rounded, maybe down), at most BOLD_PREVIEW_SUPERSAMPLE: 8 at 480 pixels
    for every paper, 2 at 300 dpi (as Android's boldSupersample)."""
    full = int(paper.width_pt / 72 * 600 + 0.5)
    ss = 1
    while ss < BOLD_PREVIEW_SUPERSAMPLE and (width + 1) * ss < full:
        ss *= 2
    return ss


def large_size(paper, dpi=LARGE_DPI):
    """(width, height) of the preview window's picture of a `paper` sheet:
    at `dpi`, the height rounded as the preview's (A4: 2480 x 3507)."""
    width = int(paper.width_pt / 72 * dpi + 0.5)
    return width, preview_height(paper, width)


def make_preview(doc, paper, styles, index, scan_level=0, width=PREVIEW_PX, stop=None,
                 image_side=PREVIEW_IMAGE_SIDE):
    """(QImage, note) of page `index` as Android's panel previews it, `width`
    pixels wide: with Scanned text the page goes through the encoder at 600
    dpi (photos at full size); else, or if that fails ("Preview without
    Scanned text"), the plain preview with photos decoded at about
    `image_side` pixels, bold PDFs supersampled (bold_supersample)."""
    scanned = None
    if scan_level > 0:
        with doc.open(paper, styles) as source:
            scanned = scan_preview(source, index, paper, width, scan_level, stop)
    _check(stop)
    if scanned is not None:
        return scanned, ""
    ss = bold_supersample(paper, width) if doc.kind == "pdf" and styles.pdf_bold > 0 else 1
    with doc.open(paper, styles, image_side) as source:
        img = render_preview(source, index, paper, width, ss)
    _check(stop)
    note = _("Preview without Scanned text") if scan_level > 0 else ""
    return img, note


def make_large(doc, paper, styles, index, scan_level=0, stop=None):
    """(QImage, note) of page `index` for the preview window: drawn as
    make_preview draws it, at large_size(paper), photos decoded at print
    size. `stop()` (polled between bands) -> Cancelled."""
    return make_preview(doc, paper, styles, index, scan_level, large_size(paper)[0], stop,
                        PRINT_IMAGE_SIDE)


# ---------------------------------------------------------------- preparing

@dataclass
class Prepared:
    """What the settings print (PrintPanel.Prepared)."""
    count: int = 0               # pages of the document
    order: list = None           # pages to print, in order; None if the range is wrong
    reversed: bool = False
    range_error: str = None      # for the Pages field
    remarks: str = ""
    preview: QImage = None
    preview_note: str = ""       # under the preview ("" if nothing to say)
    error: str = None            # the document cannot be prepared


def prepare(doc, paper, styles, range_text="", last_first=False, scan_level=0,
            width=PREVIEW_PX, stop=None):
    """Works out the pages and the preview after a change (worker thread;
    raises Cancelled once `stop()` is true). Page ranges and Last page
    first apply to PDFs and text, not photos."""
    if doc.kind == "photos":
        range_text, last_first = "", False
    try:
        count = doc.page_count(paper, styles)
        if count == 0:
            raise DocumentError(_("the document has no pages"))
        try:
            chosen = parse_page_ranges(range_text, count)
        except PageRangeError as e:
            return Prepared(count, None, last_first, str(e))
        order = page_order(chosen, last_first)
        _check(stop)
        img, note = make_preview(doc, paper, styles, order[0], scan_level, width, stop)
        remarks = doc.remarks(paper, styles)
        # no text to make bold: a scanned PDF, so point to Scanned text unless it is on
        if scan_level == 0 and doc.no_text_to_bold(styles):
            remarks += " " + _("Try Scanned text in Printer settings for scanned pages.")
        return Prepared(count, order, last_first, None, remarks, img, note)
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001 - shown to the user
        return Prepared(0, None, last_first, None, "", None, "", str(e) or type(e).__name__)


def summary_text(doc, p):
    """The lines shown about the prepared document (PrintPanel.show)."""
    if p.error is not None:
        lines = [_("%(name)s: cannot prepare the pages: %(error)s")
                 % {"name": doc.name, "error": p.error}]
    else:
        lines = [_("Ready: %(name)s (%(pages)s)") % {"name": doc.name,
                                                     "pages": page_count_text(p.count)}]
    order = p.order
    if order is not None and (len(order) != p.count or p.reversed):
        chosen = list(reversed(order)) if p.reversed else order
        every = len(order) == p.count
        if every and p.reversed:
            lines.append(_("Printing all pages, last page first."))
        elif every:
            lines.append(_("Printing all pages."))
        elif p.reversed:
            lines.append(_("Printing pages %s, last page first.") % describe_pages(chosen))
        else:
            lines.append(_("Printing pages %s.") % describe_pages(chosen))
    if doc.note:
        lines.append(doc.note)
    if p.remarks:
        lines.append(p.remarks)
    return "\n".join(lines)


def preview_label(p):
    """The text under the preview."""
    label = _("Preview") if p.count == 1 else \
        _("Preview of page %d, the first to print") % (p.order[0] + 1)
    return label if not p.preview_note else label + "\n" + p.preview_note


def page_title(kind, count, order, i):
    """The preview window's name of the `i`-th page to print, `order` being
    the pages to print (0-based) of a `count`-page document of `kind`."""
    page = order[i] + 1
    if kind == "photos":
        return _("Photo %(photo)d of %(photos)d") % {"photo": page, "photos": count}
    if count == 1:
        return _("Preview")
    # Page ranges are unique and sorted, either forwards or backwards.
    if len(order) == count and order[0] == 0:
        return _("Page %(page)d of %(pages)d") % {"page": page, "pages": count}
    return _("Page %(page)d (%(position)d of %(count)d to print)") % {
        "page": page, "position": i + 1, "count": len(order)}


# ------------------------------------------------------------------- CUPS

class CupsSubmitter:
    """Queues finished streams on the local CUPS server as raw jobs."""

    def submit(self, queue, path, title):
        """The job id of `path` queued on `queue`. Raises SubmitError."""
        try:
            return cupsq.print_raw(queue, path, title)
        except Exception as e:  # noqa: BLE001 - pycups/lp errors vary
            raise SubmitError(_("CUPS did not take the job: %s") % cupsq.error_text(e))

    def cancel(self, job_id):
        try:
            cupsq.cancel_raw(job_id)
        except Exception as e:  # noqa: BLE001
            raise SubmitError(_("The job could not be cancelled: %s") % cupsq.error_text(e))


# -------------------------------------------------------------------- jobs

@dataclass
class Progress:
    """How far a job is: phase "render" (page of pages being prepared) or
    "send" (the stream goes to CUPS); `text` is for the user."""
    phase: str
    page: int = 0
    pages: int = 0
    text: str = ""


@dataclass
class JobResult:
    status: str                  # "queued", "cancelled" or "failed"
    job_id: int = None           # the CUPS job, once queued
    sheets: int = 0              # pages including copies
    message: str = ""            # what to show
    error: str = ""              # why it failed; queued: why a cancel failed

    @property
    def ok(self):
        return self.status == "queued"


class PrintJob:
    """Prints `pages` (0-based, in order; None: all) of `document` with
    `styles` and `options` on CUPS `queue` (a queue name). run() renders the
    pages one at a time into the encoder, then queues the stream; cancel()
    may be called from any thread. `check()`, if given, is asked on the
    worker right before the stream goes to CUPS: a message (why not, for
    the user) fails the job, None lets it go."""

    def __init__(self, document, styles, options, queue, pages=None, title=None,
                 submitter=None, user=None, check=None):
        self.document = document
        self.styles = styles
        self.options = options
        self.queue = queue
        self.pages = None if pages is None else list(pages)
        self.title = cupsq.job_title(title or document.name)
        self.submitter = submitter or CupsSubmitter()
        self.user = user or _user()
        self.check = check
        self.job_id = None
        self.cancelled_job = None  # the CUPS job cancelled (once queued)
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._encoder = None

    @property
    def cancelled(self):
        return self._cancel.is_set()

    def cancel(self):
        """Stops the job: rendering stops at once (nothing is queued); a job
        already queued is cancelled in CUPS (SubmitError if that fails).
        True if there was something to stop."""
        with self._lock:
            self._cancel.set()
            enc, job = self._encoder, self.job_id
        if enc is not None:
            enc.kill()
            return True
        if job is not None:
            self.submitter.cancel(job)
            self.cancelled_job = job
            return True
        return False

    def _stop(self):
        return self._cancel.is_set()

    def run(self, progress=None):
        """Renders, encodes and queues the job (worker thread)."""
        report = progress or (lambda p: None)
        o = self.options
        out = None
        try:
            _check(self._stop)
            source = self.document.open(o.paper, self.styles)
            with source:
                order = list(range(source.page_count)) if self.pages is None else self.pages
                if not order:
                    raise DocumentError(_("No pages chosen."))
                if self.pages is not None:
                    source = SelectedPages(source, order)
                fd, out = tempfile.mkstemp(prefix="ricoh-print-", suffix=".prn")
                with os.fdopen(fd, "wb") as stream:
                    self._encode(source, len(order), stream, report)
            sheets = len(order) * o.copies
            _check(self._stop)
            if self.check is not None:  # the last word (a scan may have started)
                why = self.check()
                _check(self._stop)
                if why:
                    return JobResult("failed", None, 0, _("Printing failed: %s") % why, why)
            report(Progress("send", 0, 0, _("Sending to CUPS…")))
            job = self.submitter.submit(self.queue, out, self.title)
            with self._lock:
                self.job_id = job
                late = self._cancel.is_set()
            sent = _("Sent to CUPS as job %(job)d (%(pages)s).") % {
                "job": job, "pages": page_count_text(sheets)}
            if late:  # cancelled while it was being queued
                try:
                    self.submitter.cancel(job)
                except SubmitError as e:  # it is in CUPS: still to be cancelled
                    return JobResult("queued", job, sheets, "%s %s" % (sent, e), str(e))
                self.cancelled_job = job
                return JobResult("cancelled", job, sheets, _("Cancelled."))
            return JobResult("queued", job, sheets, sent)
        except Cancelled:
            return JobResult("cancelled", None, 0, _("Cancelled."))
        except Exception as e:  # noqa: BLE001 - reported to the user
            if self._cancel.is_set() and self.job_id is None:
                return JobResult("cancelled", None, 0, _("Cancelled."))
            detail = str(e) or type(e).__name__
            return JobResult("failed", self.job_id, 0, _("Printing failed: %s") % detail, detail)
        finally:
            if out is not None:
                try:
                    os.unlink(out)
                except OSError:
                    pass

    def _encode(self, source, n, stream, report):
        o = self.options
        W, H = sheet_pixels(o.paper, o.xdpi)
        enc = _Encoder(encoder_args(o, self.title, self.user), stream)
        with self._lock:
            self._encoder = enc
        if self._cancel.is_set():
            enc.kill()
        try:
            for i in range(n):
                _check(self._stop)
                report(Progress("render", i + 1, n, _("Preparing page %(page)d of %(pages)d…")
                                % {"page": i + 1, "pages": n}))
                enc.write_page(W, H, sheet_bands(source, i, o.paper, W, H, self._stop))
        except (BrokenPipeError, ValueError):  # it stopped: below
            pass
        except BaseException:
            enc.kill()
            enc.finish()
            raise
        finally:
            with self._lock:
                self._encoder = None
        rc = enc.finish()
        _check(self._stop)
        if rc != 0:
            raise EncoderError(_("The print stream could not be made: %s")
                               % enc.error(o.scan_text != "Off"))


def _user():
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return "ricoh-monitor"
