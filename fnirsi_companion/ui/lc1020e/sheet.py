"""The DMMCheck Plus certificate dialog of the calibration wizard (WIZARD_DESIGN.md 6.3): typing the sheet's values,
or reading them from a photo with the OCR engine, every value ticked by the user before the profile can be saved.

Photo path: the photo is loaded (Qt reads JPEG and PNG), the user drags four handles onto the table's corners
(CornerPicker), the quadrilateral is warped to a rectangle 2000 px wide with QTransform.quadToQuad and QPainter, made
grey and contrast-stretched, then read by core.sheet_ocr in a job (no meter). Every field gets a row with the value
as read (editable), its unit, a crop of its row from the warped image and a box "matches my sheet". A resistor
outside relative 2e-3 of its nominal is shown red and cannot be ticked until it is retyped. With no engine, an
engine error, a timeout or a field not found the dialog says so and the typed table holds what was read, every row
unticked.
"""

from __future__ import annotations

import hashlib
import math

import numpy as np
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QPolygonF, QTransform
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ...core import refprofile as rp
from ...core import sheet_ocr
from .. import style
from ..widgets import label, set_kind

WARP_WIDTH = 2000
HANDLE_R = 7.0
GRAB_R = 16.0
# the rows of the table: key, label, unit text, needed
FIELDS = [
    ("serial", "Serial Number", "", True),
    ("cal_date", "Calibration Date", "", True),
    ("cal_temp_c", "Calibration Temperature", "°C", True),
    ("r100", "100 Ω Resistor", "Ω", True),
    ("r1k", "1 kΩ Resistor", "Ω", True),
    ("r10k", "10 kΩ Resistor", "Ω", True),
    ("r100k", "100 kΩ Resistor", "Ω", True),
] + [("c%d" % i, "Capacitor %d" % i, "F", False) for i in range(1, 5)] \
  + [("l%d" % i, "Inductor %d" % i, "H", False) for i in range(1, 5)]
COL_LABEL, COL_VALUE, COL_UNIT, COL_CROP, COL_OK = range(5)


def warp(image: QImage, quad: list, width: int = WARP_WIDTH) -> QImage:
    """The quadrilateral quad (top-left, top-right, bottom-right, bottom-left, image pixels) of image as a
    rectangle `width` px wide (the height from the mean side lengths), grey, its contrast stretched from the
    1st to the 99th percentile."""
    tl, tr, br, bl = quad

    def dist(a, b):
        return math.hypot(a.x() - b.x(), a.y() - b.y())
    wq = (dist(tl, tr) + dist(bl, br)) / 2.0
    hq = (dist(tl, bl) + dist(tr, br)) / 2.0
    if wq < 1 or hq < 1:
        raise ValueError("the corners enclose no area")
    height = max(1, int(round(width * hq / wq)))
    t = QTransform()
    dst = QPolygonF([QPointF(0, 0), QPointF(width, 0), QPointF(width, height), QPointF(0, height)])
    if not QTransform.quadToQuad(QPolygonF(list(quad)), dst, t):
        raise ValueError("the corners do not form a quadrilateral")
    out = QImage(width, height, QImage.Format_RGB32)
    out.fill(QColor("white"))
    p = QPainter(out)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    p.setTransform(t)
    p.drawImage(0, 0, image)
    p.end()
    grey = out.convertToFormat(QImage.Format_Grayscale8)
    bpl = grey.bytesPerLine()
    arr = np.frombuffer(bytes(grey.constBits()), np.uint8, bpl * height).reshape(height, bpl)[:, :width]
    lo, hi = np.percentile(arr, (1, 99))
    if hi - lo < 1:
        return grey
    st = np.clip((arr.astype(np.float32) - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)
    st = np.ascontiguousarray(st)
    return QImage(st.tobytes(), width, height, width, QImage.Format_Grayscale8).copy()


def png_bytes(image: QImage) -> bytes:
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QIODevice.WriteOnly)
    image.save(buf, "PNG")
    buf.close()
    return bytes(data)


