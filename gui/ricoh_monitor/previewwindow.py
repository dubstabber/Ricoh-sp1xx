"""The Print tab's preview window: the pages to print drawn large (300
dpi, with the settings of the preview), to zoom and move around, with
Previous / Next through the pages to print. Android's PreviewViewer.kt.

Nothing is rendered here: the panel gives the window a draw function
(PrintPanel.show_larger runs printjob.make_large on a worker) and the
window shows what it delivers, one page at a time.

API
  ZoomState(content, view, most)   the zoom math, without Qt: content
                                   (W, H) pixels at `scale` view pixels per
                                   content pixel, its corner at (x, y)
  ZoomView(size)                   draws an image of the sheet zoomed:
                                   wheel, drag, double-click, pinch
  PreviewWindow(parent, name, count, label, size, draw, first=None, prefs=None)
      `count` pages to print, label(i) for the current page; `size` the large
      picture's (W, H); draw(i, stop, done) starts drawing the i-th page to
      print and calls done(QImage or None, note) on the GUI thread (None:
      it cannot be drawn, `note` says why); stop() turns true once that
      page is no longer wanted (another page, or the window closed).
      Call done even after cancellation, so the next page can start.
      `first`: the panel's preview of page 0, shown until the large one
      comes. `prefs`: where its geometry is kept (print/previewGeometry).
"""
import threading

import shiboken6

from PySide6.QtCore import (QByteArray, QEvent, QPointF, QRect, QRectF, QSize,
                            Qt, QTimer, Signal)
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QInputDevice,
                           QPainter, QPen, QPixmap)
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QPinchGesture,
                               QProgressBar, QPushButton, QSizePolicy, QStyle,
                               QVBoxLayout, QWidget)

from .i18n import _

MARGIN = 8            # view pixels round the sheet at fit
MOST_FIT = 4.0        # zoom in to at least this many times fit,
MOST_DEVICE = 2.0     # ... or until a content pixel is this many device pixels
DOUBLE_CLICK = 2.5    # a double-click at fit zooms this much
STEP = 1.25           # Zoom in / Zoom out, + and -
WHEEL_NOTCH = 2 ** (1 / 3)   # a mouse wheel's notch (120): three double it
SETTLE_MS = 120       # a smooth copy is made this long after zooming stops

BACKDROP = QColor(0x30, 0x30, 0x30)
FRAME = QColor(0x9e, 0x9e, 0x9e)
_ERROR_COLOR = "#c62828"  # as the Print tab's


