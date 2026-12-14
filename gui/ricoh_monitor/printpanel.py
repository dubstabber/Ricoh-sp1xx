"""The Print tab: print a PDF, photos or a text file on the selected printer,
as the Android app's print panel does (PrintPanel.kt).

The pages are rendered here at print resolution and encoded by
ricoh-sp1xx-encode (printdoc, printjob); the finished stream goes to the
selected printer's CUPS queue as a raw job. Opening, the preview (with the
bold copy of a PDF) and printing run on worker threads; a result that a
newer change overtook is dropped (generation counters). A click on the
preview shows the pages larger (previewwindow), drawn on workers too."""
import os
import time
import urllib.parse

import shiboken6

from PySide6.QtCore import (QCoreApplication, QEvent, QObject, QSize,
                            QStandardPaths, Qt, QThreadPool, QTimer, QUrl,
                            Signal)
from PySide6.QtGui import (QColor, QImage, QImageReader, QPainter, QPalette,
                           QPixmap)
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFileDialog, QFormLayout,
                               QFrame, QGroupBox, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QProgressBar,
                               QPushButton, QScrollArea, QSizePolicy, QSpinBox,
                               QVBoxLayout, QWidget)

from . import printdoc, printjob, previewwindow
from .i18n import _, pgettext
from .printdoc import TextFont
from .printlayout import Orientation, Paper
from .scanpanel import settings

PAGES_DELAY_MS = 400   # the Pages field is read this long after typing
SLOW_NOTICE_MS = 400   # "preparing the pages…" when it takes longer
QUIT_WAIT_MS = 30000   # quitting waits this long for workers to end
UNSEEN_JOB_S = 15      # a queued job never listed by CUPS: done already

# The choices, as on Android (labels, values and defaults; PrintPanel.kt).
ORIENTATION_LABELS = (_("Auto"), _("Portrait"), _("Landscape"))
PDF_SCALE_LABELS = (
    # xgettext: no-python-format
    _("Auto (100 % on matching paper)"),
    _("Fit to printable area"),
    _("Actual size (100 %)"))
# "Off" of these two in a context of its own: Polish says it otherwise than
# the printer's own settings' "Off" (as Android does).
BOLD_LABELS = (pgettext("print option", "Off"), _("Slightly bolder"),
               _("Bold"), _("Extra bold"))
PHOTO_SIZE_LABELS = (_("Fit to page"), _("Fill the page (crop)"),
                     _("Actual size (by its dpi)"))
FONT_LABELS = (_("Monospace"), _("Sans serif"), _("Serif"))
QUALITY_LABELS = ("600 dpi", "1200 × 600 dpi")
HALFTONE_LABELS = (_("Photo (smooth greys)"), _("Text (fine detail)"),
                   _("Graphics (line screen)"), _("Error diffusion"),
                   _("Black and white only"))
SCAN_TEXT_LABELS = (pgettext("print option", "Off"), _("Darker"),
                    _("Darker and bold"), _("Darker and extra bold"))
MEDIA_LABELS = (_("Plain & Recycled"), _("Plain"), _("Recycled"), _("Thin"),
                _("Thick"), _("Heavy (card stock)"), _("Envelope"),
                _("Transparency"))
ORIENTATIONS = tuple(Orientation)
FONTS = tuple(TextFont)
PAPERS = tuple(Paper)

_KINDS = {"pdf": _("PDF settings"), "photos": _("Photo settings"),
          "text": _("Text settings")}
_ERROR_COLOR = "#c62828"
_TEXT_FILES = ("txt", "text", "csv", "tsv", "md", "log", "ini", "conf",
               "json", "xml", "yaml", "yml", "py", "sh", "c", "h")


def _submit(fn, done=None, fail=None):
    from .app import submit  # the app's thread pool helper
    submit(fn, done, fail)


def _margin_label(mm):
    return _("Minimum (4.6 mm)") if mm == 0 else _("%d mm") % mm


# ------------------------------------------------------------------ QtPdf

def _os_ids(path="/etc/os-release"):
    """ID and ID_LIKE of /etc/os-release, lower case."""
    ids = set()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                key, _sep, value = line.strip().partition("=")
                if key in ("ID", "ID_LIKE"):
                    ids.update(value.strip("\"'").lower().split())
    except OSError:
        pass
    return ids


def qtpdf_package(ids=None, pyside_dir=None):
    """The package that brings PySide6's QtPdf here (None: unknown), or
    "pip" when PySide6 does not come from the distribution."""
    if pyside_dir is None:
        try:
            import PySide6
            pyside_dir = os.path.dirname(os.path.abspath(PySide6.__file__))
        except (ImportError, TypeError):
            pyside_dir = ""
    # sudo pip installs under /usr/local (Debian 12, Ubuntu 24.04 and
    # Linux Mint 22 do not package PySide6).
    if pyside_dir and (not pyside_dir.startswith("/usr/")
                       or pyside_dir.startswith("/usr/local/")):
        return "pip"
    ids = _os_ids() if ids is None else ids
    if ids & {"debian", "ubuntu"}:
        return "python3-pyside6.qtpdf"
    if "arch" in ids:
        return "qt6-webengine"       # pyside6's QtPdf needs it
    if ids & {"alpine", "postmarketos"}:
        return "qt6-qtwebengine"     # normally a dependency of py3-pyside6
    if ids & {"fedora", "rhel", "centos"}:
        return "qt6-qtpdf"           # normally a dependency of python3-pyside6
    return None


def qtpdf_hint(package=None):
    """What to install for PDFs (QtPdf is missing)."""
    package = package or qtpdf_package()
    if package == "pip":
        return _("Install the full PySide6 (pip install PySide6).")
    if package:
        return _("Install the package %s.") % package
    return _("Install your distribution's package of the Qt PDF module "
             "(python3-pyside6.qtpdf on Debian and Ubuntu, qt6-webengine on "
             "Arch Linux).")


