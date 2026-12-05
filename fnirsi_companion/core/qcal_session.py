"""One session of the LC1020E calibration wizard (WIZARD_DESIGN.md 3.4): the steps P1 .. P9 without Qt, their files,
the time budget and the resume of an interrupted session.

Steps and their device work (every one holds the port with `dev.ocal_session()` for its whole body, M1):
  check        P1: INFO, STATE, LCR_TABLES 2 / 3 / 4, OCAL_INFO and the active record (reads only); a table of rules
  collect      P4: core.qcal_collect.Collector check, backups, run (the restore inside); raw.jsonl, run.json
  fit          P5: core.qcal_fit (fit_run, body_for, plain_result; rule 5.2 for own references; fit_health for a
               health check); no device
  write        P6 steps 1, 3, 4: settings backup, OCAL_WRITE (the .ocal backup inside), read-back; an error of the
               write is decided by OCAL_INFO against the one read before it and never sent again by itself (M4)
  retake       P7: lead check, settings backup, CALIBRATE 0 (short) / 11 (open), factory table compared
  after_check  P8: the calibrated state set, five MEASURE per reference and frequency, the found state restored
Files: <Calibrations>/LC1020E-<UID>/<YYYYmmdd-HHMMSS>/ holding session.json (os.replace after every step), raw.jsonl,
run.json (or health.json), fit-report.txt / .json (or health-report.txt), body.bin, write.json, retake.json,
check.json, summary.txt. Backups stay in <Backups>/LC1020E-<UID>/ (the device's backup folder); session.json names
them.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt

from ..devices import lc1020e as lc
from ..devices.base import (CONFIRM_WORD, AnswerTimeout, Cancelled, DeviceError, PortLost, SafetyRefused,
                            StatusError, cancel_token)
from . import qcal_collect as qc
from . import qcal_fit
from . import refprofile as rp

SESSION_FORMAT = 1
BUDGET_S = 1800.0               # owner 2026-12-05: "a calibratin should take max 30 mins"
# step times of the owner's meter, 2026-12-05 (WIZARD_DESIGN 2.11, from the run's raw log and the files' stamps)
T_MOVE = 55.1                   # average seconds per lead move (385.5 / 7)
T_RUN_RESISTOR = 22.55          # run reading per resistor (mean of 27.5, 20.8, 21.2, 20.7)
T_TERMINALS = 65.2 + 64.6 + 65.1
T_WRITE = 21.0
T_RETAKE_SHORT, T_RETAKE_OPEN = 68.0, 133.0
T_CHECK_POINT = 13.1            # after-check seconds per point (at speed 2, F15)
T_USER = 120.0                  # reading the pages (an allowance, F11)
LEAD_SHORT_MAX = 1.0            # METER-CAL: short |Z| < 1 ohm in all three reads
LEAD_OPEN_MIN = 1e5             # METER-CAL: open |Z| > 100 kohm in all three reads
FACTORY_END = 0x5A4             # METER-CAL: an offset mod 0x1000 below 0x5A4 is the factory table
CHECK_ORDER = (5, 0, 1, 2, 3, 4)     # after-check frequency indices: 60, 100, 120, 1000, 10000, 100000 Hz
AFTER_SETTLE_S = 3.0            # verify.py: 3 s after LCR_SET frequency
AFTER_GAP_S = 2.0               # verify.py: MEASUREs at least 2 s apart
STEPS = ("new", "checked", "collected", "fitted", "writing", "written", "rolled-back", "short-retaken", "retaken",
         "after-checked", "finished")
RESUME_STEPS = ("writing", "written", "short-retaken")


class WriteRefused(Exception):
    """plan_write / write: the write is not offered (the reason in words)."""


# ---------------------------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------------------------

@dataclass
class CheckRow:
    name: str
    ok: bool
    text: str
    warning: bool = False


@dataclass
class CheckReport:
    rows: list
    levels: list = field(default_factory=list)          # [(index, volts, text)] of LCR_TABLES list 3
    found_level: int | None = None
    dropped_sections: list = field(default_factory=list)
    uid: str = ""
    firmware: str = ""
    capabilities: int = 0
    ocal_flags: int | None = None

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.rows)

    def failures(self) -> list:
        return [r for r in self.rows if not r.ok]


@dataclass
class RunResult:
    ok: bool
    text: str
    run: dict | None = None
    restore_failures: list = field(default_factory=list)
    summary: list = field(default_factory=list)
    backups: list = field(default_factory=list)
    refused: bool = False


@dataclass
class FitResult:
    health: bool
    written: list = field(default_factory=list)
    body: bytes | None = None
    rows: list = field(default_factory=list)
    frequency_lines: list = field(default_factory=list)
    vendor_lines: list = field(default_factory=list)
    decisions: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    report_text: str = ""
    level_note: str = ""
    health_report: object = None
    error: str = ""


@dataclass
class WritePlan:
    body: bytes
    written: list
    dropped_sections: list
    frequency_lines: list


@dataclass
class WriteReport:
    outcome: str                    # "written", "mismatch", "nothing committed", "stopped", "refused"
    text: str
    result: object = None           # OcalWriteResult
    backup: str = ""
    mismatches: list = field(default_factory=list)
    settings_changed: bool = False
    retake_needed: bool = False
    flags: int | None = None
    undo_ok: bool = False           # the active record is the one this session wrote: "Undo this write" may revoke it


@dataclass
class LeadCheck:
    kind: str
    ok: bool
    values: list
    text: str


@dataclass
class RetakeReport:
    kind: str
    ok: bool
    text: str
    lead: LeadCheck | None = None
    backup: str = ""
    cal: object = None
    factory_changes: list = field(default_factory=list)


@dataclass
class CheckRowAfter:
    part: str
    fi: int
    hz: int
    value: float
    before: float | None
    after: float | None
    theta: float | None
    spread: tuple | None
    readings: int
    gain_applied: bool
    worse: bool


@dataclass
class AfterCheck:
    rows: list
    cancelled: bool
    restore_failures: list
    text: str = ""


# ---------------------------------------------------------------------------------------------
# time budget (WIZARD_DESIGN 2.11)
# ---------------------------------------------------------------------------------------------

def projection(n_parts: int, kind: str = "dmmcheck", move_s: float = T_MOVE) -> float:
    """Seconds from P1 to Finish for a profile of n resistors: moves n + 3 in P4, 1 in P7, n in P8 at move_s each;
    device time per resistor 22.55 s (run) and 6 x 13.1 s (after-check); terminals, write and retakes as logged;
    the user allowance U. A health check has no write, retake or after-check."""
    if kind == "none":
        return (n_parts + 3) * move_s + n_parts * T_RUN_RESISTOR + T_TERMINALS + T_USER
    return ((n_parts + 3 + 1 + n_parts) * move_s + n_parts * (T_RUN_RESISTOR + 6 * T_CHECK_POINT)
            + T_TERMINALS + T_WRITE + T_RETAKE_SHORT + T_RETAKE_OPEN + T_USER)


def max_parts(kind: str = "dmmcheck", move_s: float = T_MOVE) -> int:
    """The most resistors whose projection stays within BUDGET_S."""
    n = 0
    while projection(n + 1, kind, move_s) <= BUDGET_S:
        n += 1
    return n


def remaining(stage: str, n_parts: int, kind: str, move_s: float) -> float:
    """Seconds of the steps still to come from the start of `stage` ("run", "write", "retake-short",
    "retake-open", "after", "finish"), with move_s per lead move."""
    t = 0.0
    order = ["run", "write", "retake-short", "retake-open", "after", "finish"]
    if stage not in order:
        raise ValueError("stage %r" % stage)
    todo = order[order.index(stage):]
    if "run" in todo:
        t += (n_parts + 3) * move_s + n_parts * T_RUN_RESISTOR + T_TERMINALS
    if kind == "none":
        return t
    if "write" in todo:
        t += T_WRITE
    if "retake-short" in todo:
        t += T_RETAKE_SHORT
    if "retake-open" in todo:
        t += T_RETAKE_OPEN + move_s
    if "after" in todo:
        t += n_parts * (move_s + 6 * T_CHECK_POINT)
    return t


# ---------------------------------------------------------------------------------------------
# helpers with the meter
# ---------------------------------------------------------------------------------------------

def lead_check(dev, kind: str, reads: int = 3, gap_s: float = 2.0, sleep=time.sleep) -> LeadCheck:
    """The lead check of METER-CAL before a short / open calibration: `reads` MEASURE answers gap_s apart; short
    needs |Z| < 1 ohm in all, open |Z| > 100 kohm in all (the no-reading set reads 1e10 and passes)."""
    if kind not in ("short", "open"):
        raise ValueError("kind short or open")
    values = []
    for k in range(reads):
        if k:
            sleep(gap_s)
        values.append(float(dev.measure().z))
    if kind == "short":
        ok = all(math.isfinite(v) and v < LEAD_SHORT_MAX for v in values)
        bad = "not a short: clip the leads together and press Check again"
    else:
        ok = all(v > LEAD_OPEN_MIN for v in values)
        bad = "not open: separate the leads (nothing connected) and press Check again"
    worst = max(values) if kind == "short" else min(values)
    text = ("The leads read %s in all %d reads" % (_ohm_text(worst), reads) if ok else
            "The leads read %s, %s" % (_ohm_text(worst), bad))
    return LeadCheck(kind, ok, values, text)


def factory_table_same(before: list, after: list) -> list:
    """METER-CAL byte ranges: per copy the offsets below 0x5A4 (the factory table) that differ, as text; [] when
    both factory tables are unchanged."""
    out = []
    for name, a, b in zip("AB", before, after):
        diff = [i for i in range(min(FACTORY_END, len(a), len(b))) if a[i] != b[i]]
        if diff or len(a) != len(b):
            out.append("copy %s: factory table changed at %d bytes (first at 0x%03X)"
                       % (name, len(diff), diff[0] if diff else 0))
    return out


def gain_mask(body: bytes) -> int:
    """The OCAL_INFO gain frequencies a body gives: bit fi when the GAIN entry has a cell with all four bits."""
    sec = lc.parse_body(body).get(lc.SEC_GAIN)
    out = 0
    if sec is None:
        return 0
    for fi in range(6):
        g = lc.unpack_gain_freq(sec[fi * lc.GAIN_ENTRY_SIZE:(fi + 1) * lc.GAIN_ENTRY_SIZE])
        if g.any_cell():
            out |= 1 << fi
    return out


def readback(dev, body: bytes, result, copies_before: list, *, retake_expected: bool,
             mask: int | None = None) -> list:
    """P6 step 4: OCAL_INFO active with the write result's slot and sequence, gain frequencies as the body gives,
    no section rejected, OF_RETAKE as expected; the active slot read and parsed: CRC valid, this meter's UID, the
    body byte for byte; both settings copies read again with the CRC-32s of copies_before. Returns the differences
    (a settings copy's line starts with "settings copy")."""
    out = []
    info = dev.ocal_info()
    if not info.active:
        out.append("OCAL_INFO: no record active")
    if (info.active_slot, info.active_sequence) != (result.slot, result.sequence):
        out.append("OCAL_INFO: active slot %d sequence %d, the write answered slot %d sequence %d"
                   % (info.active_slot, info.active_sequence, result.slot, result.sequence))
    want = gain_mask(body) if mask is None else mask
    if info.gain_frequencies != want:
        out.append("OCAL_INFO: gain frequencies %s, written %s"
                   % (_fis(info.gain_frequencies), _fis(want)))
    if info.sections_rejected:
        out.append("OCAL_INFO: sections rejected: %s" % ", ".join(info.rejected_names()))
    if info.flag(lc.OF_RETAKE) != retake_expected:
        out.append("OCAL_INFO: retake short/open %s, expected %s"
                   % ("set" if info.flag(lc.OF_RETAKE) else "clear", "set" if retake_expected else "clear"))
    if result.slot in (0, 1):
        raw = dev.ocal_read_slot(result.slot, lc.OCAL_HEADER + len(body))
        rec = lc.parse_ocal_record(raw, result.slot)
        if not rec.valid:
            out.append("slot %d read back: %s" % (result.slot, rec.why))
        else:
            if rec.uid != dev.info.uid:
                out.append("slot %d read back: UID %s, not this meter's" % (result.slot, rec.uid.hex().upper()))
            if rec.sequence != result.sequence:
                out.append("slot %d read back: sequence %d, written %d" % (result.slot, rec.sequence,
                                                                          result.sequence))
            if rec.body != body:
                diff = [i for i in range(min(len(rec.body), len(body))) if rec.body[i] != body[i]]
                out.append("slot %d read back: the body differs from the body sent (%d bytes, %d different%s)"
                           % (result.slot, len(rec.body), len(diff) + abs(len(rec.body) - len(body)),
                              ", first at %d" % diff[0] if diff else ""))
    else:
        out.append("the write answered slot %d" % result.slot)
    for i, crc in enumerate(copies_before):
        now = lc.crc32(dev.read_copy(i))
        if now != crc:
            out.append("settings copy %s: CRC-32 0x%08X, before the write 0x%08X" % (lc.COPY_NAME[i], now, crc))
    return out


def _fis(mask: int) -> str:
    hz = [qcal_fit._hz_text(lc.OCAL_FREQ[i]) for i in range(6) if mask >> i & 1]
    return ", ".join(hz) if hz else "none"


def _ohm_text(v: float) -> str:
    if not math.isfinite(v):
        return "no reading"
    if v >= 1e9:
        return "%.3g ohm (no reading)" % v
    return qc._ohm(v)


def _crcs(path) -> list:
    return [lc.crc32(c["data"]) for c in lc.LC1020E.load_backup(Path(path))["copies"]]


def _write_json(path: Path, doc) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1, sort_keys=True, allow_nan=False, default=_json_default)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _json_default(o):
    if isinstance(o, (bytes, bytearray)):
        return bytes(o).hex()
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, (set, tuple)):
        return list(o)
    raise TypeError("%r is not JSON" % (o,))


