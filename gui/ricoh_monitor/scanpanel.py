"""The Scan tab: scan from the printer's flatbed and save the page to a file."""
import os
import tempfile

import shiboken6

from PySide6.QtCore import (QMarginsF, QProcess, QProcessEnvironment, QRectF,
                            QSettings, QSizeF, QStandardPaths, Qt,
                            QThreadPool, QTimer, QUrl, Signal)
from PySide6.QtGui import (QDesktopServices, QImage, QImageWriter, QPageLayout,
                           QPageSize, QPainter, QPdfWriter, QPixmap)
from PySide6.QtWidgets import (QComboBox, QDialog, QFileDialog, QFormLayout,
                               QFrame, QGroupBox, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QProgressBar,
                               QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from . import scanner
from .i18n import _
from .scanner import ScanError

_QT_FORMAT = {"png": b"png", "jpg": b"jpeg", "tif": b"tiff"}
_KILL_AFTER_MS = 15000  # after asking scanimage to cancel


def _submit(fn, done, fail):
    from .app import submit  # the app's thread pool helper
    submit(fn, done, fail)


def settings():
    """The app's settings (tests name an INI file in RICOH_MONITOR_CONFIG)."""
    conf = os.environ.get("RICOH_MONITOR_CONFIG")
    return (QSettings(conf, QSettings.IniFormat) if conf else
            QSettings("ricoh-sp1xx", "ricoh-monitor"))


def available_formats():
    writable = {bytes(f).decode() for f in QImageWriter.supportedImageFormats()}
    return [(ext, text) for ext, text in scanner.FORMATS
            if ext == "pdf" or _QT_FORMAT[ext].decode() in writable]


def to_qimage(magic, width, rows, bpl, data):
    if magic == "P4":  # PBM: 1 is black; Qt prefers 0 = black, 1 = white
        img = QImage(data, width, rows, bpl, QImage.Format_Mono).copy()
        img.invertPixels()
        img.setColorTable([0xFF000000, 0xFFFFFFFF])
        return img
    elif magic == "P6":
        img = QImage(data, width, rows, bpl, QImage.Format_RGB888)
    else:
        img = QImage(data, width, rows, bpl, QImage.Format_Grayscale8)
    return img.copy()  # own the pixels (`data` is released afterwards)


def save_image(img, path, ext, dpi):
    """Write `img` to `path` (via path.part, so no half-written files)."""
    tmp = path + ".part"
    try:
        _write(img, path, tmp, ext, dpi)
        os.replace(tmp, path)
    except BaseException as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        if isinstance(e, OSError):
            raise ScanError(_("Cannot save %s: %s") % (path, e.strerror or e))
        raise


def _write(img, path, tmp, ext, dpi):
    if ext == "pdf":
        res = dpi or 300
        w = QPdfWriter(tmp)
        w.setCreator("Ricoh SP 1xx Monitor")
        w.setResolution(res)
        w.setPageSize(QPageSize(QSizeF(img.width() * 25.4 / res,
                                       img.height() * 25.4 / res),
                                QPageSize.Millimeter, _("Scan"),
                                QPageSize.ExactMatch))
        w.setPageMargins(QMarginsF(0, 0, 0, 0), QPageLayout.Millimeter)
        gray = img.format() in (QImage.Format_Grayscale8,
                                QImage.Format_Mono)
        if gray and hasattr(w, "setColorModel"):  # Qt 6.8+
            w.setColorModel(QPdfWriter.ColorModel.Grayscale)
        p = QPainter()
        if not p.begin(w):
            raise ScanError(_("Cannot write %s.") % path)
        # Keep the scanned pixels (Flate) instead of Qt's default JPEG.
        p.setRenderHint(QPainter.LosslessImageRendering)
        # Qt rounds the page to whole points: fill the page exactly (the
        # PDF keeps the scanned pixels, only the placement is scaled).
        p.drawImage(QRectF(0, 0, w.width(), w.height()), img)
        p.end()
        del p, w
    else:
        wr = QImageWriter(tmp, _QT_FORMAT[ext])
        if ext == "jpg":
            wr.setQuality(92)
        elif ext == "tif":
            wr.setCompression(1)  # LZW
        ok = wr.write(img)
        err = wr.errorString()
        if wr.device() is not None:
            wr.device().close()
        del wr
        if not ok:
            raise ScanError(_("Cannot save %s: %s") % (path, err))
    if not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
        raise ScanError(_("Cannot save %s.") % path)


def load_and_save(pnm_path, path, ext, dpi, device=None):
    """Worker: read scanimage's output (and delete it, also when the app is
    quitting), save the image, make a preview."""
    try:
        raw = scanner.read_pnm(pnm_path, device)
    finally:
        try:
            os.remove(pnm_path)
        except OSError:
            pass
    img = to_qimage(*raw)
    del raw
    if dpi:
        dpm = round(dpi / 0.0254)
        img.setDotsPerMeterX(dpm)
        img.setDotsPerMeterY(dpm)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    except OSError as e:
        raise ScanError(_("Cannot save %s: %s") % (path, e.strerror or e))
    save_image(img, path, ext, dpi)
    preview = img.scaled(1000, 1400, Qt.KeepAspectRatio,
                         Qt.SmoothTransformation)
    return img, preview, path


class Preview(QLabel):
    """The last scan, scaled to the space available."""

    def __init__(self):
        super().__init__("No scan yet.")
        self.setAlignment(Qt.AlignCenter)
        self.setFrameShape(QFrame.StyledPanel)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setMinimumSize(220, 300)
        self.pm = None

    def set_image(self, img):
        self.pm = QPixmap.fromImage(img) if img is not None else None
        if self.pm is None:
            self.clear()
            self.setText(_("No scan yet."))
        self._rescale()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale()

    def _rescale(self):
        if self.pm is not None:
            self.setPixmap(self.pm.scaled(self.size(), Qt.KeepAspectRatio,
                                          Qt.SmoothTransformation))


class ScanPanel(QWidget):
    """Scan a page with scanimage and save it as PNG/JPEG/TIFF/PDF."""

    busy_changed = Signal(bool)  # True while scanimage runs

    def __init__(self, parent=None):
        super().__init__(parent)
        self.prefs = settings()
        self.scanners = None     # None: not looked for yet
        self.stale = False       # look again: the print servers changed
        self.net_hosts = []      # print servers: SANE's net backend asks them
        self.server_busy = None  # the window's: host -> "printing" or None
        #                          (blocks: asked on a worker)
        self.printing_on = None  # the window's: SANE device -> its printer
        #                          gets a job from the Print tab now
        self.checking = False    # asking a print server before a scan there
        self.options = {}
        self.proc = None         # the running scanimage
        self.pnm = None          # its output file
        self.err = ""
        self.canceled = False
        self.saving = False
        self.searching = False
        self.printer = None      # the printer selected in the window
        self.searched_for = None  # its _key() when we last searched
        self.matched_for = None   # its _key() when we last chose for it
        self.quitting = False
        self.opt_gen = 0
        self.dev_ready = False   # options of the selected device are known
        self.image = None        # last scan
        self.image_dpi = None
        self.scan_dpi = None
        self.scan_device = None  # the device of the running scan
        self.last_path = None
        self.formats = available_formats()
        self._build()

    # ---------------------------------------------------------------- UI

    def _build(self):
        outer = QHBoxLayout(self)
        left = QVBoxLayout()
        outer.addLayout(left, 0)

        box = QGroupBox(_("Scanner"))
        bl = QVBoxLayout(box)
        row = QHBoxLayout()
        self.device_box = QComboBox()
        self.device_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.device_box.setMinimumContentsLength(18)
        self.device_box.currentIndexChanged.connect(self._device_changed)
        row.addWidget(self.device_box, 1)
        self.find_btn = QPushButton(_("Find"))
        self.find_btn.setToolTip(_("Look for scanners again"))
        self.find_btn.clicked.connect(self.find_scanners)
        row.addWidget(self.find_btn)
        bl.addLayout(row)
        self.device_note = QLabel("")
        self.device_note.setWordWrap(True)
        bl.addWidget(self.device_note)
        left.addWidget(box)

        box = QGroupBox(_("Scan settings"))
        self.opt_form = QFormLayout(box)
        self.mode_box = QComboBox()
        self.res_box = QComboBox()
        self.source_box = QComboBox()
        self.opt_form.addRow(_("Mode:"), self.mode_box)
        self.opt_form.addRow(_("Resolution:"), self.res_box)
        self.opt_form.addRow(_("Source:"), self.source_box)
        self.opt_form.setRowVisible(2, False)
        for b, key in ((self.mode_box, "mode"), (self.res_box, "resolution"),
                       (self.source_box, "source")):
            b.activated.connect(lambda _i, b=b, key=key:
                                self.prefs.setValue("scan/" + key,
                                                    b.currentData()))
        left.addWidget(box)

        box = QGroupBox(_("Save to"))
        sf = QFormLayout(box)
        frow = QHBoxLayout()
        pictures = QStandardPaths.writableLocation(
            QStandardPaths.PicturesLocation) or os.path.expanduser("~")
        self.folder_edit = QLineEdit(self.prefs.value("scan/folder", pictures))
        self.folder_edit.textChanged.connect(self._names_changed)
        frow.addWidget(self.folder_edit, 1)
        browse = QPushButton(_("Browse…"))
        browse.clicked.connect(self.browse)
        frow.addWidget(browse)
        sf.addRow(_("Folder:"), frow)
        self.base_edit = QLineEdit(self.prefs.value("scan/base", "scan"))
        self.base_edit.textChanged.connect(self._names_changed)
        sf.addRow(_("File name:"), self.base_edit)
        self.format_box = QComboBox()
        for ext, text in self.formats:
            self.format_box.addItem("%s (.%s)" % (text, ext), ext)
        i = self.format_box.findData(self.prefs.value("scan/format", "png"))
        self.format_box.setCurrentIndex(max(i, 0))
        self.format_box.currentIndexChanged.connect(self._names_changed)
        sf.addRow(_("Format:"), self.format_box)
        self.next_label = QLabel("")
        self.next_label.setWordWrap(True)
        self.next_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        sf.addRow(_("Next file:"), self.next_label)
        left.addWidget(box)

        row = QHBoxLayout()
        self.scan_btn = QPushButton(_("Scan"))
        self.scan_btn.setDefault(True)
        self.scan_btn.clicked.connect(self.scan_or_cancel)
        row.addWidget(self.scan_btn)
        self.save_as_btn = QPushButton(_("Save As…"))
        self.save_as_btn.clicked.connect(self.save_as)
        row.addWidget(self.save_as_btn)
        self.open_btn = QPushButton(_("Open Folder"))
        self.open_btn.clicked.connect(self.open_folder)
        row.addWidget(self.open_btn)
        left.addLayout(row)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.hide()
        left.addWidget(self.progress)
        self.message = QLabel(_(
            "Put the page face down on the glass, aligned with the corner "
            "mark, close the lid and press Scan."))
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        left.addWidget(self.message)
        left.addStretch(1)

        self.preview = Preview()
        outer.addWidget(self.preview, 1)
        self._names_changed()
        self._update_buttons()

    def _update_buttons(self):
        scanning = self.proc is not None
        idle = self.idle()
        self.scan_btn.setText(_("Cancel") if scanning else _("Scan"))
        self.scan_btn.setEnabled(scanning or (idle and self.dev_ready and
                                              not self.searching))
        for w in (self.device_box, self.mode_box, self.res_box,
                  self.source_box, self.folder_edit, self.base_edit,
                  self.format_box):
            w.setEnabled(idle)
        self.device_box.setEnabled(idle and not self.searching and
                                   self.device_box.count() > 0)
        self.find_btn.setEnabled(idle and not self.searching)
        self.save_as_btn.setEnabled(idle and self.image is not None)
        self.open_btn.setEnabled(bool(self.folder()))

    def folder(self):
        return os.path.expanduser(self.folder_edit.text().strip())

    def fmt(self):
        return self.format_box.currentData() or "png"

    def next_path(self):
        return scanner.next_filename(self.folder(), self.base_edit.text(),
                                     self.fmt())

    def _names_changed(self, *_args):
        if not self.folder():
            self.next_label.setText(_("Choose a folder."))
            self.next_label.setToolTip("")
        else:
            path = self.next_path()
            self.next_label.setText(os.path.basename(path))
            self.next_label.setToolTip(path)
        self.prefs.setValue("scan/folder", self.folder_edit.text().strip())
        self.prefs.setValue("scan/base", self.base_edit.text())
        self.prefs.setValue("scan/format", self.fmt())
        self.open_btn.setEnabled(bool(self.folder()))

    def say(self, text):
        self.message.setText(text)

    # ------------------------------------------------------ the window

    def scanning(self):
        return self.proc is not None

    def activate(self):
        """The tab was shown: look for scanners the first time."""
        self._names_changed()
        if (self.scanners is None or self.stale) and not self.searching:
            self.find_scanners()
        else:
            self.set_printer(self.printer)

    def set_net_hosts(self, hosts):
        """The print servers' hosts: scanimage gets them in SANE_NET_HOSTS,
        so their scanners are listed (looked for again when they change)."""
        hosts = list(hosts)
        if hosts == self.net_hosts:
            return
        self.net_hosts = hosts
        if self.scanners is not None or self.searching:
            self.stale = True  # a search running now asks the old ones
            if self.isVisible():
                self.find_scanners()

    def _env(self):
        return scanner.sane_env(self.net_hosts)

    def set_printer(self, printer):
        """The window's printer selection changed: prefer its scanner (a
        scanner picked by hand stays until another printer is selected)."""
        self.printer = printer if printer and printer.get("connected") else None
        if self.scanners is None or self.searching or not self.idle() or \
                self.quitting:
            return  # applied when the panel is idle again
        if self.stale and self.isVisible():
            self.find_scanners()
            return
        key = self._key()
        i = scanner.match_printer(self.scanners, self.printer)
        if i is not None:
            if key != self.matched_for:
                self.matched_for = key
                if i != self.device_box.currentIndex():
                    self.device_box.setCurrentIndex(i)  # reads its options
                    return
        elif self.printer and key != self.searched_for and self.isVisible():
            # USB address changed (reconnected?), or another print server
            self.find_scanners()
            return
        if self.dev_ready:
            self._device_note(self.device_box.currentData())

    def _now_idle(self):
        """A scan or save ended: catch up with the window's selection."""
        self._update_buttons()
        self.set_printer(self.printer)

    def idle(self):
        return self.proc is None and not self.saving and not self.checking

    def _key(self):
        """The printer's USB address, or its print server."""
        p = self.printer
        if not p:
            return None
        if p.get("remote"):
            return ("net", p["remote"]["host"])
        return (p.get("bus"), p.get("address"))

    def shutdown(self):
        """Application quits: stop a running scan cleanly, let a save end."""
        self.quitting = True
        proc = self.proc
        if proc is not None:
            self.canceled = True
            proc.terminate()
            if not proc.waitForFinished(_KILL_AFTER_MS):
                proc.kill()
                proc.waitForFinished(3000)
        if self.saving:
            QThreadPool.globalInstance().waitForDone(60000)
        self._remove_pnm()

    # -------------------------------------------------------- discovery

    def find_scanners(self):
        if self.searching or not self.idle():
            return
        self.stale = False
        if not scanner.scanimage_path():
            self.scanners = []
            self.device_box.clear()
            self.device_note.setText(_(
            "scanimage (SANE) is not installed. Install the sane-backends "
            "package to scan."))
            self.dev_ready = False
            self._update_buttons()
            return
        self.searching = True
        self.searched_for = self._key()
        self.dev_ready = False
        self.opt_gen += 1  # drop option reads still running
        self.device_note.setText(_("Looking for scanners…"))
        self._update_buttons()
        env = self._env()
        _submit(lambda: scanner.list_scanners(env=env), self._found,
                self._find_failed)

    def _find_failed(self, msg):
        self.searching = False
        self.scanners = []
        self.device_box.clear()
        self.device_note.setText(msg)
        self._update_buttons()

    def _found(self, found):
        self.searching = False
        if self.stale and self.isVisible() and self.idle():
            self.find_scanners()  # print servers came or went meanwhile
            return
        self.scanners = found
        prev = self.device_box.currentData()
        self.device_box.blockSignals(True)
        self.device_box.clear()
        for k, s in enumerate(found):
            self.device_box.addItem(scanner.label(s), s["name"])
            self.device_box.setItemData(k, s["name"], Qt.ToolTipRole)
        names = [s["name"] for s in found]
        key = self._key()
        i = scanner.match_printer(found, self.printer)
        if prev in names and (i is None or key == self.matched_for):
            i = names.index(prev)  # keep the scanner in use
        elif i is not None:
            self.matched_for = key
        elif found:
            i = scanner.preferred_index(found, self.printer)
        if found:
            self.device_box.setCurrentIndex(i)
        self.device_box.blockSignals(False)
        if not found:
            self.device_note.setText(_(
            "No scanner found. Check that the printer is switched on and "
            "connected (the SU and SF models have a scanner), then press "
            "Find."))
            self.dev_ready = False
            self._update_buttons()
            return
        self._device_changed()

    def _device_changed(self, *_args):
        dev = self.device_box.currentData()
        self.dev_ready = False
        self.opt_gen += 1
        gen = self.opt_gen
        if not dev:
            self._update_buttons()
            return
        self.device_note.setText(_("Reading the scanner's options…"))
        self._update_buttons()
        env = self._env()
        _submit(lambda: scanner.device_options(dev, env=env),
                lambda o: self._options(o, gen, dev, None),
                lambda m: self._options(None, gen, dev, m))

    def _options(self, opts, gen, dev, err):
        if gen != self.opt_gen or self.searching or \
                dev != self.device_box.currentData():
            return
        if not opts:
            opts = scanner.fallback_options(dev)
        self.options = opts
        for box, key, row in ((self.mode_box, "mode", 0),
                              (self.res_box, "resolution", 1),
                              (self.source_box, "source", 2)):
            values, default = opts.get(key, ([], None))
            box.clear()
            for v in values:
                box.addItem("%s dpi" % v if key == "resolution" else _(v), v)
            want = self.prefs.value("scan/" + key, default)
            i = box.findData(want)
            if i < 0:
                i = box.findData(default)
            box.setCurrentIndex(max(i, 0))
            self.opt_form.setRowVisible(row, bool(values))
        if err:
            self.device_note.setText(_(
            "Could not read the scanner's options (%s); using the defaults.")
            % err)
        else:
            self._device_note(dev)
        self.dev_ready = True
        self._update_buttons()

    def _device_note(self, dev):
        note = _("SANE device %s") % dev
        host = scanner.split_net(dev)[0]
        i = scanner.match_printer(self.scanners or [], self.printer)
        mine = i is not None and self.scanners[i]["name"] == dev
        if host:
            if mine:
                note += _(" (the selected printer's scanner on %s, through "
                          "its saned)") % host
            else:
                note += _(" (on %s, through its saned)") % host
        elif mine:
            note += _(" (the selected printer's scanner)")
        self.device_note.setText(note)

    # ------------------------------------------------------------ scanning

    def scan_or_cancel(self):
        if self.proc is not None:
            self.cancel()
        else:
            self.start()

    def start(self):
        dev = self.device_box.currentData()
        if not dev or not scanner.scanimage_path() or not self.idle() or \
                not self.dev_ready or self.searching or self.quitting:
            return
        if not self.folder():
            self.say(_("Choose a folder for the scans first."))
            return
        if self._printing_there(dev):
            return
        host = scanner.split_net(dev)[0]
        if host and self.server_busy and \
                any(scanner.same_host(host, h) for h in self.net_hosts):
            # SANE's ricoh2 resets the printer's USB device when a scan
            # starts: a job printing there would break off. Asked now (on
            # a worker): the window's last reading may be old or none.
            self.checking = True
            self.say(_("Asking the print server at %s whether it prints…")
                 % host)
            self._update_buttons()
            ask = self.server_busy
            _submit(lambda: ask(host),
                    lambda busy: self._checked(dev, host, busy),
                    lambda _m: self._checked(dev, host, None))
            return
        self._scan(dev)

    def _checked(self, dev, host, busy):
        """The print server said whether it prints: scan, or say why not."""
        self.checking = False
        if not shiboken6.isValid(self):
            return
        if busy == "printing":
            self.say(_(
            "The print server at %s is printing: scan when the job has "
            "finished. A scan starting now would reset the printer and break "
            "the job off.") % host)
        elif self.quitting or dev != self.device_box.currentData():
            self.say("")
        elif not self._printing_there(dev):  # (it may have started meanwhile)
            self._scan(dev)
            return
        self._now_idle()

    def _printing_there(self, dev):
        """The Print tab prepares or sends a job for the printer of `dev`:
        a scan starting now would reset it (SANE's ricoh2 does) and break
        the job off. Says so."""
        if self.printing_on is None or not self.printing_on(dev):
            return False
        self.say(_("The Print tab is printing on this printer: scan when "
                   "the job has finished."))
        return True

    def _scan(self, dev):
        exe = scanner.scanimage_path()
        mode = self.mode_box.currentData() if self.mode_box.count() else None
        res = self.res_box.currentData() if self.res_box.count() else None
        src = self.source_box.currentData() if self.source_box.count() else None
        try:
            self.scan_dpi = int(float(res)) if res else None
        except ValueError:
            self.scan_dpi = None
        self.scan_device = dev
        fd, self.pnm = tempfile.mkstemp(prefix="ricoh-scan-", suffix=".pnm")
        os.close(fd)
        self.err = ""
        self.canceled = False
        proc = QProcess(self)
        proc.setProgram(exe)
        proc.setArguments(scanner.scan_args(dev, mode, res, src))
        env = self._env()
        if env is not None:
            penv = QProcessEnvironment.systemEnvironment()
            penv.insert("SANE_NET_HOSTS", env["SANE_NET_HOSTS"])
            proc.setProcessEnvironment(penv)
        proc.setStandardOutputFile(self.pnm)
        proc.readyReadStandardError.connect(self._stderr)
        proc.finished.connect(self._finished)
        proc.errorOccurred.connect(self._proc_error)
        self.proc = proc
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.show()
        self.say(_("Scanning…"))
        self._update_buttons()
        self.busy_changed.emit(True)
        proc.start()

    def cancel(self):
        proc = self.proc
        if proc is None or self.canceled:
            return
        self.canceled = True
        self.say(_("Cancelling…"))
        proc.terminate()  # scanimage cancels the scan on SIGTERM

        def kill():
            if shiboken6.isValid(proc) and \
                    proc.state() != QProcess.NotRunning:
                proc.kill()
        QTimer.singleShot(_KILL_AFTER_MS, kill)

    def _stderr(self):
        proc = self.proc
        if proc is None:
            return
        chunk = bytes(proc.readAllStandardError()).decode("utf-8", "replace")
        self.err = (self.err + chunk)[-8192:]
        pct = scanner.last_progress(chunk)
        if pct is not None:
            self.progress.setValue(int(pct * 10))

    def _proc_error(self, error):
        if error == QProcess.FailedToStart and self.proc is not None:
            msg = self.proc.errorString()
            self._end_process()
            self._remove_pnm()
            self.say(_("Cannot run scanimage: %s") % msg)
            self._now_idle()

    def _end_process(self):
        proc, self.proc = self.proc, None
        if proc is not None:
            proc.deleteLater()
        self.progress.hide()
        self._update_buttons()
        self.busy_changed.emit(False)

    def _finished(self, code, status):
        if self.proc is None:
            return
        self._stderr()
        self._end_process()
        if self.canceled:
            self._remove_pnm()
            self.say(_("Scan cancelled."))
            self._now_idle()
            return
        if status != QProcess.NormalExit or code != 0:
            self._remove_pnm()
            self.say(scanner.error_message(self.err, code))
            self._now_idle()
            return
        path = self.next_path()
        pnm, ext, dpi, dev = self.pnm, self.fmt(), self.scan_dpi, self.scan_device
        self.pnm = None  # the worker deletes it
        self.saving = True
        self.progress.setRange(0, 0)  # busy
        self.progress.show()
        self.say(_("Saving…"))
        self._update_buttons()
        _submit(lambda: load_and_save(pnm, path, ext, dpi, dev),
                lambda r: self._saved(r, dpi), self._save_failed)

    def _remove_pnm(self):
        if self.pnm:
            try:
                os.remove(self.pnm)
            except OSError:
                pass
            self.pnm = None

    def _saved(self, result, dpi):
        img, preview, path = result
        self.saving = False
        self._remove_pnm()
        self.progress.hide()
        self.image, self.image_dpi, self.last_path = img, dpi, path
        self.preview.set_image(preview)
        self.say(_("Saved %s (%d × %d pixels%s).") % (
            path, img.width(), img.height(),
            _(", %d dpi") % dpi if dpi else ""))
        self._names_changed()
        self._now_idle()

    def _save_failed(self, msg):
        self.saving = False
        self._remove_pnm()
        self.progress.hide()
        self.say(msg)
        self._now_idle()

    # ------------------------------------------------------------ files

    def browse(self):
        d = QFileDialog.getExistingDirectory(self, _("Save scans in"),
                                             self.folder() or
                                             os.path.expanduser("~"))
        if d:
            self.folder_edit.setText(d)

    def open_folder(self):
        folder = self.folder()
        if folder and os.path.isdir(folder):
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
        elif folder:
            self.say(_(
            "%s does not exist yet: it is created with the first scan.")
            % folder)

    def save_as(self):
        if self.image is None or not self.idle():
            return
        filters = ["%s (*.%s)" % (text, ext) for ext, text in self.formats]
        known = [e for e, _t in self.formats]
        start = self.last_path or self.next_path()
        dlg = QFileDialog(self, _("Save scan as"))
        dlg.setAcceptMode(QFileDialog.AcceptSave)
        dlg.setNameFilters(filters)
        if self.fmt() in known:
            dlg.selectNameFilter(filters[known.index(self.fmt())])
        # The dialog adds the extension, so its overwrite question sees it.
        dlg.setDefaultSuffix(self.fmt())
        dlg.filterSelected.connect(
            lambda f: dlg.setDefaultSuffix(known[filters.index(f)])
            if f in filters else None)
        dlg.setDirectory(os.path.dirname(start))
        dlg.selectFile(os.path.basename(start))
        if dlg.exec() != QDialog.Accepted or not dlg.selectedFiles():
            return
        path, chosen = dlg.selectedFiles()[0], dlg.selectedNameFilter()
        ext = scanner.format_of(path)
        if ext not in known:  # e.g. "notes.txt": add an image extension
            ext = known[filters.index(chosen)] if chosen in filters else "png"
            path += "." + ext
            if os.path.exists(path) and QMessageBox.question(
                    self, _("Save scan as"), _("%s already exists. Replace it?")
                    % os.path.basename(path)) != QMessageBox.Yes:
                return
        img, dpi = self.image, self.image_dpi
        self.saving = True
        self.say(_("Saving…"))
        self._update_buttons()

        def done(_result):
            self.saving = False
            self.last_path = path
            self.say(_("Saved %s.") % path)
            self._names_changed()
            self._now_idle()
        _submit(lambda: save_image(img, path, ext, dpi), done,
                self._save_failed)
