"""LC1020E "Calibrate" page: the calibration wizard (WIZARD_DESIGN.md 2, 3.6), a step list on the left and the
steps P0 .. P9 in a stack on the right, with Back, Next and Cancel below them. Qt's QWizard is not used: its native
frame does not take the program's style sheet.

  P0 Welcome     what the calibration changes and needs; Start; finish an interrupted session (resume)
  P1 Meter check the rules of core.qcal_session.QuickCalSession.check; the level
  P2 References  a DMMCheck Plus certificate (typed or scanned, ui/lc1020e/sheet.py), own resistors with the
                 multimeter's accuracy, or no references (the health check)
  P3 Connection  how each part is connected, drawn in code
  P4 Run         the collector with its prompts (PromptBridge), progress, time, restore failures
  P5 Result      the fit in words (or the health report)
  P6 Write       backups, the typed OK, OCAL_WRITE, read-back; undo and restore offers
  P7 Short/open  lead check and the meter's own sweep, short then open
  P8 After-check the references read again
  P9 Finish      the summary and the files
Every device step is an exclusive job of Page.run inside dev.ocal_session() (in the session's methods). The
prompts block the job's thread in PromptBridge.wait until Continue; Cancel asks the running job to stop.
"""

from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QLineEdit,
                               QListWidget, QListWidgetItem, QProgressBar, QPushButton, QSpinBox,
                               QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ...core import qcal_fit, qcal_session as qs, refprofile as rp
from ...devices import lc1020e as lc
from ...devices.base import Device
from .. import style
from ..base import Page, mono_text, row
from ..widgets import Card, Segmented, label, set_kind
from .sheet import SheetDialog

STEP_NAMES = ["Welcome", "Meter check", "References", "Connection", "Run", "Result", "Write",
              "Short and open", "After-check", "Finish"]
P_WELCOME, P_CHECK, P_REFS, P_CONNECT, P_RUN, P_RESULT, P_WRITE, P_RETAKE, P_AFTER, P_FINISH = range(10)
TABLE_H = 260
OWN_COLUMNS = ["Name", "Multimeter reading (Ω)", "Accuracy (% of reading)", "Counts", "Count size (Ω)",
               "Leads shorted (Ω)", "Where", "Reachable at 1 kHz"]


def _colour(ok: bool | None) -> str:
    tk = style.tokens()
    if ok is None:
        return tk["ink-2"].name()
    return tk["ok" if ok else "bad"].name()


def _item(text: str, editable: bool = False) -> QTableWidgetItem:
    it = QTableWidgetItem(text)
    if not editable:
        it.setFlags(it.flags() & ~Qt.ItemIsEditable)
    return it


def _pct(x) -> str:
    return "—" if x is None else "%+.3f %%" % (100.0 * x)