class ZoomState:
    """The zoom of ZoomView without Qt (Android's ZoomState): `content`
    (W, H) pixels shown at `scale` view pixels per content pixel, its
    top-left corner at (x, y) in a `view` (w, h). Fit leaves MARGIN round
    the sheet; it is the least scale, the most is MOST_FIT x fit or `most`
    (2 device pixels per content pixel), whichever is larger."""

    def __init__(self, content=(1, 1), view=(0, 0), most=MOST_DEVICE):
        self.cw, self.ch = (max(1, int(c)) for c in content)
        self.vw, self.vh = view
        self.most = most
        self.x = self.y = 0.0
        self.fit()

    def fit_scale(self):
        return max(1e-6, min((self.vw - 2 * MARGIN) / self.cw,
                             (self.vh - 2 * MARGIN) / self.ch))

    def min_scale(self):
        return self.fit_scale()

    def max_scale(self):
        return max(MOST_FIT * self.fit_scale(), self.most)

    def at_fit(self):
        return self.fitted

    def near_fit(self):
        return self.scale <= self.fit_scale() * 1.05

    def pannable(self):
        """The content is larger than the view (it can be dragged)."""
        return self.cw * self.scale > self.vw or self.ch * self.scale > self.vh

    def to_content(self, vx, vy):
        return (vx - self.x) / self.scale, (vy - self.y) / self.scale

    def to_view(self, cx, cy):
        return self.x + cx * self.scale, self.y + cy * self.scale

    def clamp(self):
        """Centres the content along an axis where it is smaller than the
        view; along the others no gap opens at an edge."""
        self.x = self._clamped(self.x, self.cw * self.scale, self.vw)
        self.y = self._clamped(self.y, self.ch * self.scale, self.vh)

    @staticmethod
    def _clamped(pos, size, room):
        if size <= room:
            return (room - size) / 2
        return min(0.0, max(room - size, pos))

    def _set_scale(self, scale):
        lo = self.min_scale()
        self.scale = min(max(scale, lo), self.max_scale())
        self.fitted = self.scale <= lo * (1 + 1e-9)

    def fit(self):
        self.scale = self.fit_scale()
        self.fitted = True
        self.clamp()

    def zoom_to(self, scale, fx, fy, dx=0, dy=0):
        """Keep the same content under the focus (fx, fy), which may
        itself have moved by (dx, dy) during a pinch."""
        px, py = self.to_content(fx - dx, fy - dy)
        self._set_scale(scale)
        self.x, self.y = fx - px * self.scale, fy - py * self.scale
        self.clamp()

    def zoom_by(self, factor, fx, fy):
        self.zoom_to(self.scale * factor, fx, fy)

    def pan_by(self, dx, dy):
        self.x += dx
        self.y += dy
        self.clamp()

    def double_click_scale(self):
        """Where a double-click goes: near fit 2.5 x fit, else back to fit."""
        fit = self.fit_scale()
        if not self.near_fit():
            return fit
        return min(DOUBLE_CLICK * fit, self.max_scale())

    def double_click(self, fx, fy):
        if self.near_fit():
            self.zoom_to(self.double_click_scale(), fx, fy)
        else:
            self.fit()

    def set_most(self, most):
        """The device's limit changed (another screen): kept within it."""
        if most != self.most:
            self.most = most
            if not self.fitted:
                cx, cy = self.vw / 2, self.vh / 2
                self.zoom_to(self.scale, cx, cy)

    def resize(self, vw, vh):
        """The view is now vw x vh: at fit it stays fit; else the scale is
        kept (within the new limits) and so is the content point at the
        view's centre."""
        if self.fitted:
            self.vw, self.vh = vw, vh
            self.fit()
            return
        cx, cy = self.to_content(self.vw / 2, self.vh / 2)
        self.vw, self.vh = vw, vh
        self._set_scale(self.scale)
        self.x, self.y = vw / 2 - cx * self.scale, vh / 2 - cy * self.scale
        self.clamp()