class _RawLog:
    """REF-RUN JsonLog: one JSON line per write, flushed; the file opened with mode 'x' (a new log) or 'a' (the
    restore of restore_again appended to its run's log)."""

    def __init__(self, path: Path, mode: str = "x"):
        self.path = path
        self.fh = open(path, mode, encoding="utf-8")

    def write(self, d: dict) -> None:
        self.fh.write(json.dumps(d, sort_keys=True, allow_nan=False) + "\n")
        self.fh.flush()

    def close(self) -> None:
        self.fh.close()


# ---------------------------------------------------------------------------------------------
# folders
# ---------------------------------------------------------------------------------------------

class SessionFolders:
    """<root>/LC1020E-<UID>/<YYYYmmdd-HHMMSS>/ per session; backups: the folder the device's backups go to."""

    def __init__(self, root, backups):
        self.root, self.backups = Path(root), Path(backups)

    def meter_dir(self, uid: str) -> Path:
        return self.root / ("%s-%s" % (lc.MODEL, uid))

    def new_session(self, uid: str, now: datetime) -> Path:
        base = self.meter_dir(uid)
        stamp = now.strftime("%Y%m%d-%H%M%S")
        path, n = base / stamp, 1
        while path.exists():
            n += 1
            path = base / ("%s-%d" % (stamp, n))
        path.mkdir(parents=True)
        return path

    def sessions(self, uid: str) -> list:
        """The session folders of this meter that hold a session.json, newest first."""
        base = self.meter_dir(uid)
        if not base.is_dir():
            return []
        return sorted((p for p in base.iterdir() if (p / "session.json").is_file()), key=lambda p: p.name,
                      reverse=True)