def no_pdf_text():
    """Why PDFs cannot be printed here, and what to install."""
    return "%s %s" % (_("PDF files cannot be opened: the Qt PDF module "
                        "(QtPdf) is not installed."), qtpdf_hint())


def file_filters():
    """Filters for Choose file…: what can be printed, and all files."""
    skip = {"pdf", "eps", "epsf", "epsi", "ps", "svg", "svgz"}
    exts = ["pdf"] + sorted(
        {bytes(f).decode().lower()
         for f in QImageReader.supportedImageFormats()} - skip) + \
        list(_TEXT_FILES)
    # Qt's own dialog matches case-sensitively: PHOTO.JPG too
    pats = " ".join("*.%s *.%s" % (e, e.upper()) for e in exts)
    return ["%s (%s)" % (_("PDFs, photos and text files"), pats),
            "%s (*)" % _("All files")]


def local_file(url):
    """The path of a file: URL on this computer (a string or a QUrl), or
    None: file:///path or file://localhost/path. Its %-escapes are bytes
    (a file name need not be UTF-8, which Qt's toLocalFile() assumes)."""
    if isinstance(url, QUrl):
        url = url.toString(QUrl.FullyEncoded)
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() != "file" or \
            parts.netloc.lower() not in ("", "localhost"):
        return None
    return os.fsdecode(urllib.parse.unquote_to_bytes(parts.path)) or None


# ---------------------------------------------------------------- widgets