class ZoomView(QWidget):
    """The sheet on a dark backdrop, zoomed by the wheel (a touchpad's
    moves it, or zooms with Ctrl), a pinch or a double-click, moved by
    dragging. Content space is the large picture's pixels whatever image is
    shown: a smaller one (the panel's preview) is drawn scaled into the same
    rectangle, so the view keeps still when the large one replaces it."""

    changed = Signal()  # the scale or the position changed

    def __init__(self, size, parent=None):
        super().__init__(parent)
        self.zoom = ZoomState(size)
        self.image = None
        self._cache = None   # ((w, h, dpr), QPixmap): the image, smoothed
        self._drag = None    # where the left button is, while dragging
        self._settle = QTimer(self)  # zooming goes on: the old copy will do
        self._settle.setSingleShot(True)
        self._settle.setInterval(SETTLE_MS)
        self._settle.timeout.connect(self.update)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.grabGesture(Qt.PinchGesture)
        self.setMinimumSize(160, 160)

    def sizeHint(self):  # noqa: N802 - Qt naming
        return QSize(420, 594)

    def set_image(self, img):
        """Shows `img` (any size: drawn over the whole sheet) or, None, a
        white sheet."""
        if img is not None and img.isNull():
            img = None
        if img is not None and img.format() != QImage.Format_RGB32:
            img = img.convertToFormat(QImage.Format_RGB32)  # drawn fastest
        self.image = img
        self._cache = None
        self.update()

    # ------------------------------------------------------------ zooming

    def _limit(self):
        self.zoom.set_most(MOST_DEVICE / self.devicePixelRatioF())

    def _changed(self, settle=False):
        if settle:
            self._settle.start()
        if self._drag is None:
            self.setCursor(Qt.OpenHandCursor if self.zoom.pannable()
                           else Qt.ArrowCursor)
        self.update()
        self.changed.emit()

    def zoom_by(self, factor, fx=None, fy=None, settle=False):
        """Zooms by `factor` about view point (fx, fy) (the centre)."""
        self._limit()
        self.zoom.zoom_by(factor, self.width() / 2 if fx is None else fx,
                          self.height() / 2 if fy is None else fy)
        self._changed(settle)

    def zoom_in(self):
        self.zoom_by(STEP)

    def zoom_out(self):
        self.zoom_by(1 / STEP)

    def fit(self):
        self.zoom.fit()
        self._changed()

    def pan_by(self, dx, dy):
        self.zoom.pan_by(dx, dy)
        self._changed()

    def can_zoom_in(self):
        return self.zoom.scale < self.zoom.max_scale() * (1 - 1e-9)

    def resizeEvent(self, event):  # noqa: N802
        self._limit()
        self.zoom.resize(self.width(), self.height())
        self._changed()

    # ------------------------------------------------------------ input

    def wheelEvent(self, event):  # noqa: N802
        pos = event.position()
        pad = (event.deviceType() == QInputDevice.DeviceType.TouchPad or
               not event.pixelDelta().isNull())
        if pad and not event.modifiers() & Qt.ControlModifier:
            d = event.pixelDelta()
            if d.isNull():  # a touchpad that gives degrees only
                a = event.angleDelta()
                d = QPointF(a.x() / 3, a.y() / 3)
            self.pan_by(d.x(), d.y())
        else:
            a = event.angleDelta()
            notches = (a.y() or a.x()) / 120
            if not notches and pad:  # Ctrl + a pixel-only touchpad
                d = event.pixelDelta()
                notches = (d.y() or d.x()) / 40
            if notches:
                self.zoom_by(WHEEL_NOTCH ** notches, pos.x(), pos.y(),
                             settle=True)
        event.accept()

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag = event.position()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # noqa: N802
        if self._drag is not None and event.buttons() & Qt.LeftButton:
            pos = event.position()
            d, self._drag = pos - self._drag, pos
            self.pan_by(d.x(), d.y())
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton and self._drag is not None:
            self._drag = None
            self._changed()
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._limit()
            pos = event.position()
            self.zoom.double_click(pos.x(), pos.y())
            self._changed()
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)

    def event(self, event):
        t = event.type()
        if t == QEvent.NativeGesture and \
                event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
            pos = event.position()  # a touchpad's pinch
            self.zoom_by(1 + event.value(), pos.x(), pos.y(), settle=True)
            event.accept()
            return True
        if t == QEvent.Gesture:
            pinch = event.gesture(Qt.PinchGesture)  # a touchscreen's
            if pinch is not None:
                self._pinch(pinch)
                event.accept(pinch)
                return True
        return super().event(event)

    def _pinch(self, g):
        # Qt also sends mouse moves for the first finger. Let the pinch
        # alone move the sheet, and ignore the last scale repeated on lift.
        self._drag = None
        if g.state() in (Qt.GestureFinished, Qt.GestureCanceled):
            return
        self._limit()
        c = self.mapFromGlobal(g.centerPoint())
        flags = g.changeFlags()
        delta = QPointF()
        if flags & QPinchGesture.ChangeFlag.CenterPointChanged:
            delta = g.centerPoint() - g.lastCenterPoint()
        scale = self.zoom.scale
        if flags & QPinchGesture.ChangeFlag.ScaleFactorChanged and \
                g.scaleFactor() > 0:
            scale *= g.scaleFactor()
        self.zoom.zoom_to(scale, c.x(), c.y(), delta.x(), delta.y())
        self._changed(settle=True)

    # ------------------------------------------------------------ drawing

    def sheet_rect(self):
        """The sheet on screen, its edges on whole device pixels:
        (QRectF in logical pixels, its width and height in device pixels)."""
        z, dpr = self.zoom, self.devicePixelRatioF()
        x, y = round(z.x * dpr), round(z.y * dpr)
        w = max(1, round(z.cw * z.scale * dpr))
        h = max(1, round(z.ch * z.scale * dpr))
        return QRectF(x / dpr, y / dpr, w / dpr, h / dpr), w, h

    def _scaled(self, w, h, dpr):
        """The image smoothly scaled to w x h device pixels, kept; while
        zooming goes on, the last one (drawn scaled) until it stops."""
        key = (w, h, dpr)
        c = self._cache
        if c is not None and c[0] != key and self._settle.isActive():
            return c[1]
        if c is None or c[0] != key:
            pm = QPixmap.fromImage(self.image.scaled(
                w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
            pm.setDevicePixelRatio(dpr)
            c = self._cache = (key, pm)
        return c[1]

    def paintEvent(self, event):  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), BACKDROP)
        sheet, w, h = self.sheet_rect()
        p.fillRect(sheet, Qt.white)
        img = self.image
        if img is not None:
            if w < img.width():  # smaller than its pixels: smoothed first
                pm = self._scaled(w, h, self.devicePixelRatioF())
                if pm.width() == w and pm.height() == h:
                    p.drawPixmap(sheet.topLeft(), pm)
                else:
                    p.setRenderHint(QPainter.SmoothPixmapTransform)
                    p.drawPixmap(sheet, pm, QRectF(pm.rect()))
            else:  # the part that shows, filtered
                vis = sheet.intersected(QRectF(event.rect()))
                if not vis.isEmpty():
                    kx = img.width() / sheet.width()
                    ky = img.height() / sheet.height()
                    src = QRectF((vis.left() - sheet.left()) * kx,
                                 (vis.top() - sheet.top()) * ky,
                                 vis.width() * kx, vis.height() * ky)
                    p.setRenderHint(QPainter.SmoothPixmapTransform)
                    p.drawImage(vis, img, src)
        pen = QPen(FRAME, 0)  # one device pixel round the sheet
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        half = 0.5 / self.devicePixelRatioF()
        p.drawRect(sheet.adjusted(-half, -half, half, half))
        p.end()