# ---------------------------------------------------------------------------------------------
# the session
# ---------------------------------------------------------------------------------------------

class QuickCalSession:
    """One calibration of one meter with one reference profile. The profile may be given later (set_profile):
    P1 runs before P2 chooses it, and the 30-minute clock starts when the session is made (entering P1). sleep and
    clock are injected (tests)."""

    def __init__(self, dev, profile, folders: SessionFolders, now=datetime.now, sleep=time.sleep,
                 clock=time.monotonic):
        self.dev, self.profile, self.folders = dev, profile, folders
        self._now, self._sleep, self._clock = now, sleep, clock
        self.step = "new"
        self.dir: Path | None = None
        self.level: int | None = None
        self.check_report: CheckReport | None = None
        self.collector = None
        self.run: dict | None = None
        self.before: dict = {}
        self.restore_failures: list = []
        self.fit_result: FitResult | None = None
        self.write_report: WriteReport | None = None
        self.found: dict | None = None
        self.lbits: list = []
        self.bbits: list = []
        self.retake_needed = False
        self.retakes: dict = {}
        self.after: AfterCheck | None = None
        self.backups: list = []
        self.times: dict = {}
        self.moves: list = []
        self.written: list = []
        self.ocal_before = None
        self.ocal_after = None
        self._body_sent: bytes | None = None
        self.write_sent = False         # the first OCAL_WRITE chunk went out; cleared only by "nothing committed"
        self.resumed = False            # rebuilt from session.json (resume)
        self.retake_unknown: dict = {}  # kind -> settings backup of a sweep whose end is not known
        self._copies_before: list = []
        self._gain_before = None
        self._settings_backup = ""
        self.t0 = clock()

    @property
    def health(self) -> bool:
        return self.profile is not None and self.profile.kind == "none"

    def set_profile(self, profile) -> None:
        """P2's choice; refused once the run has started."""
        if self.step not in ("new", "checked"):
            raise WriteRefused("the references cannot change after the run")
        self.profile = profile
        self._save()

    # -- files ------------------------------------------------------------------------------
    def _save(self) -> None:
        if self.dir is None:
            return
        doc = {
            "format": SESSION_FORMAT, "step": self.step,
            "profile": self.profile.as_dict() if self.profile is not None else None, "level": self.level,
            "uid": self.dev.info.uid_hex, "firmware": self.dev.info.firmware,
            "capabilities": self.dev.info.capabilities, "found": self.found, "lbits": self.lbits,
            "bbits": self.bbits, "backups": self.backups, "times": self.times, "moves": self.moves,
            "written": self.written, "retake_needed": self.retake_needed,
            "ocal_before": self.ocal_before, "ocal_after": self.ocal_after,
            "before": [[p, fi, z, th] for (p, fi), (z, th) in sorted(self.before.items())],
            "restore_failures": self.restore_failures, "copies_before": self._copies_before,
            "settings_backup": self._settings_backup, "write_sent": self.write_sent,
            "retake_unknown": self.retake_unknown,
        }
        _write_json(self.dir / "session.json", doc)

    def _mark(self, step: str) -> None:
        self.step = step
        self.times[step] = self._now().isoformat(timespec="seconds")
        self._save()

    def _ensure_dir(self) -> Path:
        if self.dir is None:
            self.dir = self.folders.new_session(self.dev.info.uid_hex, self._now())
        return self.dir

    def elapsed(self) -> float:
        return self._clock() - self.t0

    def move_s(self) -> float:
        """The average lead move of this session so far, else the logged T_MOVE."""
        return sum(self.moves) / len(self.moves) if self.moves else T_MOVE

    def estimate(self, stage: str) -> float:
        """Elapsed seconds plus the steps from `stage` on (WIZARD_DESIGN 2.11)."""
        if self.profile is None:
            raise WriteRefused("no references chosen")
        return self.elapsed() + remaining(stage, len(self.profile.parts), self.profile.kind, self.move_s())

    # -- P1 -----------------------------------------------------------------------------------
    def check(self, level: int | None = None) -> CheckReport:
        """P1: the rules of the check table, each with its reason; reads only (INFO, STATE, LCR_TABLES 2 / 3 / 4,
        OCAL_INFO, OCAL_READ of the active record). level: the chosen index of list 3 (None: the level found)."""
        dev, rows = self.dev, []
        rep = CheckReport(rows)
        with dev.ocal_session():
            info = dev.read_info()
            rep.uid, rep.firmware, rep.capabilities = info.uid_hex, info.firmware, info.capabilities
            rows.append(CheckRow("protocol", info.protocol == 1, "INFO protocol %d (1 needed)" % info.protocol))
            rows.append(CheckRow("firmware text", info.firmware.startswith("LC1020E"),
                                 "firmware \"%s\"" % info.firmware + ("" if info.firmware.startswith("LC1020E")
                                                                      else ": not an LC1020E firmware")))
            for bit, what in ((lc.CAP_OCAL, "own calibration area"),
                              (lc.CAP_DIRECT_SET, "direct changes (LCR_SET without key jobs)"),
                              (lc.CAP_FREQ_60HZ, "frequency index 5 = 60 Hz"),
                              (lc.CAP_CAL_SWEEP, "own short / open sweep")):
                ok = info.has(bit)
                rows.append(CheckRow("capability %d" % bit, ok, "%s: %s" % (what, "present" if ok else
                                                                             "missing in this firmware")))
            st = dev.read_state()
            rows.append(CheckRow("screen", st.screen == 1, "screen %s (the measure screen is needed)"
                                 % lc.SCREEN_NAME.get(st.screen, st.screen)))
            bad = [f for f in ("calibration running", "power off requested", "powered-off mode", "hold")
                   if st.flag(f)]
            rows.append(CheckRow("flags", not bad, "none of calibration running, power off requested, powered-off "
                                 "mode, hold" if not bad else "set: " + ", ".join(bad)))
            freqs = [v for v, _ in dev.lcr_tables(2).entries]
            levels = dev.lcr_tables(3).entries
            try:
                biases = dev.lcr_tables(4).entries
            except StatusError:
                biases = []
            okf = tuple(freqs) == qc.FREQ_HZ
            rows.append(CheckRow("frequency list", okf, "%s Hz%s" % (", ".join("%g" % f for f in freqs),
                                 "" if okf else " (100, 120, 1000, 10000, 100000, 60 Hz in this order needed)")))
            rep.levels = [(i, float(v), t) for i, (v, t) in enumerate(levels)]
            lbits = [qc.f32bits(v) for v, _ in levels]
            bbits = [qc.f32bits(v) for v, _ in biases]
            found_level = lbits.index(qc.f32bits(st.level)) if qc.f32bits(st.level) in lbits else None
            rep.found_level = found_level
            chosen = found_level if level is None else level
            self.level = chosen
            okl = chosen is not None and 0 <= chosen < len(lbits) and chosen <= 2 and bool(bbits) and bbits[0] == 0
            rows.append(CheckRow("level / bias lists", okl,
                                 "level index %s of %d entries, bias entry 0 %s" % (
                                     chosen, len(lbits), "0 V" if bbits and bbits[0] == 0 else "not 0 V")))
            restorable = (st.frequency in freqs and found_level is not None and qc.f32bits(st.bias) in bbits
                          and 0 <= st.range <= 4 and 0 <= st.speed <= 2)
            rows.append(CheckRow("found state", restorable,
                                 "frequency %d Hz, level %g V, bias %g V, range %d, speed %d%s" % (
                                     st.frequency, st.level, st.bias, st.range, st.speed,
                                     "" if restorable else ": not in the lists, could not be restored")))
            if info.has(lc.CAP_OCAL):
                oi = dev.ocal_info()
                rep.ocal_flags = oi.flags
                blocking = [lc.OCAL_INFO_FLAGS[b] for b in (lc.OF_UID, lc.OF_NEWER, lc.OF_XFER) if oi.flag(b)]
                rows.append(CheckRow("area flags", not blocking,
                                     "flags: %s" % (", ".join(lc.flag_names(oi.flags, lc.OCAL_INFO_FLAGS)) or "none")
                                     + ("; blocking: " + ", ".join(blocking) if blocking else "")))
                if oi.flag(lc.OF_SECT):
                    rows.append(CheckRow("section rejected", True, "the meter rejected section(s) of the active "
                                         "record: %s" % ", ".join(oi.rejected_names()), warning=True))
                try:
                    _oi, sections = dev.ocal_active_sections()
                    dropped = [lc.SECTION_NAME.get(s, "section %d" % s) for s in sorted(sections)
                               if s not in (lc.SEC_META, lc.SEC_GAIN)]
                    rep.dropped_sections = dropped
                    rows.append(CheckRow("active record", True,
                                         ("the write replaces the active record; these sections are dropped: "
                                          + ", ".join(dropped)) if dropped else
                                         "the active record holds no section other than META and GAIN",
                                         warning=bool(dropped)))
                except DeviceError as e:
                    rows.append(CheckRow("active record", False, "the active record could not be read: %s" % e))
            else:
                rows.append(CheckRow("area flags", False, "no own calibration area (capability 26 missing)"))
        folder = self.folders.backups
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / ".write-test"
            probe.write_bytes(b"")
            probe.unlink()
            okb = self.dev.backup_folder is not None
            rows.append(CheckRow("backup folder", okb, "%s %s" % (folder, "is writable" if okb else
                                                                  "is writable, but the meter has no backup folder")))
        except OSError as e:
            rows.append(CheckRow("backup folder", False, "%s is not writable (%s)" % (folder, e)))
        self.check_report = rep
        if rep.ok:
            self._ensure_dir()
            self._mark("checked")
        return rep

    # -- P4 -----------------------------------------------------------------------------------
    def plan(self) -> qc.Plan:
        """The collector's plan from the profile and the chosen level."""
        res = [qc.Part(p.name, "resistor", None if self.health else float(p.value), 0, p.where,
                       p.rel_unc if isinstance(p.rel_unc, (int, float)) and p.rel_unc > 0 else rp.DMMCHECK_UNC)
               for p in self.profile.parts]
        return qc.Plan(qc.default_parts(res), level=self.level, health=self.health)

    def collect(self, prompt, progress=None) -> RunResult:
        """P4: Collector.check, the backups, Collector.run, all inside `dev.ocal_session()`. prompt(part, again,
        note) blocks until the user continues. The raw log stays in the session folder in every case; run.json (or
        health.json) only after a complete run."""
        if self.check_report is None or not self.check_report.ok:
            raise WriteRefused("the meter check has not passed")
        if self.profile is None:
            raise WriteRefused("no references chosen")
        problems = self.profile.validate()
        if problems:
            raise WriteRefused("the references are not complete: " + "; ".join(problems))
        folder = self._ensure_dir()
        raw_path, n = folder / "raw.jsonl", 1
        while raw_path.exists():            # a run after a refused / stopped one keeps the earlier log
            n += 1
            raw_path = folder / ("raw-%d.jsonl" % n)
        log = _RawLog(raw_path)
        self.raw_path = raw_path
        stamp = self._now()
        note = ("Companion %s" % stamp.strftime("%Y%m%d-%H%M%S"))[:28]

        def ask(part, again):
            t = self._clock()
            prompt(part, again, col.check_note)
            self.moves.append(round(self._clock() - t, 3))

        col = qc.Collector(self.dev, self.plan(), ask, log.write, progress, clock=self._clock, sleep=self._sleep,
                           unix_time=int(stamp.timestamp()), note=note)
        self.collector = col
        self.times["run-start"] = stamp.isoformat(timespec="seconds")
        try:
            with self.dev.ocal_session():
                try:
                    col.check(folder)
                except qc.Refused as e:
                    return RunResult(False, "refused, nothing was changed: %s" % e, refused=True)
                try:
                    paths = col.backup(self.folders.backups)
                except (OSError, DeviceError, StatusError, AnswerTimeout, PortLost) as e:
                    return RunResult(False, "backup failed, nothing was changed: %s" % e, refused=True)
                self.backups += [str(p) for p in paths]
                self.found, self.lbits, self.bbits = col.found, col.lbits, col.bbits
                self._save()
                try:
                    run = col.run()
                except qc.Aborted as e:
                    self.restore_failures = list(col.restore_failures)
                    self._save()
                    return RunResult(False, "the run stopped: %s" % e, restore_failures=self.restore_failures,
                                     summary=col.summary(), backups=list(self.backups))
        finally:
            log.close()
        run["collector"]["raw_log"] = str(raw_path)
        self.run = run
        self.before = dict(col.before)
        self.restore_failures = list(col.restore_failures)
        name = "health.json" if self.health else "run.json"
        with open(folder / name, "x", encoding="utf-8") as fh:
            json.dump(run, fh, indent=1, sort_keys=True, allow_nan=False)
        self._mark("collected")
        text = "%d windows kept" % len(run["windows"])
        if self.restore_failures:
            text += "; the restore of the meter's settings failed: " + "; ".join(self.restore_failures)
        return RunResult(True, text, run, list(self.restore_failures), col.summary(), list(self.backups))

    def _restorer(self) -> qc.Collector:
        """A Collector that holds only what its restore needs (the found state and the lists of the check)."""
        if self.found is None:
            raise WriteRefused("no state was found by a check: nothing to restore")
        col = qc.Collector(self.dev, self.plan(), lambda part, again: None, lambda d: None,
                           clock=self._clock, sleep=self._sleep)
        col.found, col.lbits, col.bbits = dict(self.found), list(self.lbits), list(self.bbits)
        col.info, col.uid = self.dev.info, self.dev.info.uid_hex
        return col

    def restore_again(self) -> list:
        """P4 "Restore again": the restore steps once more; returns the failures (also kept). Its log lines are
        appended to the raw log of the run (whose own file was closed when the run ended)."""
        col = self.collector or self._restorer()
        log = _RawLog(self.raw_path, "a") if getattr(self, "raw_path", None) else None
        if log is not None:
            col.log = qc._Log(log.write)
        try:
            with self.dev.ocal_session():
                self.restore_failures = col.restore()
        finally:
            if log is not None:
                log.close()
        self._save()
        return list(self.restore_failures)

    # -- P5 -----------------------------------------------------------------------------------
    def fit(self) -> FitResult:
        """P5: the fit of the run (no device). Own references: rule 5.2 drops the cells it refuses. Health check:
        fit_health, a report, no body."""
        if self.run is None:
            raise WriteRefused("no complete run")
        folder = self._ensure_dir()
        level = self.level_text()
        if self.health:
            rep = qcal_fit.fit_health(self.run)
            (folder / "health-report.txt").write_text(rep.text() + "\n", encoding="utf-8")
            self.fit_result = FitResult(True, health_report=rep, report_text=rep.text(), level_note=level)
            self._mark("fitted")
            return self.fit_result
        rf = qcal_fit.fit_run(self.run)
        decisions = []
        if self.profile.kind == "own":
            decisions, drop = rp.rule_cells(self.run, self.profile, self.before)
            if drop:
                rf = qcal_fit.drop_cells(rf, drop, self.run)
        written = qcal_fit.written_frequencies(rf)
        res = FitResult(False, written=[qcal_fit.FREQ_HZ[f] for f in written], decisions=decisions,
                        level_note=level)
        res.rows = qcal_fit.plain_result(self.run, rf, self.before)
        res.frequency_lines = qcal_fit.frequency_lines(rf)
        res.vendor_lines = qcal_fit.vendor_words(self.run, rf)
        res.notes = ["%s: %s" % (qcal_fit._hz_text(qcal_fit.FREQ_HZ[fi]), n)
                     for fi, ff in sorted(rf.fits.items()) for n in ff.notes]
        res.report_text = qcal_fit.report_text(rf)
        (folder / "fit-report.txt").write_text(res.report_text + "\n", encoding="utf-8")
        _write_json(folder / "fit-report.json", qcal_fit.report_dict(rf))
        if written:
            try:
                res.body = qcal_fit.body_for(self.run, rf)
            except (ValueError, lc.OcalValidationError) as e:
                res.error = "the body failed the value rules: %s" % e
                res.body = None
        self.written = list(written)
        self.fit_result = res
        self._mark("fitted")
        return res

    def level_text(self) -> str:
        if self.check_report is None or self.level is None:
            return ""
        lv = [t for i, _v, t in self.check_report.levels if i == self.level]
        return ("Calibrated at %s. Readings at the other levels get the same correction and keep their own small "
                "level difference." % (lv[0] if lv else "level %d" % self.level))

    # -- P6 -----------------------------------------------------------------------------------
    def plan_write(self) -> WritePlan:
        """What P6 writes; WriteRefused for a health check, while a restore failure stands, without a fit or a
        written frequency, or when the body failed its rules."""
        if self.health:
            raise WriteRefused("a health check never writes (no known value was used)")
        if self.restore_failures:
            raise WriteRefused("the meter's settings were not restored: " + "; ".join(self.restore_failures))
        if self.write_sent:
            raise WriteRefused("a write of this session was already sent: its result decides what follows (\"Check "
                               "the calibration area again\"); nothing is written a second time")
        fr = self.fit_result
        if fr is None:
            raise WriteRefused("no fit")
        if fr.error:
            raise WriteRefused(fr.error)
        if not fr.written or fr.body is None:
            raise WriteRefused("no frequency is corrected: nothing to write")
        dropped = self.check_report.dropped_sections if self.check_report else []
        return WritePlan(fr.body, list(fr.written), list(dropped), list(fr.frequency_lines))

    def write(self, confirm: str, progress=None) -> WriteReport:
        """P6 steps 1, 3, 4 in one job inside `dev.ocal_session()`. confirm must be "OK" (the typed confirmation of
        step 2, collected by the page before the job): otherwise nothing is sent."""
        say = progress or (lambda f, t: None)
        if confirm != CONFIRM_WORD:
            return WriteReport("refused", "not confirmed, nothing was sent")
        try:
            plan = self.plan_write()
        except WriteRefused as e:
            return WriteReport("refused", str(e))
        dev, body = self.dev, plan.body
        folder = self._ensure_dir()
        with dev.ocal_session():
            say(0.05, "settings backup")
            path = dev.backup(self.folders.backups)
            self._settings_backup = str(path)
            self.backups.append(str(path))
            self._copies_before = _crcs(path)
            info_before = dev.ocal_info()
            self.ocal_before = {"flags": info_before.flags, "slot": info_before.active_slot,
                                "sequence": info_before.active_sequence}
            _oi, sections = dev.ocal_active_sections()
            self._gain_before = sections.get(lc.SEC_GAIN)
            (folder / "body.bin").write_bytes(body)
            if self._gain_before is not None:
                (folder / "gain-before.bin").write_bytes(self._gain_before)
            self._body_sent = body

            def sending():                  # right before the first chunk: from here the end is decided by OCAL_INFO
                self.write_sent = True
                self._mark("writing")
            say(0.3, "writing the calibration area")
            try:
                res = dev.ocal_write(body, CONFIRM_WORD, before_send=sending)
            except (lc.OcalValidationError, SafetyRefused) as e:
                return self._report(WriteReport("refused", "refused before anything was sent: %s" % e))
            except (Cancelled, StatusError, DeviceError, AnswerTimeout, PortLost, OSError) as e:
                if not self.write_sent:
                    return self._report(WriteReport("refused", "nothing was sent: the step before the write (the "
                                                    "backup of the calibration area) ended with: %s" % (
                                                        "cancelled" if isinstance(e, Cancelled) else e)))
                return self._report(self._after_error(e))
            say(0.7, "read-back")
            return self._report(self._readback_or_stop(res))

    def _retake_expected(self, body: bytes) -> bool:
        """OF_RETAKE after the write: set, except when the GAIN sent is byte-identical to the GAIN of the record
        active before (the firmware then copies its short / open CRC, OWN_CAL_DESIGN 2.5): then as before."""
        new_gain = lc.parse_body(body).get(lc.SEC_GAIN)
        if self._gain_before is not None and new_gain == self._gain_before:
            return bool(self.ocal_before["flags"] >> lc.OF_RETAKE & 1)
        return True

    def _readback_or_stop(self, res) -> WriteReport:
        """_readback; a request or file error during it stops the write page (the record may be committed): only
        "Check the calibration area again" follows, nothing is written a second time."""
        try:
            return self._readback(res)
        except (StatusError, DeviceError, AnswerTimeout, PortLost, OSError) as e:
            return WriteReport("stopped", "a record was committed (slot %d, sequence %d) but its read-back could not "
                               "be finished (%s): reconnect the meter if needed and press \"Check the calibration "
                               "area again\"; the backups are kept" % (res.slot, res.sequence, e), res,
                               self._settings_backup)

    def _readback(self, res) -> WriteReport:
        """P6 step 4. In a resumed session the settings copies are not compared: they may have changed since the
        write started (a short / open taken later), and a restore from the old backup would undo that. "Undo" is
        offered only in the session that sent the write and only while the active record is the write's."""
        body = self._body_sent
        expect = self._retake_expected(body)
        copies = [] if self.resumed else self._copies_before
        with self.dev.ocal_session():
            mism = readback(self.dev, body, res, copies, retake_expected=expect)
            oi = self.dev.ocal_info()
        self.ocal_after = {"flags": oi.flags, "slot": oi.active_slot, "sequence": oi.active_sequence}
        ours = (not self.resumed and oi.active and (oi.active_slot, oi.active_sequence) == (res.slot, res.sequence))
        if mism:
            if self.resumed:
                mism.append("settings copies not compared (resumed session: they may have changed since the write)")
            return WriteReport("mismatch", "the read-back differs: " + "; ".join(mism), res, self._settings_backup,
                               mism, any(m.startswith("settings copy") for m in mism), False, oi.flags, ours)
        self.retake_needed = oi.flag(lc.OF_RETAKE)
        self._mark("written" if self.retake_needed else "retaken")
        return WriteReport("written", "written to slot %d, sequence %d; read back identical" % (res.slot,
                                                                                               res.sequence),
                           res, self._settings_backup, [], False, self.retake_needed, oi.flags)

    def _after_error(self, err) -> WriteReport:
        """M4: OCAL_INFO decides against the one read before the write: slot and sequence changed: committed, the
        read-back runs; unchanged and no open transfer: nothing committed; an open transfer or no OCAL_INFO:
        stop. The write is never sent again by itself."""
        try:
            oi = self.dev.ocal_info()
        except (StatusError, DeviceError, AnswerTimeout, PortLost) as e:
            return WriteReport("stopped", "the write ended with an error (%s) and OCAL_INFO cannot be read (%s): "
                               "reconnect the meter and press \"Check the calibration area again\"; the backups "
                               "are kept" % (err, e))
        return self.decide_write(oi, err)

    def decide_write(self, oi, err=None) -> WriteReport:
        """The M4 decision on an OCAL_INFO read after a failed write (also after a reconnect: recheck_write)."""
        before = self.ocal_before
        why = " (%s)" % err if err is not None else ""
        if (oi.active_slot, oi.active_sequence) != (before["slot"], before["sequence"]) and oi.active:
            res = lc.OcalWriteResult(0, oi.active_slot, oi.active_sequence)
            rep = self._readback_or_stop(res)
            rep.text = "the write ended with an error%s, but a record was committed; %s" % (why, rep.text)
            return rep
        if oi.flag(lc.OF_XFER):
            return WriteReport("stopped", "the write ended with an error%s and the meter reports an open transfer "
                               "(flags: %s): nothing more is sent; the backups are kept"
                               % (why, ", ".join(lc.flag_names(oi.flags, lc.OCAL_INFO_FLAGS))), flags=oi.flags)
        self.step = "fitted"
        self.write_sent = False
        return WriteReport("nothing committed", "the write ended with an error%s; nothing was committed (active "
                           "slot %d, sequence %d as before). A new write needs a new confirmation."
                           % (why, oi.active_slot, oi.active_sequence), flags=oi.flags)

    def recheck_write(self, dev=None) -> WriteReport:
        """After a "stopped" write: OCAL_INFO read again (with the device of the reconnected meter when given) and
        decided by M4."""
        if dev is not None:
            if dev.info.uid != self.dev.info.uid:
                return WriteReport("stopped", "another meter is connected")
            self.dev = dev
        if self.ocal_before is None or self._body_sent is None:
            return WriteReport("refused", "no write was started")
        with self.dev.ocal_session():
            try:
                oi = self.dev.ocal_info()
            except (StatusError, DeviceError, AnswerTimeout, PortLost) as e:
                return self._report(WriteReport("stopped", "OCAL_INFO cannot be read (%s)" % e))
        return self._report(self.decide_write(oi))

    def _report(self, rep: WriteReport) -> WriteReport:
        self.write_report = rep
        folder = self._ensure_dir()
        doc = asdict(rep)
        doc["result"] = asdict(rep.result) if rep.result is not None else None
        _write_json(folder / "write.json", doc)
        self._save()
        return rep

    def rollback(self, confirm: str):
        """"Undo this write": OCAL_ROLLBACK mode 0 (the .ocal backup first, in the device method), only when the
        last write report allows it and OCAL_INFO still shows the record this session wrote as the active one."""
        rep = self.write_report
        if rep is None or not rep.undo_ok or rep.result is None:
            raise WriteRefused("the active record is not known to be the one this session wrote: use Meter settings "
                               "> Backup to roll back")
        with self.dev.ocal_session():
            oi = self.dev.ocal_info()
            if not oi.active or (oi.active_slot, oi.active_sequence) != (rep.result.slot, rep.result.sequence):
                raise WriteRefused("the active record is slot %d sequence %d, not the one written (slot %d sequence "
                                   "%d): nothing was revoked" % (oi.active_slot, oi.active_sequence,
                                                                 rep.result.slot, rep.result.sequence))
            res = self.dev.ocal_rollback(0, confirm)
        self._mark("rolled-back")
        return res

    def restore_settings(self, copy: str, confirm: str):
        """"Restore the settings copies": copy A or B of the step-1 backup, through the device's restore."""
        if not self._settings_backup:
            raise WriteRefused("no settings backup of this session")
        return self.dev.restore(Path(self._settings_backup), copy, confirm)

    # -- P7 -----------------------------------------------------------------------------------
    def retake(self, kind: str, confirm: str, progress=None) -> RetakeReport:
        """P7 for kind "short" / "open": the lead check, the session's own settings backup, CALIBRATE 0 / 11 (its own
        backup first, in the device method), both copies compared with the backup below offset 0x5A4. One job
        inside `dev.ocal_session()`."""
        say = progress or (lambda f, t: None)
        if kind not in ("short", "open"):
            raise ValueError("kind short or open")
        if confirm != CONFIRM_WORD:
            return RetakeReport(kind, False, "not confirmed, nothing was sent")
        dev = self.dev
        if not dev.info.has(lc.CAP_CAL_SWEEP):
            return RetakeReport(kind, False, "this firmware has no own short / open sweep (capability 25)")
        if self.retake_unknown:
            return RetakeReport(kind, False, "the end of an earlier sweep is not known: press \"Check the factory "
                                "table\" first")
        with dev.ocal_session():
            say(0.02, "lead check")
            lead = lead_check(dev, kind, sleep=self._sleep)
            if not lead.ok:
                return self._retake_done(RetakeReport(kind, False, lead.text, lead))
            say(0.1, "settings backup")
            path = dev.backup(self.folders.backups)
            self.backups.append(str(path))
            before = [c["data"] for c in lc.LC1020E.load_backup(path)["copies"]]
            sweep = True

            def on_event(ev):
                if ev.cmd == lc.EV_CALIBRATION:
                    step = ev.fields.get("step", 0)
                    say(0.15 + 0.75 * min(step, 3 * lc.CAL_POINTS) / (3 * lc.CAL_POINTS),
                        lc.cal_progress(ev.fields, sweep))
            dev.meter_event.connect(on_event, Qt.DirectConnection)
            try:
                say(0.15, "the meter takes the %s (up to 6 minutes)" % kind)
                try:
                    cal = dev.calibrate(0 if kind == "short" else 11, CONFIRM_WORD)
                except StatusError as e:
                    rec = getattr(e, "record", None)
                    return self._retake_done(RetakeReport(kind, False, "the meter's %s calibration failed: %s"
                                                          % (kind, rec.describe() if rec else e), lead, str(path)))
                except (DeviceError, AnswerTimeout, PortLost) as e:
                    # the meter may still run the sweep and save: no new start until the factory table is compared
                    self.retake_unknown[kind] = str(path)
                    return self._retake_done(RetakeReport(
                        kind, False, "the end of the %s sweep is not known (%s): wait until the meter shows its "
                        "measure screen, reconnect it if needed, then press \"Check the factory table\""
                        % (kind, e), lead, str(path)))
            finally:
                dev.meter_event.disconnect(on_event)
            say(0.92, "comparing the factory table")
            after = [dev.read_copy(0), dev.read_copy(1)]
        changes = factory_table_same(before, after)
        if changes:
            return self._retake_done(RetakeReport(kind, False, "the factory table changed: " + "; ".join(changes),
                                                  lead, str(path), cal, changes))
        ok = cal.cal_status == 2
        rep = RetakeReport(kind, ok, cal.describe() if not ok else "%s taken: %s" % (kind, cal.describe()), lead,
                           str(path), cal)
        if ok:
            self.retakes[kind] = self._now().isoformat(timespec="seconds")
            if kind == "short":
                self._mark("short-retaken")
        return self._retake_done(rep)

    def retake_check(self) -> list:
        """After a sweep whose end is not known: both settings copies compared with the backup made before it (the
        factory table below offset 0x5A4). Returns [(kind, RetakeReport)]; a kind whose table is unchanged leaves
        retake_unknown and may be taken again (its own backup first)."""
        out = []
        with self.dev.ocal_session():
            after = [self.dev.read_copy(0), self.dev.read_copy(1)]
        for kind, path in list(self.retake_unknown.items()):
            before = [c["data"] for c in lc.LC1020E.load_backup(Path(path))["copies"]]
            changes = factory_table_same(before, after)
            if changes:
                rep = RetakeReport(kind, False, "the factory table changed: " + "; ".join(changes), None, path, None,
                                   changes)
            else:
                del self.retake_unknown[kind]
                rep = RetakeReport(kind, False, "the factory table is unchanged; take the %s again" % kind, None, path)
            out.append((kind, self._retake_done(rep)))
        return out

    def retake_status(self) -> tuple:
        """After both kinds: (ok, text) from OCAL_INFO OF_RETAKE (it must be clear)."""
        with self.dev.ocal_session():
            oi = self.dev.ocal_info()
        self.ocal_after = {"flags": oi.flags, "slot": oi.active_slot, "sequence": oi.active_sequence}
        if oi.flag(lc.OF_RETAKE):
            self._save()
            return False, "the meter still asks for short and open (flags: %s)" % ", ".join(
                lc.flag_names(oi.flags, lc.OCAL_INFO_FLAGS))
        self.retake_needed = False
        self._mark("retaken")
        return True, "short and open taken; the meter no longer asks for them"

    def _retake_done(self, rep: RetakeReport) -> RetakeReport:
        folder = self._ensure_dir()
        path = folder / "retake.json"
        doc = {}
        if path.is_file():
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
        d = asdict(rep)
        d["cal"] = asdict(rep.cal) if rep.cal is not None else None
        doc.setdefault("attempts", []).append(dict(d, time=self._now().isoformat(timespec="seconds")))
        _write_json(path, doc)
        self._save()
        return rep

    # -- P8 -----------------------------------------------------------------------------------
    def after_check(self, prompt, progress=None, readings: int = 5) -> AfterCheck:
        """P8: the calibrated state of the run set (bias 0, speed and range 0 = auto of the plan, the plan's level),
        then per reference and frequency (60 .. 100000 Hz) LCR_SET frequency, 3 s, `readings` MEASURE answers at
        least 2 s apart each with a new result number, the median |Z| and theta; in `finally` the state found in
        P1 restored with the collector's restore steps. prompt(part, again, note) as in collect."""
        say = progress or (lambda f, t: None)
        if self.health:
            raise WriteRefused("a health check has no after-check")
        dev = self.dev
        restorer = self._restorer()
        plan = restorer.plan
        rows, cancelled, text = [], False, ""
        total = len(plan.resistors()) * len(CHECK_ORDER)
        with dev.ocal_session():
            try:
                with dev._cancellable():
                    dev.lcr_set(qc.SETTINGS["bias"], 0)
                    dev.lcr_set(qc.SETTINGS["speed"], plan.speed)
                    dev.lcr_set(qc.SETTINGS["range"], 0)
                    dev.lcr_set(qc.SETTINGS["level"], plan.level)
                    for part in plan.resistors():
                        t = self._clock()
                        prompt(part, False, "")
                        self.moves.append(round(self._clock() - t, 3))
                        for fi in CHECK_ORDER:
                            say(len(rows) / total, "%s, %s" % (part.label(), qcal_fit._hz_text(qc.FREQ_HZ[fi])))
                            rows.append(self._check_point(part, fi, readings))
            except Cancelled:
                cancelled, text = True, "cancelled"
                token = cancel_token()
                if token is not None:
                    token.clear()
            except (StatusError, DeviceError, AnswerTimeout, PortLost) as e:
                text = "stopped by a request error: %s" % e
            finally:
                token = cancel_token()
                if token is not None and token.requested:
                    token.clear()
                fails = restorer.restore()
        self.after = AfterCheck(rows, cancelled, fails, text)
        self.restore_failures = list(fails)             # kept: summary, "Restore again", and no write while they stand
        folder = self._ensure_dir()
        _write_json(folder / "check.json", asdict(self.after))
        if not cancelled and not text:
            self._mark("after-checked")
        else:
            self._save()
        return self.after

    def _check_point(self, part, fi, readings) -> CheckRowAfter:
        dev = self.dev
        dev.lcr_set(qc.SETTINGS["frequency"], fi)
        self._sleep(AFTER_SETTLE_S)
        got, last = [], None
        tries = 0
        while len(got) < readings and tries < readings * 4:
            dev._cancel_point()
            m = dev.measure()
            tries += 1
            if m.result != last:
                got.append(m)
                last = m.result
            if len(got) < readings:
                self._sleep(AFTER_GAP_S)
        zs = [float(m.z) for m in got]
        ths = [float(m.theta) for m in got]
        b = self.before.get((part.name, fi))
        before = (b[0] / part.value - 1.0) if b else None
        after = (statistics.median(zs) / part.value - 1.0) if zs else None
        spread = (min(zs), max(zs)) if zs else None
        worse = False
        if before is not None and after is not None and spread is not None:
            worse = abs(after) > abs(before) + (spread[1] - spread[0]) / part.value
        return CheckRowAfter(part.name, fi, qc.FREQ_HZ[fi], part.value, before, after,
                             statistics.median(ths) if ths else None, spread, len(zs),
                             bool(got) and got[-1].gain_applied, worse)

    # -- P9 -----------------------------------------------------------------------------------
    def summary_text(self) -> str:
        """P9 in words; written to summary.txt."""
        lines = ["LC1020E %s, calibration session %s" % (self.dev.info.uid_hex, self.dir.name if self.dir else "")]
        fr = self.fit_result
        if self.health:
            lines.append(qcal_fit.HealthReport.SENTENCE)
            if fr is not None:
                lines += ["", fr.report_text]
        elif fr is not None:
            lines.append("Corrected frequencies: %s" % (", ".join(qcal_fit._hz_text(h) for h in fr.written)
                                                        or "none"))
            lines += fr.vendor_lines
            if fr.level_note:
                lines.append(fr.level_note)
        if self.write_report is not None:
            lines.append("Write: %s" % self.write_report.text)
        for kind, t in sorted(self.retakes.items()):
            lines.append("%s taken again at %s" % (kind.capitalize(), t))
        if self.after is not None:
            lines.append("")
            lines.append("After-check (relative error of the median |Z|):")
            for r in self.after.rows:
                lines.append("  %s at %s: before %s, after %s%s" % (
                    r.part, qcal_fit._hz_text(r.hz), _pct(r.before), _pct(r.after),
                    "  <- look at this" if r.worse else ""))
        if self.restore_failures:
            lines.append("")
            lines.append("NOT RESTORED (set these on the meter by hand, or press \"Restore again\"): "
                         + "; ".join(self.restore_failures))
        lines.append("")
        lines.append("Backups: " + (", ".join(self.backups) or "none"))
        lines.append("Undo: Meter settings > Backup > roll back the own calibration area, or restore the .ocal file.")
        text = "\n".join(lines) + "\n"
        if self.dir is not None:
            (self.dir / "summary.txt").write_text(text, encoding="utf-8")
            self._mark("finished")
        return text

    # -- resume -------------------------------------------------------------------------------
    @classmethod
    def resume(cls, dev, folders: SessionFolders, now=datetime.now, sleep=time.sleep,
               clock=time.monotonic) -> "QuickCalSession | None":
        """The newest session of this meter at step "writing" (a write whose end is not known: P6 decides it by
        OCAL_INFO), "written" or "short-retaken" (P7), rebuilt from its session.json; None when the newest session
        is at another step or there is none."""
        for d in folders.sessions(dev.info.uid_hex):
            try:
                with open(d / "session.json", encoding="utf-8") as f:
                    doc = json.load(f)
                if doc.get("format") != SESSION_FORMAT or doc.get("uid") != dev.info.uid_hex:
                    continue
                step = doc.get("step")
                if step not in RESUME_STEPS:
                    return None
                profile = rp.profile_from_dict(doc["profile"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            s = cls(dev, profile, folders, now=now, sleep=sleep, clock=clock)
            s.dir, s.step, s.level = d, step, doc.get("level")
            s.found, s.lbits, s.bbits = doc.get("found"), doc.get("lbits", []), doc.get("bbits", [])
            s.backups, s.times, s.moves = list(doc.get("backups", [])), dict(doc.get("times", {})), \
                list(doc.get("moves", []))
            s.written, s.retake_needed = list(doc.get("written", [])), bool(doc.get("retake_needed", True))
            s.ocal_before, s.ocal_after = doc.get("ocal_before"), doc.get("ocal_after")
            s.before = {(p, int(fi)): (z, th) for p, fi, z, th in doc.get("before", [])}
            s._copies_before = list(doc.get("copies_before", []))
            s._settings_backup = doc.get("settings_backup", "")
            s.write_sent = bool(doc.get("write_sent", step == "writing"))
            s.retake_unknown = dict(doc.get("retake_unknown", {}))
            s.resumed = True
            if (d / "body.bin").is_file():
                s._body_sent = (d / "body.bin").read_bytes()
            if (d / "gain-before.bin").is_file():
                s._gain_before = (d / "gain-before.bin").read_bytes()
            if step == "short-retaken":
                s.retakes["short"] = s.times.get("short-retaken", "")
            return s
        return None


def _pct(x) -> str:
    return "-" if x is None else "%+.3f %%" % (100.0 * x)