class CornerPicker(QWidget):
    """The photo scaled into the widget with four handles the user drags onto the table's corners (preset to the
    image corners). quad() gives them in image pixels: top-left, top-right, bottom-right, bottom-left."""

    changed = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.image = QImage()
        self.points: list = []
        self._drag = None
        self.setMinimumSize(360, 300)
        self.setMouseTracking(True)

    def set_image(self, image: QImage) -> None:
        self.image = image
        w, h = image.width(), image.height()
        self.points = [QPointF(0, 0), QPointF(w - 1, 0), QPointF(w - 1, h - 1), QPointF(0, h - 1)]
        self.update()
        self.changed.emit()

    def quad(self) -> list:
        return [QPointF(p) for p in self.points]

    def _frame(self) -> tuple:
        """(scale, x offset, y offset) of the image in the widget."""
        if self.image.isNull():
            return 1.0, 0.0, 0.0
        s = min(self.width() / self.image.width(), self.height() / self.image.height())
        return s, (self.width() - self.image.width() * s) / 2.0, (self.height() - self.image.height() * s) / 2.0

    def _to_widget(self, p: QPointF) -> QPointF:
        s, ox, oy = self._frame()
        return QPointF(ox + p.x() * s, oy + p.y() * s)

    def _to_image(self, p: QPointF) -> QPointF:
        s, ox, oy = self._frame()
        x = min(max((p.x() - ox) / s, 0.0), self.image.width() - 1.0)
        y = min(max((p.y() - oy) / s, 0.0), self.image.height() - 1.0)
        return QPointF(x, y)

    def paintEvent(self, _ev) -> None:
        tk = style.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.fillRect(self.rect(), tk["panel-2"])
        if self.image.isNull():
            p.setPen(tk["ink-3"])
            p.drawText(self.rect(), Qt.AlignCenter, "no photo loaded")
            return
        s, ox, oy = self._frame()
        p.drawImage(QRectF(ox, oy, self.image.width() * s, self.image.height() * s), self.image)
        pts = [self._to_widget(q) for q in self.points]
        p.setPen(QPen(tk["hol"], 2))
        p.drawPolygon(QPolygonF(pts))
        p.setBrush(tk["hol"])
        for q in pts:
            p.drawEllipse(q, HANDLE_R, HANDLE_R)

    def mousePressEvent(self, ev) -> None:
        if self.image.isNull():
            return
        pos = ev.position()
        best, d = None, GRAB_R
        for i, q in enumerate(self.points):
            w = self._to_widget(q)
            dd = math.hypot(w.x() - pos.x(), w.y() - pos.y())
            if dd <= d:
                best, d = i, dd
        self._drag = best

    def mouseMoveEvent(self, ev) -> None:
        if self._drag is None:
            return
        self.points[self._drag] = self._to_image(ev.position())
        self.update()

    def mouseReleaseEvent(self, _ev) -> None:
        if self._drag is not None:
            self._drag = None
            self.changed.emit()