def _mmss(s: float) -> str:
    s = max(0, int(round(s)))
    return "%d:%02d" % (s // 60, s % 60)


class PromptBridge(QObject):
    """The collector's prompt (WIZARD_DESIGN 3.2 change 4): wait() is called in the job's thread, emits asked and
    blocks until the GUI's Continue calls answer(), testing the job's cancel token every 0.2 s."""

    asked = Signal(object, bool, str)

    def __init__(self):
        super().__init__()
        self._event = threading.Event()
        self.waiting = False

    def wait(self, part, again, note=""):
        self._event.clear()
        self.waiting = True
        self.asked.emit(part, again, note or "")
        try:
            while not self._event.wait(0.2):
                Device._cancel_point()
        finally:
            self.waiting = False

    def answer(self):
        self._event.set()


class PromptPanel(QWidget):
    """The part to connect next, where, the part check's message and a large Continue button. Two steps (P4, P8)
    have one each on the same bridge; is_current() tells whether this panel's step is the one shown, so only that
    panel takes the prompt."""

    def __init__(self, bridge: PromptBridge, is_current=lambda: True):
        super().__init__()
        self.bridge = bridge
        self.is_current = is_current
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.what = label("", "name", word_wrap=True)
        self.what.setObjectName("prompt_what")
        self.where = label("", "label", word_wrap=True)
        self.note = label("", "label", word_wrap=True)
        self.note.setObjectName("prompt_note")
        self.button = set_kind(QPushButton("Continue"), "primary")
        self.button.setObjectName("prompt_continue")
        self.button.setMinimumHeight(44)
        self.button.setEnabled(False)
        self.button.clicked.connect(self.go)
        for w in (self.what, self.where, self.note):
            lay.addWidget(w)
        lay.addWidget(self.button)
        bridge.asked.connect(self.show_prompt)

    def show_prompt(self, part, again, note) -> None:
        if not self.is_current():
            return
        if part.kind == "resistor":
            self.what.setText("%s %s" % ("Connect again:" if again else "Connect", part.label()))
            self.where.setText(part.where or "")
        elif part.kind == "short":
            self.what.setText("Clip the leads together (the short bar)")
            self.where.setText("leave them shorted until the meter has read")
        else:
            self.what.setText("Open terminals: nothing connected, the leads apart")
            self.where.setText("")
        self.note.setText('<span style="color:%s">%s</span>' % (_colour(False), note) if note else "")
        self.button.setEnabled(True)

    def go(self) -> None:
        self.button.setEnabled(False)
        self.what.setText("reading… do not touch the leads or the part")
        self.where.setText("")
        self.note.setText("")
        self.bridge.answer()

    def clear(self) -> None:
        self.button.setEnabled(False)
        self.what.setText("")
        self.where.setText("")
        self.note.setText("")


class ConnectionDrawing(QWidget):
    """A connection drawn in code (DESIGN_UI 2: no image files): "posts" (a part between two neighbouring
    binding posts, the clips on them), "short" (the clips clipped together), "open" (the clips apart)."""

    def __init__(self, kind: str):
        super().__init__()
        self.kind = kind
        self.setMinimumSize(220, 110)

    def _clip(self, p: QPainter, x: float, y: float, up: bool) -> None:
        d = -1 if up else 1
        path = QPainterPath()
        path.moveTo(x, y + d * 34)
        path.lineTo(x, y + d * 12)
        path.moveTo(x - 7, y + d * 12)
        path.lineTo(x + 7, y + d * 12)
        path.lineTo(x + 4, y)
        path.moveTo(x - 7, y + d * 12)
        path.lineTo(x - 4, y)
        p.drawPath(path)

    def paintEvent(self, _ev) -> None:
        tk = style.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w, h = self.width(), self.height()
        cy = h / 2.0
        p.setPen(QPen(tk["ink-2"], 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        if self.kind == "posts":
            xs = (w * 0.3, w * 0.7)
            for x in xs:
                p.drawEllipse(QPointF(x, cy), 10, 10)
            zig = QPainterPath()
            zig.moveTo(xs[0] + 10, cy)
            n, span = 6, (xs[1] - xs[0] - 20)
            for i in range(n):
                zig.lineTo(xs[0] + 10 + span * (i + 0.5) / n, cy + (8 if i % 2 else -8))
            zig.lineTo(xs[1] - 10, cy)
            p.setPen(QPen(tk["hol-icon"], 2))
            p.drawPath(zig)
            p.setPen(QPen(tk["ink-2"], 2))
            self._clip(p, xs[0], cy - 10, True)
            self._clip(p, xs[1], cy - 10, True)
        elif self.kind == "short":
            self._clip(p, w * 0.45, cy, True)
            self._clip(p, w * 0.55, cy, False)
            p.setPen(QPen(tk["hol-icon"], 3))
            p.drawLine(QPointF(w * 0.45, cy), QPointF(w * 0.55, cy))
        else:
            self._clip(p, w * 0.3, cy, True)
            self._clip(p, w * 0.7, cy, True)
        p.setPen(tk["ink-3"])
        p.drawRect(QRectF(0.5, 0.5, w - 1, h - 1))


class Step(QWidget):
    """One page of the wizard: enter() when shown, ready() for Next, next_index() for the page after it."""

    def __init__(self, page: "CalWizardPage", index: int):
        super().__init__()
        self.page, self.index = page, index
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.setSpacing(12)

    def enter(self) -> None:
        """The step is shown."""

    def ready(self) -> bool:
        return True

    def next_index(self) -> int:
        return self.index + 1

    @property
    def session(self):
        return self.page.session


# ------------------------------------------------------------------------------------------------------
# P0 .. P3
# ------------------------------------------------------------------------------------------------------

class WelcomeStep(Step):
    def __init__(self, page, index):
        super().__init__(page, index)
        card = Card("Calibrate the meter")
        card.add(label(
            "The calibration measures your reference resistors at every frequency and writes the meter's gain "
            "factors into its own calibration area. The factory calibration is not touched, and the write can be "
            "undone (Meter settings > Backup > roll back the own calibration area).", "label", word_wrap=True))
        card.add(label(
            "You need: the meter with this firmware on the measure screen, HOLD off; your references (a DMMCheck "
            "Plus with its certificate, or good resistors near 100 Ω, 1 kΩ, 10 kΩ, 100 kΩ and a multimeter whose "
            "accuracy you know); the short bar or the leads to clip together; the same leads for the whole "
            "session; about 30 minutes from Start to Finish.", "label", word_wrap=True))
        self.start_button = set_kind(QPushButton("Start"), "primary")
        self.start_button.setObjectName("wizard_start")
        self.start_button.clicked.connect(self.page.start_session)
        self.resume_button = QPushButton("Finish the interrupted calibration")
        self.resume_button.setObjectName("wizard_resume")
        self.resume_button.hide()
        self.resume_button.clicked.connect(self.page.resume_session)
        self.type_button = set_kind(QPushButton("Type in a certificate…"), "small")
        self.type_button.clicked.connect(lambda: self.page.sheet_dialog(False))
        self.scan_button = set_kind(QPushButton("Scan a certificate photo…"), "small")
        self.scan_button.clicked.connect(lambda: self.page.sheet_dialog(True))
        card.add(row(self.start_button, self.resume_button))
        card.add(row("Prepare references before the clock starts:", self.type_button, self.scan_button))
        self.resume_text = label("", "hint", word_wrap=True)
        card.add(self.resume_text)
        self.lay.addWidget(card)
        self.lay.addStretch(1)

    def enter(self) -> None:
        self.page.find_resume()

    def ready(self) -> bool:
        return False


class CheckStep(Step):
    def __init__(self, page, index):
        super().__init__(page, index)
        card = Card("Meter check")
        self.table = QTableWidget(0, 2)
        self.table.setObjectName("check_table")
        self.table.setHorizontalHeaderLabels(["Check", "Result"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().hide()
        self.table.setMinimumHeight(TABLE_H)
        self.level = QComboBox()
        self.level.setObjectName("check_level")
        self.level.activated.connect(lambda _i: self.run_check())
        self.again = set_kind(QPushButton("Check again"), "small")
        self.again.clicked.connect(lambda: self.run_check())
        card.add(label("Reads only: INFO, STATE, the frequency, level and bias lists and the calibration area. "
                       "Every row must be green.", "hint", word_wrap=True))
        card.add(self.table)
        card.add(row("Level", self.level, self.again))
        self.lay.addWidget(card)
        self.lay.addStretch(1)

    def enter(self) -> None:
        if self.session is not None and self.session.check_report is None:
            self.run_check()

    def run_check(self):
        s = self.session
        if s is None:
            return None
        lv = self.level.currentData() if self.level.count() else None
        return self.page.run("meter check", lambda _p: s.check(lv), self.show, exclusive=True)

    def show(self, rep) -> None:
        self.table.setRowCount(len(rep.rows))
        for r, c in enumerate(rep.rows):
            self.table.setItem(r, 0, _item(c.name))
            it = _item(("warning: " if c.warning else "") + c.text)
            it.setForeground(style.tokens()["ok" if c.ok and not c.warning else ("ink-2" if c.ok else "bad")])
            self.table.setItem(r, 1, it)
        self.table.resizeColumnToContents(0)
        if rep.levels:
            cur = self.session.level
            self.level.blockSignals(True)
            self.level.clear()
            for i, _v, text in rep.levels:
                self.level.addItem(text + (" (found)" if i == rep.found_level else ""), i)
            if cur is not None:
                self.level.setCurrentIndex(max(0, self.level.findData(cur)))
            self.level.blockSignals(False)
        self.page.say("meter check: %s" % ("all green" if rep.ok else "%d red" % len(rep.failures())))
        self.page.update_nav()

    def ready(self) -> bool:
        s = self.session
        return s is not None and s.check_report is not None and s.check_report.ok


class RefStep(Step):
    def __init__(self, page, index):
        super().__init__(page, index)
        self.profile = None
        self.choice = Segmented(["DMMCheck Plus certificate", "My own resistors and my multimeter",
                                 "No references: meter health check"])
        self.choice.setObjectName("ref_choice")
        self.choice.currentIndexChanged.connect(self._choice)
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_sheet())
        self.stack.addWidget(self._build_own())
        self.stack.addWidget(self._build_none())
        self.lay.addWidget(self.choice)
        self.lay.addWidget(self.stack, 1)
        self.problems = label("", "hint", word_wrap=True)
        self.problems.setObjectName("ref_problems")
        self.lay.addWidget(self.problems)

    # -- certificate ------------------------------------------------------------------------
    def _build_sheet(self) -> QWidget:
        card = Card("Certificate")
        self.saved = QComboBox()
        self.saved.setObjectName("ref_saved")
        self.use_button = set_kind(QPushButton("Use"), "small")
        self.use_button.clicked.connect(self.use_saved)
        self.type_button = set_kind(QPushButton("Type in…"), "small")
        self.type_button.clicked.connect(lambda: self.page.sheet_dialog(False))
        self.scan_button = set_kind(QPushButton("Scan a photo…"), "small")
        self.scan_button.clicked.connect(lambda: self.page.sheet_dialog(True))
        self.sheet_table = QTableWidget(0, 4)
        self.sheet_table.setObjectName("ref_sheet_table")
        self.sheet_table.setHorizontalHeaderLabels(["Part", "Value", "Where", "Note"])
        self.sheet_table.horizontalHeader().setStretchLastSection(True)
        self.sheet_table.setMaximumHeight(TABLE_H)
        self.still = QCheckBox("Is this still your sheet? The values above match it.")
        self.still.setObjectName("ref_still")
        self.still.toggled.connect(lambda _b: self._update())
        card.add(row("Saved", self.saved, self.use_button, self.type_button, self.scan_button))
        card.add(self.sheet_table)
        card.add(self.still)
        return card

    def load_saved(self) -> None:
        folder = Path(self.page.ctx.settings.references_folder())
        self.saved.clear()
        self.own_saved.clear()
        for path, prof in rp.load_profiles(folder):
            if prof.kind == "dmmcheck":
                self.saved.addItem("%s (%s)" % (prof.serial, prof.cal_date), str(path))
            elif prof.kind == "own":
                self.own_saved.addItem(prof.name, str(path))

    def use_saved(self) -> None:
        path = self.saved.currentData()
        if not path:
            return
        for p, prof in rp.load_profiles(Path(path).parent):
            if str(p) == path:
                self.set_sheet(prof, fresh=False)

    def set_sheet(self, prof, fresh: bool) -> None:
        self.choice.setCurrentIndex(0)
        self.profile = prof
        self.sheet_table.setRowCount(len(prof.parts))
        for r, part in enumerate(prof.parts):
            self.sheet_table.setItem(r, 0, _item(part.name))
            self.sheet_table.setItem(r, 1, _item(qcal_fit._ohm_text(part.value) if part.value else "—"))
            self.sheet_table.setItem(r, 2, _item(part.where))
            note = "" if part.value and rp.gives_anchor(part.value) else "gives no anchor (95 Ω .. 100 kΩ)"
            self.sheet_table.setItem(r, 3, _item(note))
        self.still.setChecked(fresh)
        self._update()

    # -- own --------------------------------------------------------------------------------
    def _build_own(self) -> QWidget:
        card = Card("Own resistors")
        self.own_table = QTableWidget(0, len(OWN_COLUMNS))
        self.own_table.setObjectName("ref_own_table")
        self.own_table.setHorizontalHeaderLabels(OWN_COLUMNS)
        self.own_table.horizontalHeader().setStretchLastSection(True)
        self.own_table.setMaximumHeight(TABLE_H)
        self.own_table.itemChanged.connect(lambda _i: self._own_changed())
        self.add_button = set_kind(QPushButton("Add resistor"), "small")
        self.add_button.clicked.connect(lambda: self.add_own())
        self.remove_button = set_kind(QPushButton("Remove selected"), "small")
        self.remove_button.clicked.connect(self.remove_own)
        self.own_name = QLineEdit()
        self.own_name.setPlaceholderText("profile name")
        self.own_name.textChanged.connect(lambda _t: self._own_changed())
        self.own_save = set_kind(QPushButton("Save"), "small")
        self.own_save.clicked.connect(self.save_own)
        self.own_saved = QComboBox()
        self.own_use = set_kind(QPushButton("Use"), "small")
        self.own_use.clicked.connect(self.use_own)
        card.add(label("Read each resistor with your multimeter right before the session (zero the leads first, "
                       "or read four-wire). Type the reading and the accuracy from the multimeter's manual for "
                       "that range: ±(% of reading + counts), the count size, and the reading with the leads "
                       "shorted after the zero function (0 for four-wire). The calibration writes a range only "
                       "where your references can see the meter's error.", "hint", word_wrap=True))
        card.add(self.own_table)
        card.add(row(self.add_button, self.remove_button, "Name", self.own_name, self.own_save, "Saved",
                     self.own_saved, self.own_use))
        return card

    def add_own(self, values=None) -> None:
        values = values or ["R%d" % (self.own_table.rowCount() + 1), "", "", "", "", "0", "", ""]
        r = self.own_table.rowCount()
        self.own_table.blockSignals(True)
        self.own_table.insertRow(r)
        for c, v in enumerate(values):
            self.own_table.setItem(r, c, _item(str(v), editable=c < len(OWN_COLUMNS) - 1))
        self.own_table.blockSignals(False)
        self._own_changed()

    def remove_own(self) -> None:
        r = self.own_table.currentRow()
        if r >= 0:
            self.own_table.removeRow(r)
            self._own_changed()

    def own_profile(self):
        """The own table as a profile; ValueError naming the first cell that is not a number."""
        parts = []
        for r in range(self.own_table.rowCount()):
            cells = [self.own_table.item(r, c).text().strip() if self.own_table.item(r, c) else ""
                     for c in range(len(OWN_COLUMNS))]
            nums = []
            for c in (1, 2, 3, 4, 5):
                try:
                    v = float(cells[c].replace(",", "."))
                except ValueError:
                    raise ValueError("%s: %s is not a number" % (cells[0] or "row %d" % (r + 1),
                                                                 OWN_COLUMNS[c])) from None
                nums.append(v)
            dmm = rp.DmmSpec(nums[0], nums[1] / 100.0, nums[2], nums[3], nums[4])
            parts.append(rp.own_part(cells[0], dmm, cells[6]))
        return rp.RefProfile(rp.FORMAT, "own", "", "", None, parts, None, self.own_name.text().strip())

    def _own_changed(self) -> None:
        if self.choice.currentIndex() != 1:
            return
        try:
            prof = self.own_profile()
        except ValueError as e:
            self.profile = None
            self.problems.setText(str(e))
            self.page.update_nav()
            return
        self.own_table.blockSignals(True)
        for r, part in enumerate(prof.parts):
            text = ""
            if not part.dmm.problems():
                um, up = rp.reachable(part, 2, 0.0)
                text = "%.2g in magnitude, %.2g rad in phase" % (um, up)
                if not rp.gives_anchor(part.value):
                    text += "; gives no anchor (95 Ω .. 100 kΩ)"
            self.own_table.setItem(r, len(OWN_COLUMNS) - 1, _item(text))
        self.own_table.blockSignals(False)
        self.profile = prof
        self._update()

    def save_own(self) -> None:
        try:
            prof = self.own_profile()
            path = rp.save_profile(prof, Path(self.page.ctx.settings.references_folder()))
        except (ValueError, OSError) as e:
            self.page.say("not saved: %s" % e, error=True)
            return
        self.page.say("profile saved: %s" % path)
        self.load_saved()

    def use_own(self) -> None:
        path = self.own_saved.currentData()
        if not path:
            return
        for p, prof in rp.load_profiles(Path(path).parent):
            if str(p) == path:
                self.own_table.setRowCount(0)
                self.own_name.setText(prof.name)
                for part in prof.parts:
                    d = part.dmm
                    self.add_own([part.name, "%g" % d.reading, "%g" % (d.a * 100.0), "%g" % d.n, "%g" % d.q,
                                  "%g" % d.r0, part.where, ""])

    # -- none -------------------------------------------------------------------------------
    def _build_none(self) -> QWidget:
        card = Card("Meter health check")
        self.count = QSpinBox()
        self.count.setRange(1, 4)
        self.count.setValue(4)
        self.count.valueChanged.connect(lambda _v: self._none_changed())
        card.add(label(qcal_fit.HealthReport.SENTENCE, "label", word_wrap=True))
        card.add(label("Use any stable resistors between 100 Ω and 100 kΩ; they are named part 1, part 2 and so "
                       "on in the prompts. Nothing is written to the meter.", "hint", word_wrap=True))
        card.add(row("Parts", self.count))
        return card

    def _none_changed(self) -> None:
        if self.choice.currentIndex() != 2:
            return
        parts = [rp.RefPart("part %d" % (i + 1), None, None, rp.DMMCHECK_UNC, "", True, "")
                 for i in range(self.count.value())]
        self.profile = rp.RefProfile(rp.FORMAT, "none", "", "", None, parts, None, "health check")
        self._update()

    # -- common -----------------------------------------------------------------------------
    def _choice(self, i: int) -> None:
        self.stack.setCurrentIndex(i)
        self.profile = None
        if i == 1:
            if self.own_table.rowCount() == 0:
                self.add_own()
            self._own_changed()
        elif i == 2:
            self._none_changed()
        self._update()

    def _update(self) -> None:
        probs = self.profile.validate() if self.profile is not None else ["choose or enter your references"]
        if self.profile is not None and self.profile.kind == "dmmcheck" and not self.still.isChecked():
            probs = probs + ["tick that this is still your sheet"]
        s = self.session
        if self.profile is not None and not probs:
            n = len(self.profile.parts)
            t = qs.projection(n, self.profile.kind)
            if t > qs.BUDGET_S:
                probs = ["%d parts take about %s, more than 30 minutes: leave out %d" % (
                    n, _mmss(t), n - qs.max_parts(self.profile.kind))]
        self.problems.setText("; ".join(probs))
        if s is not None and self.profile is not None and not probs:
            try:
                s.set_profile(self.profile)
            except qs.WriteRefused as e:
                self.problems.setText(str(e))
        self.page.update_nav()

    def enter(self) -> None:
        self.load_saved()
        self._update()

    def ready(self) -> bool:
        s = self.session
        return s is not None and self.profile is not None and s.profile is self.profile and \
            not self.problems.text()


class ConnectStep(Step):
    def __init__(self, page, index):
        super().__init__(page, index)
        cards = QHBoxLayout()
        for kind, title, text in (
                ("posts", "A reference", "Clip the leads on the two neighbouring binding posts either side of the "
                                         "part (posts further apart give a series sum, not used here)."),
                ("short", "Short", "Clip the leads together, or use the short bar."),
                ("open", "Open", "Nothing connected, the leads apart.")):
            c = Card(title)
            c.add(ConnectionDrawing(kind))
            c.add(label(text, "hint", word_wrap=True))
            cards.addWidget(c)
        self.lay.addLayout(cards)
        self.lay.addWidget(label("While the meter reads, touch neither the leads nor the part. Keep the same leads "
                                 "for the whole session: the correction refers to the reading with these leads.",
                                 "label", word_wrap=True))
        self.ready_box = QCheckBox("I have the parts ready")
        self.ready_box.setObjectName("connect_ready")
        self.ready_box.toggled.connect(lambda _b: self.page.update_nav())
        self.lay.addWidget(self.ready_box)
        self.lay.addStretch(1)

    def ready(self) -> bool:
        return self.ready_box.isChecked()


# ------------------------------------------------------------------------------------------------------
# P4 .. P9
# ------------------------------------------------------------------------------------------------------

class RunStep(Step):
    def __init__(self, page, index):
        super().__init__(page, index)
        self.result = None
        card = Card("Run")
        self.plan_label = label("", "label", word_wrap=True)
        self.plan_label.setObjectName("run_plan")
        self.start_button = set_kind(QPushButton("Start"), "primary")
        self.start_button.setObjectName("run_start")
        self.start_button.clicked.connect(lambda: self.start())
        self.prompt = PromptPanel(page.bridge, lambda: page.stack.currentIndex() == self.index)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setObjectName("run_progress")
        self.progress_text = label("", "hint", word_wrap=True)
        self.time_label = label("", "mono")
        self.time_label.setObjectName("run_time")
        self.parts = QListWidget()
        self.parts.setObjectName("run_parts")
        self.parts.setSelectionMode(QAbstractItemView.NoSelection)
        self.parts.setMaximumHeight(160)
        self.result_label = label("", "label", word_wrap=True)
        self.result_label.setObjectName("run_result")
        self.restore_button = QPushButton("Restore again")
        self.restore_button.setObjectName("run_restore")
        self.restore_button.hide()
        self.restore_button.clicked.connect(lambda: self.restore_again())
        card.add(self.plan_label)
        card.add(row(self.start_button))
        card.add(self.prompt)
        card.add(self.progress)
        card.add(self.progress_text)
        card.add(self.time_label)
        card.add(self.parts)
        card.add(self.result_label)
        card.add(row(self.restore_button))
        self.lay.addWidget(card)
        self.lay.addStretch(1)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        page.bridge.asked.connect(self._asked)

    def enter(self) -> None:
        s = self.session
        self.parts.clear()
        if s is None or s.profile is None:
            self.plan_label.setText("choose the references first")
            self.start_button.setEnabled(False)
            return
        names = [p.name for p in s.profile.parts] + ["short", "open", "short again"]
        for n in names:
            self.parts.addItem(QListWidgetItem("next: %s" % n))
        t = qs.projection(len(s.profile.parts), s.profile.kind)
        total = s.elapsed() + qs.remaining("run", len(s.profile.parts), s.profile.kind, s.move_s())
        # WIZARD_DESIGN 2.11: Start only while the projection (user allowance included) is within the budget, and
        # while the time already spent plus the steps still to come is too
        over = t > qs.BUDGET_S or total > qs.BUDGET_S
        self.plan_label.setText(
            "%d parts, then short, open, short. Projected time from the meter check to Finish: %s (%s from now)%s"
            % (len(s.profile.parts), _mmss(t), _mmss(total - s.elapsed()),
               "; more than 30 minutes: go back and leave out a part" if over else "."))
        self.start_button.setEnabled((self.result is None or (not self.result.ok and not self.result.restore_failures))
                                     and not over and s.step in ("checked", "new"))
        self.tick()

    def start(self):
        s = self.session
        self.start_button.setEnabled(False)
        self.timer.start()

        def done(res):
            self.timer.stop()
            self.prompt.clear()
            self.result = res
            self.result_label.setText(res.text + ("" if not res.summary else "\n" + "\n".join(res.summary[-8:])))
            self.result_label.setStyleSheet("color: %s" % _colour(res.ok and not res.restore_failures))
            self.restore_button.setVisible(bool(res.restore_failures))
            # a run that did not complete may start again once the meter's settings are back as found
            self.start_button.setEnabled(not res.ok and not res.restore_failures)
            self.page.say("run: %s" % res.text)
            self.page.update_nav()

        def failed(_e):
            self.timer.stop()
            self.prompt.clear()
            self.start_button.setEnabled(True)
            self.page.update_nav()

        return self.page.run("calibration run", lambda p: s.collect(self.page.bridge.wait, p), done,
                             exclusive=True, failed=failed, progress=self._progress)

    def _progress(self, frac, text) -> None:
        self.progress.setValue(int(max(0.0, min(1.0, frac)) * 1000))
        if text:
            self.progress_text.setText(text)

    def _asked(self, part, again, _note) -> None:
        if self.page.stack.currentIndex() != self.index or again:
            return                          # another step's prompt, or the same part once more
        names = [self.parts.item(i).text() for i in range(self.parts.count())]
        for i, t in enumerate(names):
            if t.startswith("connect now: "):
                self.parts.item(i).setText("done: " + t[len("connect now: "):])
        for i, t in enumerate(names):
            if t.startswith("next: "):
                self.parts.item(i).setText("connect now: " + t[len("next: "):])
                break

    def tick(self) -> None:
        s = self.session
        if s is None or s.profile is None:
            return
        try:
            est = s.estimate("run" if self.result is None else "write")
        except qs.WriteRefused:
            return
        self.time_label.setText("elapsed %s, estimate %s%s" % (_mmss(s.elapsed()), _mmss(est),
                                                               "  (over 30 minutes)" if est > qs.BUDGET_S else ""))

    def restore_again(self):
        s = self.session

        def done(fails):
            self.result.restore_failures = fails
            self.restore_button.setVisible(bool(fails))
            self.start_button.setEnabled(not fails and not self.result.ok)
            self.result_label.setText("restore: %s" % ("; ".join(fails) if fails else "the meter's settings are "
                                                                                       "back as found"))
            self.result_label.setStyleSheet("color: %s" % _colour(not fails))
            self.page.update_nav()

        return self.page.run("restore", lambda _p: s.restore_again(), done, exclusive=True)

    def ready(self) -> bool:
        return self.result is not None and self.result.ok


class ResultStep(Step):
    COLUMNS = ["Reference", "Frequency", "Before", "Expected after", "Status"]

    def __init__(self, page, index):
        super().__init__(page, index)
        self.fit = None
        card = Card("Result")
        self.sentence = label("", "label", word_wrap=True)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setObjectName("result_table")
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().hide()
        self.table.setMinimumHeight(TABLE_H)
        self.freq_label = label("", "label", word_wrap=True)
        self.freq_label.setObjectName("result_frequencies")
        self.vendor_label = label("", "label", word_wrap=True)
        self.level_label = label("", "hint", word_wrap=True)
        self.decisions_label = label("", "hint", word_wrap=True)
        self.details = mono_text()
        self.details.setObjectName("result_details")
        self.details.setMinimumHeight(160)
        self.finish_button = set_kind(QPushButton("Finish without writing"), "small")
        self.finish_button.clicked.connect(lambda: self.page.go(P_FINISH))
        for w in (self.sentence, self.table, self.freq_label, self.vendor_label, self.level_label,
                  self.decisions_label):
            card.add(w)
        card.add(label("Details", "label"))
        card.add(self.details)
        card.add(row(self.finish_button))
        self.lay.addWidget(card)

    def enter(self) -> None:
        s = self.session
        if s is None or s.run is None or self.fit is not None:
            return
        self.page.run("fit", lambda _p: s.fit(), self.show)

    def show(self, fr) -> None:
        self.fit = fr
        if fr.health:
            self.sentence.setText(qcal_fit.HealthReport.SENTENCE)
            self.table.hide()
            self.details.setPlainText(fr.report_text)
            self.page.update_nav()
            return
        self.sentence.setText("Before: the meter's reading during the run against the reference value. Expected "
                              "after: what the fit predicts for the corrected reading.")
        self.table.setRowCount(len(fr.rows))
        for r, x in enumerate(fr.rows):
            self.table.setItem(r, 0, _item("%s (%s)" % (x.part, qcal_fit._ohm_text(x.value))))
            self.table.setItem(r, 1, _item(qcal_fit._hz_text(x.hz)))
            self.table.setItem(r, 2, _item(_pct(x.before)))
            self.table.setItem(r, 3, _item(_pct(x.after)))
            it = _item("corrected" if x.corrected else "keeps the factory correction")
            it.setToolTip(x.reason)
            it.setForeground(style.tokens()["ok" if x.corrected else "ink-2"])
            self.table.setItem(r, 4, it)
        self.freq_label.setText("\n".join(fr.frequency_lines))
        self.vendor_label.setText("\n".join(fr.vendor_lines))
        self.level_label.setText(fr.level_note)
        self.decisions_label.setText("\n".join(d.text for d in fr.decisions))
        extra = ("\n\nNotes of the partial fit (not blocking):\n" + "\n".join(fr.notes)) if fr.notes else ""
        self.details.setPlainText(fr.report_text + extra + ("\n\n" + fr.error if fr.error else ""))
        if not fr.written:
            self.page.say("no frequency is corrected: %s" % "; ".join(fr.frequency_lines))
        self.page.update_nav()

    def ready(self) -> bool:
        s = self.session
        if self.fit is None or s is None:
            return False
        if self.fit.health:
            return True
        try:
            s.plan_write()
        except qs.WriteRefused:
            return False
        return True

    def next_index(self) -> int:
        return P_FINISH if self.fit is not None and self.fit.health else P_WRITE


class WriteStep(Step):
    def __init__(self, page, index):
        super().__init__(page, index)
        self.report = None
        card = Card("Write")
        self.text = label("", "label", word_wrap=True)
        self.text.setObjectName("write_text")
        self.write_button = set_kind(QPushButton("Write the calibration…"), "danger")
        self.write_button.setObjectName("write_button")
        self.write_button.clicked.connect(lambda: self.write())
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.result_label = label("", "label", word_wrap=True)
        self.result_label.setObjectName("write_result")
        self.undo_button = set_kind(QPushButton("Undo this write…"), "danger")
        self.undo_button.clicked.connect(lambda: self.undo())
        self.restore_a = set_kind(QPushButton("Restore copy A…"), "danger")
        self.restore_a.clicked.connect(lambda: self.restore("A"))
        self.restore_b = set_kind(QPushButton("Restore copy B…"), "danger")
        self.restore_b.clicked.connect(lambda: self.restore("B"))
        self.recheck_button = QPushButton("Check the calibration area again")
        self.recheck_button.clicked.connect(lambda: self.recheck())
        for b in (self.undo_button, self.restore_a, self.restore_b, self.recheck_button):
            b.hide()
        card.add(self.text)
        card.add(row(self.write_button))
        card.add(self.progress)
        card.add(self.result_label)
        card.add(row(self.undo_button, self.restore_a, self.restore_b, self.recheck_button))
        self.lay.addWidget(card)
        self.lay.addStretch(1)

    def enter(self) -> None:
        s = self.session
        if s is None:
            return
        if (s.step == "writing" or s.write_sent) and self.report is None:
            self.text.setText("A write of this session did not end in a known state.")
            self.write_button.setEnabled(False)
            self.recheck_button.show()
            return
        try:
            plan = s.plan_write()
        except qs.WriteRefused as e:
            self.text.setText(str(e))
            self.write_button.setEnabled(False)
            return
        dropped = ("\nThe write drops these sections of the active record: %s." % ", ".join(plan.dropped_sections)
                   if plan.dropped_sections else "")
        self.text.setText(
            "OCAL_WRITE puts a new record into the meter's own calibration area with the gain factors for %s. The "
            "previous record stays as the rollback copy; the factory calibration is not touched. Both settings "
            "copies and both area slots are backed up first, then the record is read back.%s\nAfterwards the short "
            "and the open must be taken again." % (", ".join(qcal_fit._hz_text(h) for h in plan.written), dropped))
        self.write_button.setEnabled(self.report is None or self.report.outcome == "nothing committed")

    def write(self):
        s = self.session
        word = self.page.confirm("Write the calibration", self.text.text())
        if word is None:
            return None
        self.write_button.setEnabled(False)
        return self.page.run("calibration write", lambda p: s.write(word, p), self.show, exclusive=True,
                             progress=lambda f, _t: self.progress.setValue(int(f * 1000)),
                             failed=self._write_failed)

    def _write_failed(self, _e) -> None:
        """An error the session did not turn into a report: once a chunk was sent only the check may follow."""
        s = self.session
        sent = s is not None and s.write_sent
        self.write_button.setEnabled(not sent)
        self.recheck_button.setVisible(sent)
        self.page.update_nav()

    def show(self, rep) -> None:
        self.report = rep
        self.progress.setValue(1000)
        self.result_label.setText(rep.text)
        self.result_label.setStyleSheet("color: %s" % _colour(rep.outcome == "written"))
        mism = rep.outcome == "mismatch"
        self.undo_button.setVisible(mism and rep.undo_ok)
        self.restore_a.setVisible(mism and any(m.startswith("settings copy A") for m in rep.mismatches))
        self.restore_b.setVisible(mism and any(m.startswith("settings copy B") for m in rep.mismatches))
        self.recheck_button.setVisible(rep.outcome == "stopped")
        s = self.session
        self.write_button.setEnabled(rep.outcome in ("nothing committed", "refused")
                                     and not (s is not None and s.write_sent))
        self.page.say("write: %s" % rep.text)
        self.page.update_nav()

    def undo(self):
        s = self.session
        word = self.page.confirm("Undo this write", "OCAL_ROLLBACK revokes the record just written; the meter "
                                 "uses the record before it again. Both area slots are backed up first.")
        if word is None:
            return None
        return self.page.run("rollback", lambda _p: s.rollback(word),
                             lambda r: self.page.say("rolled back: %s" % r.describe()), exclusive=True)

    def restore(self, copy: str):
        s = self.session
        word = self.page.confirm("Restore copy %s" % copy,
                                 "Copy %s of the settings is written back from the backup made before the write "
                                 "(%s); the meter restarts afterwards." % (copy, s._settings_backup))
        if word is None:
            return None
        return self.page.run("restore copy %s" % copy, lambda _p: s.restore_settings(copy, word),
                             lambda r: self.page.say("copy %s restored: %s" % (copy, r.describe())),
                             exclusive=True)

    def recheck(self):
        s = self.session
        return self.page.run("calibration area check", lambda _p: s.recheck_write(self.page.dev), self.show,
                             exclusive=True)

    def ready(self) -> bool:
        return self.report is not None and self.report.outcome == "written"

    def next_index(self) -> int:
        s = self.session
        return P_RETAKE if s is not None and s.retake_needed else P_AFTER


class RetakeStep(Step):
    def __init__(self, page, index):
        super().__init__(page, index)
        self.done: dict = {}
        self.final = None
        card = Card("Short and open again")
        card.add(label("The gain factors changed, so the meter needs its short and open taken again with the same "
                       "leads. The leads are still clipped together from the run: the short comes first.",
                       "label", word_wrap=True))
        self.buttons, self.texts = {}, {}
        for kind, text in (("short", "Check the leads and take the short…"),
                           ("open", "Check the leads and take the open…")):
            b = set_kind(QPushButton(text), "danger")
            b.setObjectName("retake_" + kind)
            b.clicked.connect(lambda _c=False, k=kind: self.retake(k))
            t = label("", "label", word_wrap=True)
            t.setObjectName("retake_%s_text" % kind)
            self.buttons[kind], self.texts[kind] = b, t
            card.add(row(b))
            card.add(t)
        self.check_button = QPushButton("Check the factory table")
        self.check_button.setObjectName("retake_check")
        self.check_button.clicked.connect(lambda: self.check())
        self.check_button.hide()
        card.add(row(self.check_button))
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress_text = label("", "hint", word_wrap=True)
        self.final_label = label("", "label", word_wrap=True)
        self.final_label.setObjectName("retake_final")
        self.restore_row = QHBoxLayout()
        card.add(self.progress)
        card.add(self.progress_text)
        card.add(self.final_label)
        card.add(self.restore_row)
        self.lay.addWidget(card)
        self.lay.addStretch(1)

    def enter(self) -> None:
        s = self.session
        if s is not None and "short" in s.retakes:
            self.done["short"] = True
        self._buttons()

    def _buttons(self) -> None:
        s = self.session
        unknown = bool(s is not None and s.retake_unknown)        # a sweep's end not known: compare first
        self.check_button.setVisible(unknown)
        self.buttons["short"].setEnabled(not unknown and not self.done.get("short"))
        self.buttons["open"].setEnabled(not unknown and bool(self.done.get("short")) and not self.done.get("open"))

    def check(self):
        s = self.session
        self.check_button.setEnabled(False)

        def done(results):
            self.check_button.setEnabled(True)
            for kind, rep in results:
                self.show(kind, rep)
            self._buttons()

        return self.page.run("factory table check", lambda _p: s.retake_check(), done, exclusive=True,
                             failed=lambda _e: (self.check_button.setEnabled(True), self._buttons()))

    def retake(self, kind: str):
        s = self.session
        word = self.page.confirm("Take the %s" % kind,
                                 "The leads are read three times first (%s). Then CALIBRATE %s: the meter runs its "
                                 "own sweep and saves the result into its settings; both settings copies are "
                                 "backed up first and the factory table is compared afterwards."
                                 % ("below 1 Ω" if kind == "short" else "above 100 kΩ",
                                    "type 0 (short)" if kind == "short" else "type 11 (open)"))
        if word is None:
            return None
        self.buttons[kind].setEnabled(False)

        def progress(f, t):
            self.progress.setValue(int(f * 1000))
            if t:
                self.progress_text.setText(t)

        return self.page.run("%s calibration" % kind, lambda p: s.retake(kind, word, p),
                             lambda rep: self.show(kind, rep), exclusive=True, progress=progress,
                             failed=lambda _e: self._buttons())

    def show(self, kind: str, rep) -> None:
        self.texts[kind].setText(rep.text)
        self.texts[kind].setStyleSheet("color: %s" % _colour(rep.ok))
        if rep.lead is not None and not rep.lead.ok:
            self.buttons[kind].setText("Check again…")
        if rep.factory_changes:
            for copy in ("A", "B"):
                if any(c.startswith("copy %s" % copy) for c in rep.factory_changes):
                    b = set_kind(QPushButton("Restore copy %s from %s…" % (copy, Path(rep.backup).name)), "danger")
                    b.clicked.connect(lambda _c=False, cp=copy, path=rep.backup: self.restore(cp, path))
                    self.restore_row.addWidget(b)
            self.buttons["short"].setEnabled(False)
            self.buttons["open"].setEnabled(False)
            self.page.update_nav()
            return
        if rep.ok:
            self.done[kind] = True
        self._buttons()
        if self.done.get("short") and self.done.get("open"):
            s = self.session
            self.page.run("calibration area check", lambda _p: s.retake_status(), self._final, exclusive=True)
        self.page.update_nav()

    def _final(self, res) -> None:
        ok, text = res
        self.final = ok
        self.final_label.setText(text)
        self.final_label.setStyleSheet("color: %s" % _colour(ok))
        if not ok:
            self.done.clear()
            self.buttons["short"].setText("Take both again: the short…")
            self._buttons()
        self.page.update_nav()

    def restore(self, copy: str, path: str):
        dev = self.page.dev
        word = self.page.confirm("Restore copy %s" % copy, "Copy %s of the settings is written back from %s (the "
                                 "backup made right before the calibration); the meter restarts afterwards."
                                 % (copy, path))
        if word is None:
            return None
        return self.page.run("restore copy %s" % copy, lambda _p: dev.restore(Path(path), copy, word),
                             lambda r: self.page.say("copy %s restored: %s" % (copy, r.describe())),
                             exclusive=True)

    def ready(self) -> bool:
        return bool(self.final)


class AfterStep(Step):
    COLUMNS = ["Reference", "Frequency", "Before", "After", "Spread", "Gain applied", ""]

    def __init__(self, page, index):
        super().__init__(page, index)
        self.result = None
        card = Card("After-check")
        card.add(label("Each reference is read again at every frequency: five readings at least 2 s apart, the "
                       "median shown. A reading worse than before by more than its own spread is marked for you to "
                       "look at; nothing is changed by it.", "hint", word_wrap=True))
        self.start_button = set_kind(QPushButton("Start the after-check"), "primary")
        self.start_button.setObjectName("after_start")
        self.start_button.clicked.connect(lambda: self.start())
        self.prompt = PromptPanel(page.bridge, lambda: page.stack.currentIndex() == self.index)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setObjectName("after_table")
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().hide()
        self.table.setMinimumHeight(TABLE_H)
        self.result_label = label("", "label", word_wrap=True)
        self.restore_button = set_kind(QPushButton("Restore again"), "primary")
        self.restore_button.setObjectName("after_restore")
        self.restore_button.clicked.connect(lambda: self.restore_again())
        self.restore_button.hide()
        card.add(row(self.start_button, self.restore_button))
        card.add(self.prompt)
        card.add(self.progress)
        card.add(self.table)
        card.add(self.result_label)
        self.lay.addWidget(card)

    def start(self):
        s = self.session
        self.start_button.setEnabled(False)

        def done(res):
            self.prompt.clear()
            self.result = res
            self.table.setRowCount(len(res.rows))
            for r, x in enumerate(res.rows):
                vals = ["%s (%s)" % (x.part, qcal_fit._ohm_text(x.value)), qcal_fit._hz_text(x.hz), _pct(x.before),
                        _pct(x.after), ("%s .. %s" % (qcal_fit._ohm_text(x.spread[0]), qcal_fit._ohm_text(x.spread[1]))
                                        if x.spread else "—"), "yes" if x.gain_applied else "no",
                        "look at this" if x.worse else ""]
                for c, v in enumerate(vals):
                    self.table.setItem(r, c, _item(v))
            text = res.text or "done"
            if res.restore_failures:
                text += "; the meter's settings were not all restored: " + "; ".join(res.restore_failures)
            self.result_label.setText(text)
            self.restore_button.setVisible(bool(res.restore_failures))
            self.start_button.setEnabled((res.cancelled or bool(res.text)) and not res.restore_failures)
            self.page.update_nav()

        return self.page.run("after-check", lambda p: s.after_check(self.page.bridge.wait, p), done, exclusive=True,
                             progress=lambda f, _t: self.progress.setValue(int(f * 1000)),
                             failed=lambda _e: self.start_button.setEnabled(True))

    def restore_again(self):
        s = self.session
        self.restore_button.setEnabled(False)

        def done(fails):
            self.restore_button.setEnabled(True)
            self.restore_button.setVisible(bool(fails))
            self.result_label.setText("restore: %s" % ("; ".join(fails) if fails else
                                                       "the meter's settings are back as found"))
            self.result_label.setStyleSheet("color: %s" % _colour(not fails))
            if self.result is not None:
                self.result.restore_failures = list(fails)
                self.start_button.setEnabled((self.result.cancelled or bool(self.result.text)) and not fails)
            self.page.update_nav()

        return self.page.run("restore", lambda _p: s.restore_again(), done, exclusive=True,
                             failed=lambda _e: self.restore_button.setEnabled(True))

    def ready(self) -> bool:
        return (self.result is not None and not self.result.cancelled and not self.result.text
                and not self.result.restore_failures)


class FinishStep(Step):
    def __init__(self, page, index):
        super().__init__(page, index)
        card = Card("Finish")
        self.summary = mono_text()
        self.summary.setObjectName("finish_summary")
        self.summary.setMinimumHeight(260)
        self.files_button = set_kind(QPushButton("Show files"), "small")
        self.files_button.clicked.connect(self.show_files)
        self.new_button = set_kind(QPushButton("New calibration"), "small")
        self.new_button.clicked.connect(self.page.reset)
        card.add(self.summary)
        card.add(row(self.files_button, self.new_button))
        card.add(label("Undo: Meter settings > Backup > roll back the own calibration area, or restore the .ocal "
                       "file of the backups.", "hint", word_wrap=True))
        self.lay.addWidget(card)

    def enter(self) -> None:
        s = self.session
        if s is None:
            return
        self.summary.setPlainText(s.summary_text())

    def show_files(self) -> None:
        s = self.session
        if s is not None and s.dir is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(s.dir)))

    def ready(self) -> bool:
        return False


# ------------------------------------------------------------------------------------------------------
# the page
# ------------------------------------------------------------------------------------------------------

class CalWizardPage(Page):
    title = "Calibrate"
    status_names = dict(lc.STATUS_NAME)
    STEP_CLASSES = (WelcomeStep, CheckStep, RefStep, ConnectStep, RunStep, ResultStep, WriteStep, RetakeStep,
                    AfterStep, FinishStep)

    def __init__(self, ctx, device, *, sleep=None, clock=None, now=None):
        super().__init__(ctx, device)
        self.session = None
        self.resumable = None
        self._time = {k: v for k, v in (("sleep", sleep), ("clock", clock), ("now", now)) if v is not None}
        self.bridge = PromptBridge()
        outer = QHBoxLayout()
        outer.setSpacing(16)
        self.step_list = QListWidget()
        self.step_list.setObjectName("wizard_steps")
        self.step_list.setSelectionMode(QAbstractItemView.NoSelection)
        self.step_list.setFocusPolicy(Qt.NoFocus)
        self.step_list.setFixedWidth(170)
        for i, name in enumerate(STEP_NAMES):
            self.step_list.addItem(QListWidgetItem("P%d  %s" % (i, name)))
        right = QVBoxLayout()
        self.stack = QStackedWidget()
        self.stack.setObjectName("wizard_stack")
        self.steps = [cls(self, i) for i, cls in enumerate(self.STEP_CLASSES)]
        for s in self.steps:
            self.stack.addWidget(s)
        nav = QHBoxLayout()
        self.back_button = QPushButton("Back")
        self.back_button.setObjectName("wizard_back")
        self.back_button.clicked.connect(self.back)
        self.next_button = set_kind(QPushButton("Next"), "primary")
        self.next_button.setObjectName("wizard_next")
        self.next_button.clicked.connect(self.next)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("wizard_cancel")
        self.cancel_button.clicked.connect(self.cancel)
        nav.addWidget(self.cancel_button)
        nav.addStretch(1)
        nav.addWidget(self.back_button)
        nav.addWidget(self.next_button)
        right.addWidget(self.stack, 1)
        right.addLayout(nav)
        outer.addWidget(self.step_list)
        outer.addLayout(right, 1)
        self.body.addLayout(outer)
        # a bound method, not a lambda: Qt drops the connection when this page is deleted (the job runner lives on)
        self.ctx.jobs.busy_changed.connect(self._busy_changed)
        self.go(P_WELCOME)

    def _busy_changed(self, _busy) -> None:
        self.update_nav()

    # -- folders and session -------------------------------------------------------------------
    def folders(self) -> qs.SessionFolders:
        st = self.ctx.settings
        return qs.SessionFolders(st.calibrations_folder(), st.backups_folder())

    def start_session(self) -> None:
        self.session = qs.QuickCalSession(self.dev, None, self.folders(), **self._time)
        for st in self.steps:
            for attr in ("result", "fit", "report", "final"):
                if hasattr(st, attr):
                    setattr(st, attr, None)
        self.go(P_CHECK)

    def find_resume(self) -> None:
        """P0: offers to finish the newest session of this meter at step "writing", "written" or
        "short-retaken" (QuickCalSession.resume); "written" / "short-retaken" only while OCAL_INFO shows the
        retake flag set."""
        welcome = self.steps[P_WELCOME]
        welcome.resume_button.hide()
        welcome.resume_text.setText("")
        self.resumable = None
        if self.dev is None or getattr(self.dev, "info", None) is None:
            return                          # no identified meter: no session of it to finish
        try:
            s = qs.QuickCalSession.resume(self.dev, self.folders(), **self._time)
        except OSError:
            return
        if s is None:
            return
        if s.step == "writing":
            self._offer(s, "A write of the session %s did not end in a known state: finish it to check the "
                           "calibration area." % s.dir.name)
            return
        if not self.dev.has(lc.OCAL_INFO):
            return

        def done(oi):
            if oi.flag(lc.OF_RETAKE):
                self._offer(s, "The session %s wrote the gain factors; the short and open still have to be taken "
                               "again." % s.dir.name)

        self.run("OCAL_INFO", lambda _p: self.dev.ocal_info(), done, exclusive=True, quiet=True)

    def _offer(self, s, text: str) -> None:
        self.resumable = s
        welcome = self.steps[P_WELCOME]
        welcome.resume_button.show()
        welcome.resume_text.setText(text)

    def resume_session(self) -> None:
        if self.resumable is None:
            return
        self.session = self.resumable
        self.go(P_WRITE if self.session.step == "writing" else P_RETAKE)

    def sheet_dialog(self, photo: bool):
        dlg = SheetDialog(self, self.ctx, Path(self.ctx.settings.references_folder()), photo)
        if dlg.exec() and dlg.profile is not None:
            refs = self.steps[P_REFS]
            refs.load_saved()
            refs.set_sheet(dlg.profile, fresh=True)
            self.say("certificate saved: %s" % dlg.path)
            return dlg.profile
        return None

    # -- navigation ---------------------------------------------------------------------------
    def go(self, i: int) -> None:
        self.stack.setCurrentIndex(i)
        tk = style.tokens()
        for k in range(self.step_list.count()):
            it = self.step_list.item(k)
            it.setForeground(tk["ink"] if k == i else tk["ink-3"])
            f = it.font()
            f.setBold(k == i)
            it.setFont(f)
        self.steps[i].enter()
        self.update_nav()

    def current(self) -> Step:
        return self.steps[self.stack.currentIndex()]

    def update_nav(self) -> None:
        i = self.stack.currentIndex()
        busy = self.ctx.jobs.busy
        self.back_button.setEnabled(i in (P_REFS, P_CONNECT) and not busy)
        self.next_button.setVisible(i not in (P_WELCOME, P_FINISH))
        self.next_button.setEnabled(not busy and self.steps[i].ready())

    def set_busy(self, busy: bool) -> None:
        super().set_busy(busy)
        self.update_nav()

    def next(self) -> None:
        cur = self.current()
        if cur.ready():
            self.go(cur.next_index())

    def back(self) -> None:
        i = self.stack.currentIndex()
        if i in (P_REFS, P_CONNECT):
            self.go(i - 1)

    def cancel(self) -> None:
        """A running job is asked to stop (at its next cancel point; the restore runs to its end). Without one the
        wizard goes back to the start; the session's files stay."""
        job = self.ctx.jobs.exclusive_job
        if job is not None:
            if self.ctx.jobs.cancel():
                self.say("cancel requested: the job stops at its next safe point")
            else:
                self.say("cannot cancel now: %s" % job.cancel.why_not, error=True)
            return
        self.reset()

    def reset(self) -> None:
        self.session = None
        for st in self.steps:
            for attr in ("result", "fit", "report", "final"):
                if hasattr(st, attr):
                    setattr(st, attr, None)
        self.steps[P_RETAKE].done.clear()
        self.go(P_WELCOME)

    def stop(self) -> None:
        self.steps[P_RUN].timer.stop()