class _Flight:
    """The draw in flight: its threading.Event, set to stop it (also once
    the window is gone: no Qt object here)."""

    def __init__(self):
        self.cancel = None

    def start(self):
        self.cancel = threading.Event()
        return self.cancel

    def stop(self, *_args):
        cancel, self.cancel = self.cancel, None
        if cancel is not None:
            cancel.set()


class PreviewWindow(QDialog):
    """The pages to print drawn large, one at a time, starting at the first
    to print with the panel's preview of it shown at once (window-modal;
    the panel closes it when the document or the settings change). The zoom
    and position stay from page to page: every sheet is the same size."""

    def __init__(self, parent, name, count, label, size, draw, first=None,
                 prefs=None):
        super().__init__(parent)
        self.count = count
        self.label = label
        self.draw = draw
        self.first = first
        self.prefs = prefs
        self.index = -1
        self._flight = flight = _Flight()
        self.destroyed.connect(flight.stop)  # with the panel, say
        self.setWindowTitle(_("Preview: %s") % name)
        self.setWindowFlag(Qt.WindowMaximizeButtonHint)
        self.setSizeGripEnabled(True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)
        self.view = ZoomView(size)
        self.view.setAccessibleName(_("Page as it prints, enlarged"))
        bar = QHBoxLayout()
        style = self.style()
        self.prev_btn = self._button(
            bar, _("Previous page"), lambda: self.show_page(self.index - 1),
            style.standardIcon(QStyle.SP_ArrowLeft))
        self.page_label = QLabel()
        self.page_label.setWordWrap(True)
        self.page_label.setAlignment(Qt.AlignCenter)
        bar.addWidget(self.page_label)
        self.next_btn = self._button(
            bar, _("Next page"), lambda: self.show_page(self.index + 1),
            style.standardIcon(QStyle.SP_ArrowRight))
        bar.addStretch(1)
        self.out_btn = self._button(bar, _("Zoom out"), self.view.zoom_out, "−")
        self.in_btn = self._button(bar, _("Zoom in"), self.view.zoom_in, "+")
        self.fit_btn = self._button(bar, _("Fit to window"), self.view.fit)
        self.close_btn = self._button(bar, _("Close"), self.reject)
        lay.addLayout(bar)
        lay.addWidget(self.view, 1)

        # A fixed-height row keeps the page still while it loads.
        row = QHBoxLayout()
        self.busy = QProgressBar()
        self.busy.setRange(0, 0)
        self.busy.setTextVisible(False)
        self.busy.setFixedSize(64, 10)
        self.busy_text = QLabel(_("Drawing the page…"))
        self.note = QLabel("")
        self.note.setTextFormat(Qt.PlainText)
        self.note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(self.busy)
        row.addWidget(self.busy_text)
        row.addWidget(self.note, 1)
        status = QWidget()
        status.setLayout(row)
        row.setContentsMargins(0, 0, 0, 0)
        status.setFixedHeight(max(self.busy_text.sizeHint().height(), 16))
        lay.addWidget(status)

        many = self.count > 1
        self.prev_btn.setVisible(many)
        self.next_btn.setVisible(many)
        self.view.changed.connect(self._zoom_buttons)
        self.show_page(0)
        self._place(size)
        self.view.setFocus()
        self._zoom_buttons()

    def _button(self, bar, text, action, symbol=None):
        b = QPushButton(text)
        b.setAutoDefault(False)
        if symbol is not None:
            # Keep the whole toolbar usable on narrow screens in both languages.
            b.setText(symbol if isinstance(symbol, str) else "")
            if not isinstance(symbol, str):
                b.setIcon(symbol)
            b.setAccessibleName(text)
            b.setToolTip(text)
            b.setFixedWidth(max(34, b.sizeHint().height() + 8))
        b.setFocusPolicy(Qt.TabFocus)  # a click leaves the keys to the view
        b.clicked.connect(action)
        bar.addWidget(b)
        return b

    def _place(self, size):
        """The last size and place, else most of the screen's height with
        the sheet's shape for the view, centred on the parent."""
        geo = self.prefs.value("print/previewGeometry") if self.prefs else None
        if isinstance(geo, QByteArray) and not geo.isEmpty() and \
                self.restoreGeometry(geo):
            return
        parent = self.parentWidget()
        screen = (parent.screen() if parent is not None else None) or \
            QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        hint = self.sizeHint()
        chrome_h = max(0, hint.height() - self.view.sizeHint().height())
        chrome_w = self.layout().contentsMargins().left() * 2
        h = int(avail.height() * 0.90)
        view_h = max(self.view.minimumHeight(), h - chrome_h)
        w = int((view_h - 2 * MARGIN) * size[0] / max(1, size[1]))
        w = min(max(w + 2 * MARGIN + chrome_w, hint.width(), 560),
                int(avail.width() * 0.95))
        r = QRect(0, 0, w, h)
        r.moveCenter(parent.window().frameGeometry().center()
                     if parent is not None else avail.center())
        r.moveLeft(max(avail.left(), min(r.left(), avail.right() + 1 - w)))
        r.moveTop(max(avail.top(), min(r.top(), avail.bottom() + 1 - h)))
        self.resize(w, h)
        self.move(r.topLeft())

    # ------------------------------------------------------------ pages

    def show_page(self, i):
        """Shows the `i`-th page to print: at once the panel's preview (the
        first) or a white sheet, the large picture when it is drawn."""
        i = max(0, min(i, self.count - 1))
        if i == self.index:
            return
        self.index = i
        self.view.set_image(self.first if i == 0 else None)
        title = self.label(i)
        self.page_label.setText(title)
        self.page_label.setVisible(bool(title))
        self.prev_btn.setEnabled(i > 0)
        self.next_btn.setEnabled(i < self.count - 1)
        self._say("")
        # A PDF render can hold a whole 600-dpi image and may take a
        # while to stop. Skip intervening requests as the user pages ahead.
        if self.drawing():
            self._flight.cancel.set()
        else:
            self._draw()

    def _draw(self):
        cancel = self._flight.start()
        self._busy(True)
        self.draw(self.index, cancel.is_set,
                  lambda img, note: self._drawn(cancel, img, note))

    def _drawn(self, cancel, img, note):
        if cancel is not self._flight.cancel or not shiboken6.isValid(self):
            return  # closed
        self._flight.cancel = None
        if cancel.is_set():
            self._draw()  # the latest requested page
            return
        self._busy(False)
        if img is not None and not img.isNull():
            self.view.set_image(img)
            self._say(note)
        else:  # what is shown stays
            self._say(note, error=True)

    def drawing(self):
        """A page is being drawn."""
        return self._flight.cancel is not None

    def _busy(self, on):
        self.busy.setVisible(on)
        self.busy_text.setVisible(on)

    def _say(self, text, error=False):
        self.note.setStyleSheet("color: %s" % _ERROR_COLOR
                                if error and text else "")
        self.note.setText(text)
        self.note.setToolTip(text)

    def _zoom_buttons(self):
        z = self.view.zoom
        self.in_btn.setEnabled(self.view.can_zoom_in())
        self.out_btn.setEnabled(not z.at_fit())
        self.fit_btn.setEnabled(not z.at_fit())

    # ------------------------------------------------------------ keys

    def keyPressEvent(self, event):  # noqa: N802
        """PgUp/PgDn (Left/Right at fit) and Home/End go through the pages,
        + = - 0 (also with Ctrl) zoom, the arrows move, Esc closes."""
        k, v = event.key(), self.view
        step_x, step_y = max(1, v.width() // 8), max(1, v.height() // 8)
        if event.modifiers() & (Qt.AltModifier | Qt.MetaModifier):
            super().keyPressEvent(event)
            return
        if k == Qt.Key_PageUp:
            self.show_page(self.index - 1)
        elif k == Qt.Key_PageDown:
            self.show_page(self.index + 1)
        elif k == Qt.Key_Home:
            self.show_page(0)
        elif k == Qt.Key_End:
            self.show_page(self.count - 1)
        elif k in (Qt.Key_Plus, Qt.Key_Equal):
            v.zoom_in()
        elif k in (Qt.Key_Minus, Qt.Key_Underscore):
            v.zoom_out()
        elif k == Qt.Key_0:
            v.fit()
        elif k in (Qt.Key_Left, Qt.Key_Right) and v.zoom.at_fit():
            self.show_page(self.index + (1 if k == Qt.Key_Right else -1))
        elif k == Qt.Key_Left:
            v.pan_by(step_x, 0)
        elif k == Qt.Key_Right:
            v.pan_by(-step_x, 0)
        elif k == Qt.Key_Up:
            v.pan_by(0, step_y)
        elif k == Qt.Key_Down:
            v.pan_by(0, -step_y)
        else:
            super().keyPressEvent(event)  # Esc
            return
        event.accept()

    def done(self, result):
        """Closed (Close, Esc, the window's own button, or by the panel):
        its draw stops; its size and place are kept."""
        self._flight.stop()
        if self.prefs is not None:
            self.prefs.setValue("print/previewGeometry", self.saveGeometry())
        super().done(result)