class SheetDialog(QDialog):
    """Typing or scanning the certificate. ctx: the window (jobs, ask_open); folder: the References folder.
    After accept(), `profile` is the saved RefProfile and `path` its file."""

    def __init__(self, parent, ctx, folder, photo: bool):
        super().__init__(parent)
        self.ctx, self.folder, self.photo = ctx, folder, photo
        self.profile = None
        self.path = None
        self.sha = None
        self.warped = QImage()
        self.boxes: dict = {}
        self.setWindowTitle("DMMCheck Plus certificate")
        self.setModal(True)
        self.resize(1000, 700)
        lay = QVBoxLayout(self)
        self.message = label("", "hint", word_wrap=True)
        self.message.setObjectName("sheet_message")
        if photo:
            top = QHBoxLayout()
            self.load_button = QPushButton("Choose the photo…")
            self.load_button.clicked.connect(lambda: self.load_photo())
            self.read_button = set_kind(QPushButton("Read"), "primary")
            self.read_button.setEnabled(False)
            self.read_button.clicked.connect(lambda: self.read())
            top.addWidget(self.load_button)
            top.addWidget(self.read_button)
            top.addStretch(1)
            lay.addLayout(top)
            lay.addWidget(label("Drag the four yellow handles onto the corners of the table on the sheet, then "
                                "press Read. Every value must then be ticked against your sheet.", "hint",
                                word_wrap=True))
            self.picker = CornerPicker()
            lay.addWidget(self.picker, 1)
        else:
            self.picker = None
            lay.addWidget(label("Type the values exactly as printed on your certificate and tick each one.",
                                "hint", word_wrap=True))
        lay.addWidget(self.message)
        self.table = QTableWidget(len(FIELDS), 5)
        self.table.setObjectName("sheet_table")
        self.table.setHorizontalHeaderLabels(["Field", "Value", "Unit", "As read", "Matches my sheet"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnHidden(COL_CROP, not photo)
        for r, (key, text, unit, needed) in enumerate(FIELDS):
            it = QTableWidgetItem(text + ("" if needed else " (kept, not used)"))
            it.setFlags(it.flags() & ~Qt.ItemIsEditable)
            self.table.setItem(r, COL_LABEL, it)
            self.table.setItem(r, COL_VALUE, QTableWidgetItem(""))
            u = QTableWidgetItem(unit)
            u.setFlags(u.flags() & ~Qt.ItemIsEditable)
            self.table.setItem(r, COL_UNIT, u)
            ok = QTableWidgetItem("")
            ok.setFlags((ok.flags() | Qt.ItemIsUserCheckable) & ~Qt.ItemIsEditable)
            ok.setCheckState(Qt.Unchecked)
            self.table.setItem(r, COL_OK, ok)
        self.table.itemChanged.connect(self._changed)
        lay.addWidget(self.table, 1)
        bottom = QHBoxLayout()
        self.save_button = set_kind(QPushButton("Save the profile"), "primary")
        self.save_button.setObjectName("sheet_save")
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self.save)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        bottom.addStretch(1)
        bottom.addWidget(cancel)
        bottom.addWidget(self.save_button)
        lay.addLayout(bottom)
        self._check_rows()

    # -- photo ------------------------------------------------------------------------------
    def load_photo(self, path: str | None = None) -> bool:
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, "The certificate photo", "",
                                                  "Images (*.jpg *.jpeg *.png)")
            if not path:
                return False
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            self.message.setText("the photo cannot be read: %s" % e)
            return False
        img = QImage.fromData(data)
        if img.isNull():
            self.message.setText("this photo cannot be loaded: save the photo as JPEG or PNG")
            return False
        self.sha = hashlib.sha256(data).hexdigest()
        self.picker.set_image(img)
        self.read_button.setEnabled(True)
        self.message.setText("photo loaded (%d x %d)" % (img.width(), img.height()))
        return True

    def read(self):
        try:
            self.warped = warp(self.picker.image, self.picker.quad())
        except ValueError as e:
            self.message.setText(str(e))
            return None
        png = png_bytes(self.warped)
        self.read_button.setEnabled(False)
        self.message.setText("reading the sheet…")

        def done(words):
            self.read_button.setEnabled(True)
            self.fill(sheet_ocr.parse_zlm20(words))

        def failed(exc):
            self.read_button.setEnabled(True)
            self.message.setText("%s: type the values below and tick each one" % exc)

        return self.ctx.jobs.submit(lambda _p: sheet_ocr.ocr_tsv(png), what="sheet OCR", on_result=done,
                                    on_error=failed)

    def fill(self, fields: dict) -> None:
        """Puts the fields read into the table, every row unticked; a crop of each row's box from the warped
        image."""
        self.table.blockSignals(True)
        for r, (key, _text, _unit, _needed) in enumerate(FIELDS):
            f = fields.get(key)
            self.table.item(r, COL_VALUE).setText("" if f is None or f.value is None else _show(key, f.value))
            self.table.item(r, COL_OK).setCheckState(Qt.Unchecked)
            if f is not None and not self.warped.isNull():
                l, t, rr, b = f.box
                crop = self.warped.copy(l, t, max(1, rr - l), max(1, b - t))
                lab = QLabel()
                lab.setPixmap(QPixmap.fromImage(crop).scaledToHeight(28, Qt.SmoothTransformation))
                self.table.setCellWidget(r, COL_CROP, lab)
        self.table.blockSignals(False)
        miss = sheet_ocr.missing(fields)
        self.message.setText("read; not found: %s. Check every value against your sheet." % ", ".join(miss)
                             if miss else "read. Check every value against your sheet and tick it.")
        self._check_rows()

    # -- the table ----------------------------------------------------------------------------
    def _changed(self, item) -> None:
        if item.column() == COL_VALUE:
            self.table.blockSignals(True)
            self.table.item(item.row(), COL_OK).setCheckState(Qt.Unchecked)
            self.table.blockSignals(False)
        self._check_rows()

    def value(self, key: str):
        """The parsed value of a row: float for numbers, the text for serial and date; None when empty or not a
        number."""
        r = [k for k, *_ in FIELDS].index(key)
        text = self.table.item(r, COL_VALUE).text().strip()
        if not text:
            return None
        if key in ("serial", "cal_date"):
            return text
        if key == "cal_temp_c":
            return sheet_ocr.parse_value(text, "C")
        if key.startswith("r"):
            return sheet_ocr.parse_value(text, "ohm")
        return sheet_ocr.parse_value(text, "F" if key.startswith("c") else "H")

    def _plausible(self, key: str) -> bool:
        if not key.startswith("r") or key not in sheet_ocr.RESISTOR_NOMINAL:
            return True
        v = self.value(key)
        return v is not None and abs(v / sheet_ocr.RESISTOR_NOMINAL[key] - 1.0) <= rp.PLAUSIBLE

    def _check_rows(self) -> None:
        tk = style.tokens()
        self.table.blockSignals(True)
        for r, (key, _text, _unit, needed) in enumerate(FIELDS):
            ok_item, val_item = self.table.item(r, COL_OK), self.table.item(r, COL_VALUE)
            plausible = self._plausible(key)
            empty = self.value(key) is None
            val_item.setForeground(tk["bad"] if (not plausible and not empty) else tk["ink"])
            can = plausible and not empty
            flags = ok_item.flags()
            ok_item.setFlags(flags | Qt.ItemIsEnabled if can else flags & ~Qt.ItemIsEnabled)
            if not can:
                ok_item.setCheckState(Qt.Unchecked)
            val_item.setToolTip("" if plausible else "more than 0.2 % from the nominal: retype it from the sheet")
        self.table.blockSignals(False)
        self.save_button.setEnabled(all(self.table.item(r, COL_OK).checkState() == Qt.Checked
                                        for r, (_k, _t, _u, needed) in enumerate(FIELDS) if needed))

    def save(self) -> None:
        values = {k: self.value(k) for k in ("r100", "r1k", "r10k", "r100k")}
        extra = {}
        for k, _t, _u, needed in FIELDS:
            if not needed and self.value(k) is not None and \
                    self.table.item([x for x, *_ in FIELDS].index(k), COL_OK).checkState() == Qt.Checked:
                extra[k] = self.value(k)
        prof = rp.dmmcheck_profile(values, self.value("serial"), self.value("cal_date"), self.value("cal_temp_c"),
                                   "ocr" if self.photo else "typed", self.sha, extra)
        for p in prof.parts:
            p.confirmed = True
        try:
            self.path = rp.save_profile(prof, self.folder)
        except (OSError, ValueError) as e:
            self.message.setText("not saved: %s" % e)
            return
        self.profile = prof
        self.accept()


def _show(key: str, v) -> str:
    """A read value as text without rounding: the shortest text that gives back the same number (the user ticks
    exactly what will be saved, every digit the OCR read)."""
    if isinstance(v, str):
        return v
    t = repr(float(v))
    return t[:-2] if t.endswith(".0") else t