class SheetPreview(QWidget):
    """The first page to print on its sheet, scaled to fit (never larger
    than the image), with a thin grey frame as on Android. While it shows
    a page, a click on it (or Enter, Space) emits `activated`."""

    activated = Signal()

    def __init__(self):
        super().__init__()
        self.img = None
        self.placeholder = ""
        self._cache = None
        self._press = None  # where the left button went down on it
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(180, 240)
        self.setAccessibleName(_("Preview of the first page to print"))
        self.setFocusPolicy(Qt.NoFocus)

    def sizeHint(self):  # noqa: N802 - Qt naming
        return QSize(340, 480)

    def set_image(self, img):
        self.img = img if img is not None and not img.isNull() else None
        self._press = None
        self._cache = None
        shown = self.img is not None
        self.setFocusPolicy(Qt.StrongFocus if shown else Qt.NoFocus)
        if shown:
            self.setCursor(Qt.PointingHandCursor)
        else:
            self.unsetCursor()
        hint = _("Click the preview to see it larger") if shown else ""
        self.setToolTip(hint)
        self.setAccessibleDescription(hint)
        self.update()

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton and self.img is not None:
            self._press = event.position()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        press, self._press = self._press, None
        pos = event.position()
        if event.button() == Qt.LeftButton and press is not None and \
                self.img is not None and \
                self.rect().contains(pos.toPoint()) and \
                (pos - press).manhattanLength() < \
                QApplication.startDragDistance():
            event.accept()
            self.activated.emit()
        else:
            super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):  # noqa: N802
        if self.img is not None and not event.isAutoRepeat() and \
                event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            event.accept()
            self.activated.emit()
        else:
            super().keyPressEvent(event)

    def focusInEvent(self, event):  # noqa: N802
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event):  # noqa: N802
        super().focusOutEvent(event)
        self.update()

    def set_placeholder(self, text):
        self.placeholder = text
        self.update()

    def shown_size(self):
        """The size of the sheet on screen (logical pixels)."""
        if self.img is None:
            return QSize()
        room = (self.size() - QSize(2, 2)).boundedTo(self.img.size())
        return self.img.size().scaled(room, Qt.KeepAspectRatio)

    def paintEvent(self, _event):  # noqa: N802
        p = QPainter(self)
        if self.img is None:
            p.setPen(self.palette().color(QPalette.PlaceholderText))
            p.drawText(self.rect().adjusted(12, 12, -12, -12),
                       Qt.AlignCenter | Qt.TextWordWrap, self.placeholder)
            return
        size = self.shown_size()
        if size.isEmpty():
            return
        dpr = self.devicePixelRatioF()
        key = (size.width(), size.height(), dpr)
        if self._cache is None or self._cache[0] != key:
            pm = QPixmap.fromImage(self.img.scaled(
                round(size.width() * dpr), round(size.height() * dpr),
                Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
            pm.setDevicePixelRatio(dpr)
            self._cache = (key, pm)
        x = (self.width() - size.width()) // 2
        p.drawPixmap(x, 1, self._cache[1])
        p.setPen(self.palette().color(QPalette.Highlight) if self.hasFocus()
                 else QColor(0x9e, 0x9e, 0x9e))
        p.drawRect(x - 1, 0, size.width() + 1, size.height() + 1)
        p.end()


class PasswordDialog(QDialog):
    """Asks for a PDF's password; stays open (checking, then "Wrong
    password") until it opens or the user gives up (rejected)."""

    submitted = Signal(str)

    def __init__(self, parent, name):
        super().__init__(parent)
        self.setWindowTitle(_("Password needed"))
        self.setMinimumWidth(380)
        lay = QVBoxLayout(self)
        text = QLabel(_("“%s” is protected. Enter its password to print it.")
                      % name)
        text.setWordWrap(True)
        lay.addWidget(text)
        self.field = QLineEdit()
        self.field.setEchoMode(QLineEdit.Password)
        self.field.setPlaceholderText(_("Password"))
        self.field.returnPressed.connect(self._submit)
        lay.addWidget(self.field)
        self.show_box = QCheckBox(_("Show password"))
        self.show_box.toggled.connect(lambda on: self.field.setEchoMode(
            QLineEdit.Normal if on else QLineEdit.Password))
        lay.addWidget(self.show_box)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.hide()
        lay.addWidget(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.open_btn = buttons.addButton(_("Open"),
                                          QDialogButtonBox.AcceptRole)
        self.open_btn.setDefault(True)
        # Open checks the password first: the dialog is closed by the panel
        self.open_btn.clicked.connect(self._submit)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self.checking = False

    def _submit(self):
        if self.checking:
            return
        self.checking = True
        self.status.setStyleSheet("")
        self.status.setText(_("Checking…"))
        self.status.show()
        self.open_btn.setEnabled(False)
        self.submitted.emit(self.field.text())

    def wrong(self, text):
        """The password did not open it: say why, ask again."""
        self.checking = False
        self.status.setStyleSheet("color: %s" % _ERROR_COLOR)
        self.status.setText(text)
        self.status.show()
        self.open_btn.setEnabled(True)
        self.field.selectAll()
        self.field.setFocus()


class _Relay(QObject):
    """Carries a job's progress from its worker thread to the panel."""
    progressed = Signal(object)


class _WheelGuard(QObject):
    """The wheel over a choice that is not being edited scrolls the
    settings instead of changing the choice."""

    def __init__(self, scroll):
        super().__init__(scroll)
        self.scroll = scroll

    def eventFilter(self, obj, event):  # noqa: N802 - Qt naming
        if event.type() == QEvent.Wheel and not obj.hasFocus():
            QCoreApplication.sendEvent(self.scroll.viewport(), event)
            return True
        return False


# ------------------------------------------------------------------ panel

class PrintPanel(QWidget):
    """The document, its format's settings with a preview, the printer
    settings, and Print / Cancel. The window gives it the selected printer
    and its CUPS queue (set_printer)."""

    busy_changed = Signal(bool)  # True while a job is prepared and sent
    queue_changed = Signal()     # a job was queued or cancelled

    def __init__(self, parent=None):
        super().__init__(parent)
        self.prefs = settings()
        self.doc = None
        self.loading = False
        self.load_gen = 0        # a newer document overtakes an older one
        self.prepared = None     # (prepare_gen, printjob.Prepared)
        self.prepare_gen = 0     # bumped by every change: older results go
        self.quiet = False       # the panel itself is setting controls
        self.password_dialog = None
        self.viewer = None       # the preview window (PreviewWindow) or None
        self.printer = None      # the window's selected entry
        self.queue = None        # its CUPS queue (cupsq.Queue) or None
        self.cups_problem = None  # why no CUPS queue can be known (or None)
        self.job_printer = None  # the entry the running job prints on
        self.scanning_on = None  # the window's: entry -> this app scans it
        self.server_busy = None  # the window's: host -> "scanning"... (blocks)
        self.checking = False    # asking a print server before printing
        self.job = None          # the running printjob.PrintJob
        self.cancelling = None   # the job being cancelled
        self.queued = None       # [queue, job id, job, when, seen] in CUPS
        self.submitter = None    # None: CUPS (tests put a fake here)
        self.quitting = False
        self.warmed = False
        self._uses = {}          # id(doc) -> workers using it
        self._retired = {}       # id(doc) -> replaced doc to close when unused
        self._relay = _Relay(self)
        self._relay.progressed.connect(self._progress)
        self.prepare_timer = QTimer(self)
        self.prepare_timer.setSingleShot(True)
        self.prepare_timer.timeout.connect(self._prepare_now)
        self.slow_timer = QTimer(self)
        self.slow_timer.setSingleShot(True)
        self.slow_timer.timeout.connect(self._slow_notice)
        self.setAcceptDrops(True)
        self._build()
        self._show_format(None)
        self._update()

    # ---------------------------------------------------------------- UI

    def _build(self):
        top = QHBoxLayout(self)

        column = QWidget()
        left = QVBoxLayout(column)
        left.setContentsMargins(0, 0, 0, 0)

        box = QGroupBox(_("Document"))
        bl = QVBoxLayout(box)
        self.doc_text = QLabel("")
        self.doc_text.setWordWrap(True)
        self.doc_text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        bl.addWidget(self.doc_text)
        row = QHBoxLayout()
        self.choose_btn = QPushButton(_("Choose file…"))
        self.choose_btn.clicked.connect(self.choose)
        row.addWidget(self.choose_btn)
        row.addStretch(1)
        bl.addLayout(row)
        left.addWidget(box)

        # ---- the settings of the document's format, remembered per format
        self.format_box = QGroupBox("")
        form = self.format_form = QFormLayout(self.format_box)
        self.pages_edit = QLineEdit()
        self.pages_edit.setPlaceholderText(_("All (or e.g. 1-3, 5)"))
        self.pages_edit.textChanged.connect(
            lambda _t: None if self.quiet else self.prepare(PAGES_DELAY_MS))
        form.addRow(_("Pages:"), self.pages_edit)
        self.range_error = QLabel("")
        self.range_error.setWordWrap(True)
        self.range_error.setStyleSheet("color: %s" % _ERROR_COLOR)
        form.addRow(self.range_error)
        self.pdf_scale = self._combo(PDF_SCALE_LABELS, "pdf.scale", 0)
        self.pdf_orientation = self._combo(ORIENTATION_LABELS,
                                           "pdf.orientation", 0)
        self.pdf_bold = self._combo(BOLD_LABELS, "pdf.bold", 0)
        form.addRow(_("Scale:"), self.pdf_scale)
        form.addRow(_("Orientation:"), self.pdf_orientation)
        form.addRow(_("Bold text:"), self.pdf_bold)
        self.photo_size = self._combo(PHOTO_SIZE_LABELS, "photo.size", 0)
        self.photo_orientation = self._combo(ORIENTATION_LABELS,
                                             "photo.orientation", 0)
        self.photo_margin = self._combo(
            [_margin_label(mm) for mm in printdoc.PHOTO_MARGINS_MM],
            "photo.margin", 0)
        form.addRow(_("Size:"), self.photo_size)
        form.addRow(_("Orientation:"), self.photo_orientation)
        form.addRow(_("Margins:"), self.photo_margin)
        self.text_font = self._combo(FONT_LABELS, "text.font", 0)
        self.text_size = self._combo(
            [_("%d pt") % s for s in printdoc.TEXT_SIZES], "text.size",
            printdoc.TEXT_SIZES.index(10.0))
        self.text_margin = self._combo(
            [_("%d mm") % mm for mm in printdoc.TEXT_MARGINS_MM],
            "text.margin", printdoc.TEXT_MARGINS_MM.index(15))
        self.text_header = self._check(
            _("File name and page numbers at the top"), "text.header", True)
        form.addRow(_("Font:"), self.text_font)
        form.addRow(_("Text size:"), self.text_size)
        form.addRow(_("Margins:"), self.text_margin)
        form.addRow(self.text_header)
        self.reverse = QCheckBox(_("Last page first"))
        self.reverse.toggled.connect(
            lambda _on: None if self.quiet else self.prepare())
        form.addRow(self.reverse)
        left.addWidget(self.format_box)

        # ---- the printer settings, for every format
        box = QGroupBox(_("Printer settings"))
        pf = QFormLayout(box)
        self.paper_box = self._combo([p.label for p in PAPERS], "paper", 0)
        self.quality = self._combo(QUALITY_LABELS, "quality", 0, False)
        self.halftone = self._combo(HALFTONE_LABELS, "halftone", 0, False)
        self.scan_text = self._combo(SCAN_TEXT_LABELS, "scanText", 0)
        self.media = self._combo(MEDIA_LABELS, "media", 0, False)
        self.copies = QSpinBox()
        self.copies.setRange(1, printjob.MAX_COPIES)
        self.copies.setValue(self._pref("copies", 1, 1, printjob.MAX_COPIES))
        self.copies.valueChanged.connect(
            lambda n: None if self.quiet else self.prefs.setValue(
                "print/copies", n))
        self.toner_save = self._check(_("Toner save"), "tonerSave", False,
                                      False)
        pf.addRow(_("Paper size:"), self.paper_box)
        pf.addRow(_("Quality:"), self.quality)
        pf.addRow(_("Halftone:"), self.halftone)
        pf.addRow(_("Scanned text:"), self.scan_text)
        pf.addRow(_("Paper type:"), self.media)
        pf.addRow(_("Copies:"), self.copies)
        pf.addRow(self.toner_save)
        left.addWidget(box)
        left.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidget(column)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(column.sizeHint().width() +
                               scroll.verticalScrollBar().sizeHint().width())
        self.scroll = scroll
        top.addWidget(scroll, 0)

        right = QVBoxLayout()
        self.preview = SheetPreview()
        self.preview.set_placeholder(_(
            "Drop a PDF, photos or a text file here."))
        self.preview.activated.connect(self.show_larger)
        right.addWidget(self.preview, 1)
        self.preview_text = QLabel("")
        self.preview_text.setWordWrap(True)
        self.preview_text.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        right.addWidget(self.preview_text)
        top.addLayout(right, 1)

        # ---- where it prints, Print / Cancel, progress and the result
        self.target_note = QLabel("")
        self.target_note.setWordWrap(True)
        self.target_note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        right.addSpacing(6)
        right.addWidget(self.target_note)
        row = QHBoxLayout()
        row.addStretch(1)
        self.print_btn = QPushButton(_("Print"))
        self.print_btn.setDefault(True)
        self.print_btn.clicked.connect(self.print_now)
        row.addWidget(self.print_btn)
        self.cancel_btn = QPushButton(_("Cancel"))
        self.cancel_btn.clicked.connect(self.cancel)
        row.addWidget(self.cancel_btn)
        right.addLayout(row)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.hide()
        right.addWidget(self.progress)
        self.message = QLabel("")
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        right.addWidget(self.message)

        # Files dropped on a text field would land in it as text.
        for edit in self.findChildren(QLineEdit):
            edit.setAcceptDrops(False)
        self.controls = [self.pages_edit, self.pdf_scale,
                         self.pdf_orientation, self.pdf_bold,
                         self.photo_size, self.photo_orientation,
                         self.photo_margin, self.text_font, self.text_size,
                         self.text_margin, self.text_header, self.reverse,
                         self.paper_box, self.quality, self.halftone,
                         self.scan_text, self.media, self.copies,
                         self.toner_save]
        guard = _WheelGuard(scroll)
        for w in self.controls:
            if isinstance(w, (QComboBox, QSpinBox)):
                w.setFocusPolicy(Qt.StrongFocus)  # the wheel gives no focus
                w.installEventFilter(guard)

    def _pref(self, key, default, lo, hi):
        try:
            v = int(self.prefs.value("print/" + key, default))
        except (TypeError, ValueError):
            v = default
        return min(max(v, lo), hi)

    def _combo(self, labels, key, default, preview=True):
        """A choice saved under print/`key` (its index, as on Android); a
        change makes the preview again unless `preview` is False."""
        box = QComboBox()
        for label in labels:
            box.addItem(label)
        box.setCurrentIndex(self._pref(key, default, 0, len(labels) - 1))

        def changed(i):
            if self.quiet or i < 0:
                return
            self.prefs.setValue("print/" + key, i)
            if preview:
                self.prepare()
        box.currentIndexChanged.connect(changed)
        return box

    def _check(self, label, key, default, preview=True):
        box = QCheckBox(label)
        value = self.prefs.value("print/" + key, default)
        box.setChecked(value if isinstance(value, bool) else
                       str(value).lower() in ("true", "1"))

        def changed(on):
            if self.quiet:
                return
            self.prefs.setValue("print/" + key, bool(on))
            if preview:
                self.prepare()
        box.toggled.connect(changed)
        return box

    def say(self, text):
        self.message.setText(text)

    def _alive(self):
        return shiboken6.isValid(self) and not self.quitting

    # --------------------------------------------------------- the window

    def activate(self):
        """The tab was shown: start pdfium now (its start takes seconds),
        so the first PDF opens at once."""
        if not self.warmed:
            self.warmed = True
            if printdoc.HAVE_PDF:
                _submit(printdoc.warm_up_pdf)
        self._update()

    def set_printer(self, printer, queue, cups_problem=None):
        """The window's selection: the printer entry and its CUPS queue
        (None: it has none; `cups_problem`: the queues cannot be read)."""
        if self.queued is not None and \
                self.queued[0] != (queue.name if queue else None):
            self.queued = None  # its job stays on that printer's Status tab
        self.printer = printer
        self.queue = queue
        self.cups_problem = cups_problem
        self._update()

    def scan_changed(self):
        """A scan started or ended in this app."""
        job = self.job
        if job is not None and self.scanning_on and \
                self.scanning_on(self.job_printer):
            job.scan_started = True  # its worker checks before CUPS
        self._update()

    def printing_to(self):
        """The printer entry a job is being prepared or sent for (None)."""
        return self.job_printer if self.job is not None else None

    def jobs_listed(self, queue, active):
        """The window listed the active CUPS jobs (ids) of `queue`: Cancel
        stays for a queued job while CUPS still has it."""
        q = self.queued
        if q is None or q[0] != queue:
            return
        if q[1] in active:
            q[4] = True
            return
        if q[4] or time.monotonic() - q[3] > UNSEEN_JOB_S:
            self.queued = None
            self._update()

    def printing(self):
        return self.job is not None

    def busy(self):
        return self.job is not None or self.checking

    def shutdown(self, wait=True):
        """Application quits: stop rendering a job (one being queued is
        left to CUPS), drop previews, then (`wait`) let the workers end."""
        self.quitting = True
        self.prepare_gen += 1  # previews stop at their next band
        self.load_gen += 1
        self.prepare_timer.stop()
        self.slow_timer.stop()
        self._close_password_dialog()
        self._close_viewer()  # its draw stops
        job = self.job
        if job is not None and job.job_id is None and \
                getattr(job, "ui_phase", None) != "send":
            job.cancel()  # kills the encoder: nothing is queued
        if wait and (job is not None or any(self._uses.values())):
            QThreadPool.globalInstance().waitForDone(QUIT_WAIT_MS)

    # ----------------------------------------------------------- state

    def _ready(self):
        p = self.prepared
        return (self.doc is not None and not self.loading and p is not None
                and p[0] == self.prepare_gen and p[1].order is not None)

    def _why_not(self):
        """Why the selected printer cannot take a job now (None: it can)."""
        p = self.printer
        if not p:
            return _("No printer found. Connect the printer by USB and press "
                     "Refresh, or print through a print server (Print "
                     "server…).")
        if self.queue is None:
            if self.cups_problem:
                return self.cups_problem
            if p.get("remote"):
                return _("No printer on this computer prints to it: add it "
                         "with Print server….")
            return _("This printer has no CUPS queue: run install.sh, or "
                     "connect a print server (Print server…).")
        if self.scanning_on and self.scanning_on(p):
            return _("Wait until the scan has finished.")
        return None

    def _update(self):
        if not shiboken6.isValid(self):
            return
        printing = self.job is not None
        busy = self.busy()
        why = self._why_not()
        self.print_btn.setEnabled(self._ready() and not busy and
                                  why is None and not self.quitting)
        self.print_btn.setToolTip(why or "")
        if printing:  # where the job goes, whatever is selected meanwhile
            self.target_note.setText(_("Queue: %s") % self.job.queue)
        else:
            self.target_note.setText(why or _("Queue: %s") % self.queue.name)
        cancellable = printing or self.queued is not None
        self.cancel_btn.setVisible(cancellable)
        self.cancel_btn.setEnabled(cancellable and not self.cancelling)
        self.cancel_btn.setText(_("Cancel") if printing or not self.queued
                                else _("Cancel job"))
        self.choose_btn.setEnabled(not busy)
        for w in self.controls:
            w.setEnabled(not busy)

    # ----------------------------------------------------------- documents

    def choose(self):
        if self.busy():
            return
        start = self.prefs.value("print/folder", "") or \
            QStandardPaths.writableLocation(
                QStandardPaths.DocumentsLocation) or os.path.expanduser("~")
        paths, _chosen = QFileDialog.getOpenFileNames(
            self, _("Choose a PDF, photos or a text file"), start,
            ";;".join(file_filters()))
        if paths:
            self.prefs.setValue("print/folder", os.path.dirname(paths[0]))
            self.open_paths(paths)

    def open_paths(self, paths):
        """Opens files to print (Choose file…, a drop, the command line):
        one PDF, photos or one text file. False while printing."""
        paths = [os.path.abspath(os.path.expanduser(p)) for p in paths]
        if not paths or self.busy() or self.quitting:
            return False
        self._open(lambda: printdoc.load(paths))
        return True

    def open_text(self, text, title):
        """Prints a piece of text (dropped from another application)."""
        if self.busy() or self.quitting:
            return False
        self._open(lambda: printdoc.from_text(text, title))
        return True

    def _open(self, load):
        self._close_password_dialog()  # a newer document replaces it
        self.doc_text.setText(_("Opening…"))
        self._set_doc(None)
        self.prepared = None
        self.queued = None
        self.loading = True
        self.load_gen += 1
        gen = self.load_gen
        self._show_format(None)
        self.prepare()

        def work():
            try:
                return "doc", load()
            except printdoc.PasswordNeeded as e:
                return "password", e.locked
            except printdoc.DocumentError as e:
                return "error", str(e)
        _submit(work, lambda r: self._opened(gen, *r),
                lambda m: self._opened(gen, "error", m))

    def _opened(self, gen, what, value):
        if gen != self.load_gen or not self._alive():
            if what == "doc":
                value.close()  # a newer document, or the app quits
            return
        if what == "password":
            self._ask_password(value, gen)
            return
        self.loading = False
        if what == "doc":
            self._loaded(value)
        else:
            self._cannot_open(value)
        self._update()

    def _cannot_open(self, message):
        if not printdoc.HAVE_PDF and "QtPdf" in message:
            message += " " + qtpdf_hint()
        self.doc_text.setText(_("Cannot open the document: %s") % message)
        self._show_preview(None, "")

    def _loaded(self, doc):
        """Shows a newly opened document: all pages, first page first."""
        self._set_doc(doc)
        self.quiet = True
        self.pages_edit.setText("")
        self.reverse.setChecked(False)
        self.quiet = False
        self._show_format(doc.kind)
        self.doc_text.setText(_("%s: preparing the pages…") % doc.name)
        self.prepare()

    def _set_doc(self, doc):
        old, self.doc = self.doc, doc
        if old is not None and old is not doc:
            self._close_viewer()  # it shows the old one
            if self._uses.get(id(old)):
                self._retired[id(old)] = old  # closed when its workers end
                cancel = getattr(old, "cancel", None)
                if cancel is not None:
                    cancel()  # stops a bold copy still being made
            else:
                old.close()

    def _use(self, doc):
        self._uses[id(doc)] = self._uses.get(id(doc), 0) + 1

    def _release(self, doc):
        n = self._uses.get(id(doc), 1) - 1
        if n > 0:
            self._uses[id(doc)] = n
            return
        self._uses.pop(id(doc), None)
        old = self._retired.pop(id(doc), None)
        if old is not None:
            old.close()

    def _ask_password(self, locked, gen):
        """Asks for `locked`'s password until it opens or the user gives
        up; the password is only kept with the document, in memory."""
        self.doc_text.setText(_("“%s” is protected by a password.")
                              % locked.name)
        dlg = PasswordDialog(self, locked.name)
        dlg.setWindowModality(Qt.WindowModal)
        self.password_dialog = dlg

        def give_up():
            if self.password_dialog is not dlg:
                return
            self.password_dialog = None
            dlg.deleteLater()
            self.loading = False
            self.doc_text.setText(_("Not opened: “%s” needs its password.")
                                  % locked.name)
            self._show_preview(None, "")
            self._update()

        def submitted(password):
            def work():
                try:
                    return "doc", printdoc.unlock(locked, password)
                except printdoc.WrongPassword as e:
                    return "wrong", e.detail
                except printdoc.DocumentError as e:
                    return "error", str(e)
            _submit(work, lambda r: answered(password, *r),
                    lambda m: answered(password, "error", m))

        def answered(password, what, value):
            if gen != self.load_gen or self.password_dialog is not dlg or \
                    not self._alive():
                if what == "doc":
                    value.close()  # replaced meanwhile
                return
            if what == "wrong":
                dlg.wrong(_("Enter the password.") if not password else
                          value or _("Wrong password. Try again."))
                return
            self.password_dialog = None
            dlg.rejected.disconnect()
            dlg.accept()
            dlg.deleteLater()
            self.loading = False
            if what == "doc":
                self._loaded(value)
            else:
                self._cannot_open(value)
            self._update()
        dlg.submitted.connect(submitted)
        dlg.rejected.connect(give_up)
        dlg.open()
        dlg.field.setFocus()
        self._update()

    def _close_password_dialog(self):
        """Closes it without its Cancel action (a newer document, or the
        app quits)."""
        dlg, self.password_dialog = self.password_dialog, None
        if dlg is not None and shiboken6.isValid(dlg):
            dlg.rejected.disconnect()
            dlg.reject()
            dlg.deleteLater()

    def _show_format(self, kind):
        """Shows the settings of a document of `kind` (None: no document)."""
        self.format_box.setVisible(kind is not None)
        self.format_box.setTitle(_KINDS.get(kind, ""))
        form = self.format_form
        paged = kind in ("pdf", "text")
        form.setRowVisible(self.pages_edit, paged)
        form.setRowVisible(self.range_error, False)
        for w in (self.pdf_scale, self.pdf_orientation, self.pdf_bold):
            form.setRowVisible(w, kind == "pdf")
        for w in (self.photo_size, self.photo_orientation, self.photo_margin):
            form.setRowVisible(w, kind == "photos")
        for w in (self.text_font, self.text_size, self.text_margin,
                  self.text_header):
            form.setRowVisible(w, kind == "text")
        form.setRowVisible(self.reverse, paged)
        self._show_preview(None, "")
        if kind is None and not self.loading:
            intro = _("Print a PDF, photos or a text file: choose it here, "
                      "or drop it on this tab.")
            if not printdoc.HAVE_PDF:
                intro += "\n" + no_pdf_text()
            self.doc_text.setText(intro)

    def _show_preview(self, img, label):
        self.preview.set_image(img)
        self.preview.set_placeholder(
            "" if self.doc is not None or self.loading else
            _("Drop a PDF, photos or a text file here."))
        self.preview_text.setText(label)
        self.preview_text.setVisible(bool(label))

    # ------------------------------------------------------------ preparing

    def styles(self):
        """The format settings as chosen."""
        return printdoc.Styles(
            pdf_scale=printdoc.PDF_SCALES[self.pdf_scale.currentIndex()],
            pdf_orientation=ORIENTATIONS[self.pdf_orientation.currentIndex()],
            pdf_bold=self.pdf_bold.currentIndex(),
            photo=printdoc.PhotoStyle(
                size=printdoc.PHOTO_SIZES[self.photo_size.currentIndex()],
                orientation=ORIENTATIONS[
                    self.photo_orientation.currentIndex()],
                margin_pt=printdoc.margin_pt(printdoc.PHOTO_MARGINS_MM[
                    self.photo_margin.currentIndex()])),
            text=printdoc.TextStyle(
                font=FONTS[self.text_font.currentIndex()],
                size_pt=printdoc.TEXT_SIZES[self.text_size.currentIndex()],
                margin_pt=printdoc.margin_pt(printdoc.TEXT_MARGINS_MM[
                    self.text_margin.currentIndex()]),
                header=self.text_header.isChecked()))

    def options(self):
        """The printer settings as chosen."""
        return printjob.PrintOptions(
            paper=PAPERS[self.paper_box.currentIndex()],
            copies=self.copies.value(),
            xdpi=printjob.RESOLUTIONS[self.quality.currentIndex()],
            halftone=printjob.HALFTONES[self.halftone.currentIndex()],
            toner_save=self.toner_save.isChecked(),
            scan_text=printjob.SCAN_TEXT[self.scan_text.currentIndex()],
            media_type=printjob.MEDIA_TYPES[self.media.currentIndex()])

    def prepare(self, delay_ms=0):
        """Works out the pages and the preview again after `delay_ms`
        (typing); results on their way are now stale, and so is the
        preview window."""
        self._close_viewer()
        self.prepare_gen += 1
        self.prepare_timer.stop()
        self.slow_timer.stop()
        if self.doc is not None:
            self.prepare_timer.start(delay_ms)
        self._update()

    def _prepare_now(self):
        d = self.doc
        if d is None or self.quitting:
            return
        gen = self.prepare_gen
        paper = PAPERS[self.paper_box.currentIndex()]
        styles = self.styles()
        photos = d.kind == "photos"
        pages = "" if photos else self.pages_edit.text()
        last_first = self.reverse.isChecked() and not photos
        level = self.scan_text.currentIndex()  # Scanned text, 0 = off

        def stop():
            return self.prepare_gen != gen

        def work():
            if stop():
                return None  # changed again already
            try:
                return printjob.prepare(d, paper, styles, pages, last_first,
                                        level, width=printdoc.PREVIEW_PX,
                                        stop=stop)
            except printdoc.Cancelled:
                return None
        self.slow_timer.start(SLOW_NOTICE_MS)
        self._use(d)
        _submit(work, lambda p: self._prepared(d, gen, p),
                lambda m: self._prepared(d, gen, printjob.Prepared(error=m)))

    def _prepared(self, d, gen, p):
        self._release(d)
        if p is None or gen != self.prepare_gen or d is not self.doc or \
                not self._alive():
            return
        self.slow_timer.stop()
        self.prepared = (gen, p)
        self._show(d, p)
        self._update()

    def _slow_notice(self):
        """It takes a while (a long text, the bold copy): say so."""
        if self.doc is not None:
            self.doc_text.setText(_("%s: preparing the pages…")
                                  % self.doc.name)
            self._show_preview(None, "")

    def _show(self, d, p):
        error = p.range_error or ""
        self.range_error.setText(error)
        self.format_form.setRowVisible(self.range_error, bool(error))
        self.doc_text.setText(printjob.summary_text(d, p))
        if p.preview is not None and p.order is not None:
            self._show_preview(p.preview, printjob.preview_label(p) + "\n" +
                               _("Click the preview to see it larger"))
        else:
            self._show_preview(None, "")

    # ------------------------------------------------------ the preview window

    def _previewed(self):
        """The preview shown is the one of the settings shown (not one that
        a change made stale): it may be shown larger."""
        return (self._ready() and self.prepared[1].preview is not None and
                self.preview.img is not None and
                self.password_dialog is None and not self.quitting)

    def show_larger(self):
        """Opens the preview window on the pages to print (a click on the
        preview), with the document and settings of the preview. It may
        open while a job prints: it does not change the job."""
        if self.viewer is not None or not self._previewed():
            return
        d, p = self.doc, self.prepared[1]
        paper = PAPERS[self.paper_box.currentIndex()]
        styles = self.styles()
        level = self.scan_text.currentIndex()
        order = p.order

        def label(i):
            return printjob.page_title(d.kind, p.count, order, i) if p.count > 1 else ""

        def draw(i, stop, done):  # the window's, on the GUI thread
            self._use(d)

            def work():
                if stop():
                    return None, ""
                try:
                    img, note = printjob.make_large(d, paper, styles,
                                                    order[i], level, stop)
                    if img is not None and not img.isNull():
                        img = img.convertToFormat(QImage.Format_RGB32)
                except printdoc.Cancelled:
                    return None, ""
                except MemoryError:
                    img = None
                except Exception as e:  # noqa: BLE001 - shown in the window
                    return None, _("Cannot draw this page: %s") % (
                        str(e) or type(e).__name__)
                if img is None or img.isNull():
                    return None, _("This page cannot be shown larger: not "
                                   "enough memory.")
                return img, note

            def finished(result):
                self._release(d)
                done(*result)
            _submit(work, finished, lambda m: finished(
                (None, _("Cannot draw this page: %s") % m)))
        win = previewwindow.PreviewWindow(
            self, d.name, len(order), label, printjob.large_size(paper), draw,
            p.preview, self.prefs)
        win.setWindowModality(Qt.WindowModal)
        win.finished.connect(lambda _r: self._viewer_closed(win))
        self.viewer = win
        win.show()

    def _viewer_closed(self, win):
        if self.viewer is win:
            self.viewer = None
        win.deleteLater()

    def _close_viewer(self):
        """Closes the preview window, which stops its draw: the document or
        the settings change, or the app quits."""
        win, self.viewer = self.viewer, None
        if win is not None and shiboken6.isValid(win):
            win.reject()

    # ------------------------------------------------------------- printing

    def print_now(self):
        if not self._ready() or self.busy() or self.quitting or \
                self._why_not() is not None:
            return
        queue = self.queue
        host = (self.printer.get("remote") or {}).get("host")
        if host and self.server_busy:
            # A scan there (SANE's ricoh2) resets the printer's USB device:
            # asked now, on a worker (the window's last reading may be old).
            self.checking = True
            self.say(_("Asking the print server at %s whether its scanner "
                       "is in use…") % host)
            self._update()
            ask, gen, doc = self.server_busy, self.prepare_gen, self.doc
            _submit(lambda: ask(host),
                    lambda b: self._checked(b, host, queue, gen, doc),
                    lambda _m: self._checked(None, host, queue, gen, doc))
            return
        self._start(queue)

    def _checked(self, busy, host, queue, gen, doc):
        self.checking = False
        if not self._alive():
            return
        if busy == "scanning":
            self.say(_("The scanner of the print server at %s is in use: "
                       "print when the scan has finished.") % host)
        elif gen != self.prepare_gen or doc is not self.doc or \
                self.queue is None or self.queue.name != queue.name or \
                self._why_not() is not None:
            self.say(_("Not printed: the printer or the document changed "
                       "meanwhile."))
        else:
            self._start(self.queue)
            return
        self._update()

    def _start(self, queue):
        doc, p = self.doc, self.prepared[1]
        host = (self.printer.get("remote") or {}).get("host")
        ask = self.server_busy

        def check():  # on the worker, right before the job goes to CUPS
            if job.scan_started:  # this app started scanning there
                return _("Wait until the scan has finished.")
            if host and ask:  # the print server's scanner, asked again
                progress(printjob.Progress("check", 0, 0, _(
                    "Asking the print server at %s whether its scanner is "
                    "in use…") % host))
                try:
                    busy = ask(host)
                except Exception:  # noqa: BLE001 - not known: as on Print
                    busy = None
                if busy == "scanning":
                    return _("The scanner of the print server at %s is in "
                             "use: print when the scan has finished.") % host
            return None
        job = printjob.PrintJob(doc, self.styles(), self.options(),
                                queue.name, pages=p.order, title=doc.name,
                                submitter=self.submitter, check=check)
        job.ui_phase = "start"  # read by shutdown(): set on the worker
        job.scan_started = False  # set by scan_changed()
        self.job = job
        self.job_printer = self.printer
        self.queued = None
        self.cancelling = None
        self._use(doc)
        self.progress.setRange(0, 0)
        self.progress.show()
        self.say(_("Starting…"))
        self._update()
        self.busy_changed.emit(True)
        relay = self._relay

        def progress(pr):  # on the worker
            job.ui_phase = pr.phase
            try:
                relay.progressed.emit((job, pr))
            except RuntimeError:  # the app is shutting down
                pass

        def failed(m):
            self._finished(doc, job, printjob.JobResult(
                "failed", job.job_id, 0, _("Printing failed: %s") % m, m))
        _submit(lambda: job.run(progress),
                lambda r: self._finished(doc, job, r), failed)

    def _progress(self, item):
        job, pr = item
        if job is not self.job or not shiboken6.isValid(self):
            return
        if pr.phase == "render" and pr.pages > 0:
            self.progress.setRange(0, pr.pages)
            self.progress.setValue(pr.page - 1)
        else:
            self.progress.setRange(0, 0)
        if not self.cancelling:
            self.say(pr.text)

    def _finished(self, doc, job, result):
        self._release(doc)
        if job is not self.job or not shiboken6.isValid(self):
            return
        if result.status == "queued" and job.cancelled_job is not None:
            # Cancel, pressed as CUPS took it, cancelled it there
            result = printjob.JobResult("cancelled", result.job_id, 0,
                                        _("Cancelled."))
        self.job = None
        self.job_printer = None
        # a Cancel on its way (pressed as CUPS took it) ends in _cancel_done
        self.cancelling = job if result.status == "queued" and \
            getattr(job, "ui_cancel_pending", False) else None
        self.progress.hide()
        message = result.message
        if result.status == "queued":
            if self.queue is not None and self.queue.name == job.queue:
                self.queued = [job.queue, result.job_id, job,
                               time.monotonic(), False]
            else:  # another printer was selected: on that one's Status tab
                message += "\n" + _("Queue: %s") % job.queue
            self.queue_changed.emit()
        elif result.status == "cancelled" and result.job_id is not None:
            self.queue_changed.emit()
        self.say(message)
        self._update()
        self.busy_changed.emit(False)
        if self.quitting:
            return
        if result.status == "failed":
            QMessageBox.warning(self, _("Print"), result.message)
        elif result.status == "queued" and result.error:  # a cancel failed
            QMessageBox.warning(self, _("Cancel job"), result.error)

    def cancel(self):
        """Stops rendering the job (nothing is queued), or cancels the job
        that CUPS has."""
        job = self.job or (self.queued[2] if self.queued else None)
        if job is None or self.cancelling:
            return
        self.cancelling = job
        job.ui_cancel_pending = True
        self.say(_("Cancelling…"))
        self._update()

        def work():  # (whether CUPS was asked, its refusal)
            try:
                job.cancel()  # blocks briefly for a job in CUPS
            except printjob.SubmitError as e:
                return True, str(e)
            return job.cancelled_job is not None, None
        _submit(work, lambda r: self._cancel_done(job, *r),
                lambda m: self._cancel_done(job, True, m))

    def _cancel_done(self, job, in_cups, error):
        if not shiboken6.isValid(self):
            return
        job.ui_cancel_pending = False
        if job is self.job:  # still running: its result tells how it ended
            if error:  # CUPS took it, and refused to cancel it
                self.cancelling = None
                self._update()
                if not self.quitting:
                    QMessageBox.warning(self, _("Cancel job"), error)
            return
        if self.cancelling is job:
            self.cancelling = None
        if not in_cups:  # it stopped before CUPS had it: _finished said so
            self._update()
            return
        if error:
            self.say(error)
            self._update()
            if not self.quitting:
                QMessageBox.warning(self, _("Cancel job"), error)
            return
        # (also when no longer listed, or another printer or document was
        # chosen meanwhile: it was cancelled all the same)
        if self.queued is not None and self.queued[2] is job:
            self.queued = None
        self.say(_("Cancelled."))
        self._update()
        self.queue_changed.emit()

    # -------------------------------------------------------- drag and drop

    @staticmethod
    def _dropped(md):
        """("files", paths), ("text", text) or None: what a drag carries
        (a web link is neither)."""
        paths = [p for p in map(local_file, md.urls()) if p]
        if paths:
            return "files", paths
        if md.hasUrls() or not md.hasText() or not md.text().strip():
            return None
        path = local_file(md.text().strip())
        if path and os.path.isfile(path):
            return "files", [path]
        return "text", md.text()

    def dragEnterEvent(self, event):  # noqa: N802 - Qt naming
        if not self.busy() and not self.quitting and \
                self._dropped(event.mimeData()) is not None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):  # noqa: N802
        what = self._dropped(event.mimeData())
        if what is None:
            ok = False
        elif what[0] == "files":
            ok = self.open_paths(what[1])
        else:
            ok = self.open_text(what[1], _("Dropped text"))
        if ok:
            event.acceptProposedAction()
        else:
            event.ignore()
