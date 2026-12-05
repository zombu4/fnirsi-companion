"""The quick collector of the LC1020E calibration wizard (OWN_CAL_DESIGN revision 11, R11.1): per reference
resistor and frequency the autoranged cell and its c5 -1 / +1 neighbours at one level, no bridges, then short,
open, short; the result is the RUNFILE that core.qcal_fit (and LC1020E tools/ocal_fit.py, decision D14) reads.

Ported, not imported (WIZARD_DESIGN.md 3.1, 3.2): every unit marked "ocal_run.py 7b963a3 <name>" is the unit of
that name in LC1020E tools/ocal_run.py at commit 7b963a3 ("REF-RUN") with its body kept, so a reader can compare
them line by line. The textual changes that hold for every ported body:
  - `self.m.request(code, payload)` is `self._guarded(code, payload)`: REF-RUN reroutes `meter.request` to
    `_guarded`, the port calls it by its own name; the codes are the Companion's (`lc.OCAL_RAW` for `C['OCAL_RAW']`).
  - `lc1020e.OcalRaw.parse` is `lc.parse_ocal_raw`, `lc1020e.State.parse` is `lc.parse_state`; the Companion's
    OcalRaw names `sigma2_v` / `sigma2_i` what REF-LIB names `sig2_v` / `sig2_i`, and holds the ADC words as
    max1, min1, mid1 / max2, min2, mid2 where REF-LIB has the tuples adc1 / adc2 (same bytes, same order).
  - `lc1020e.MeterError` is the Companion's request errors (DeviceError, StatusError, AnswerTimeout, PortLost).
  - `self.clock.now()` / `self.clock.sleep()` and `self.log.write()` work on the callables the Collector is given
    (small adapters below), as REF-RUN's clock and log objects.
The changes of WIZARD_DESIGN 3.2, each at its place and marked "change n":
  1 transport: `dev.call` is replaced, while a public method of the collector runs, by a gate that applies the
    whitelist (every thread) and the keep-alive check (the collector's thread); `_guarded` turns a StatusError into
    (status, data); the original `call` is put back afterwards.
  2 records: OcalRaw.klass / ref_i / tamp of the fixed Companion parser; `cell_of` only, never `OcalRaw.cell`.
  3 cancel: `run()` opens `dev._cancellable()` inside its inner try; Cancelled sets the abort "cancelled", the
    accepted request is cleared (CancelToken.clear) and the restore runs outside the phase.
  4 prompt: `prompt(part, again)` blocks until the user continues (the UI's PromptBridge).
  5 part check: at each resistor's first point, at `check_fi`, the displayed |Z| within `check_tol` of the value.
  6 before readings: the MEASURE after each autoranged reading kept in `before[(part, fi)]`.
  7 progress: `progress(done / total, text)` after every judged record.
  8 check(): the one-meter-per-folder rule on the session folder.
  9 Plan and RUNFILE: REF-RUN's keys kept; per-part uncertainty and where.
Health mode (decision D7, WIZARD_DESIGN 5.1): parts without values; no part check, no parse_run at the end, a
RUNFILE without "resistors" (so neither fit_run nor REF-FIT can take it) and with "parts".
Left out of REF-RUN: `_bridge` (the quick plan has bridges False) and the sweep collector (REF-RUN 997 onwards).
"""

from __future__ import annotations

import math
import os
import re
import struct
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from ..devices import lc1020e as lc
from ..devices.base import (AnswerTimeout, Cancelled, DeviceError, PortLost, StatusError,
                            cancel_token)
from . import qcal_fit

FREQ_HZ = (100, 120, 1000, 10000, 100000, 60)      # LCR_SET frequency index = ocal_fit fi (ctl.s 2269-2280)
ALLOWED = frozenset((lc.INFO, lc.STATE, lc.LCR_TABLES, lc.LCR_SET, lc.MEASURE, lc.OCAL_INFO,
                     lc.OCAL_READ, lc.OCAL_LOCK, lc.OCAL_RAW, lc.OCAL_LEVEL, lc.CAL_READ))
RELEASE = b'\xff\xff\xff'
OVL_Z = 0x501502F9          # |Z| 1e10 as float32 bits: the overload / no-reading set (meas.s meas_pub_ovl)
MEAS_LOCK = 0x04            # MEASURE byte 65 bit 2: OCAL_LOCK holds the codes (ocal.s ocal_meas_flags)
S_BUSY = 4
MASK32 = 0xFFFFFFFF
FLOOR = 1.0 / 12.0          # variance of a 1-count quantiser (meas.s 1281)
AMP_SAT = 2047.5            # peak amplitude that reaches code 0 / 4095 around the midpoint 2048
SETTINGS = {'frequency': 2, 'level': 3, 'bias': 4, 'range': 5, 'speed': 6}
REQUEST_ERRORS = (DeviceError, StatusError, AnswerTimeout, PortLost)


class Refused(Exception):
    """ocal_run.py 7b963a3 Refused. check(): the run is not started and nothing was changed."""


class Aborted(Exception):
    """ocal_run.py 7b963a3 Aborted. The run stopped before its end (the restore has run)."""


class NotAllowed(RuntimeError):
    """ocal_run.py 7b963a3 NotAllowed. A command outside the collector's whitelist; raised before anything is
    sent."""


# ---------------------------------------------------------------------------------------------
# small helpers (each testable alone)
# ---------------------------------------------------------------------------------------------

def f32bits(x):
    """ocal_run.py 7b963a3 f32bits. float32 bits of x (x a float that came from a float32)."""
    return struct.unpack('<I', struct.pack('<f', x))[0]


def after(w, ref):
    """ocal_run.py 7b963a3 after. True when the u32 window number w lies after ref: (w - ref) mod 2^32 in
    1..0x7FFFFFFF."""
    return 1 <= ((w - ref) & MASK32) <= 0x7FFFFFFF


def sigma2(s2, n):
    """ocal_run.py 7b963a3 sigma2. RUNFILE noise variance of one quadrature component of the window's amplitude
    from OCAL_RAW's per-sample residual variance s2 of the last acquisition and the window's N:
    max(s2, 1/12) / (64 N)."""
    return max(s2, FLOOR) / (64.0 * n)


def cell_of(rec):
    """ocal_run.py 7b963a3 cell_of. (c8, c6, c5) of a record."""
    return (rec.c8, rec.c6, rec.c5)


def neighbours(cell):
    """ocal_run.py 7b963a3 neighbours. The single-code neighbours of (c8, c6, c5) in the order c8 -1, +1,
    c5 -1, +1, -2, +2, c6 -1, +1, -2, +2; codes outside c8 0..3, c5 / c6 0..7 left out."""
    c8, c6, c5 = cell
    out = []
    for d8, d6, d5 in ((-1, 0, 0), (1, 0, 0), (0, 0, -1), (0, 0, 1), (0, 0, -2), (0, 0, 2),
                       (0, -1, 0), (0, 1, 0), (0, -2, 0), (0, 2, 0)):
        n = (c8 + d8, c6 + d6, c5 + d5)
        if 0 <= n[0] <= 3 and 0 <= n[1] <= 7 and 0 <= n[2] <= 7:
            out.append(n)
    return out


def predict(auto, cell):
    """ocal_run.py 7b963a3 predict. (A_V, A_I) at cell for the part of the autoranged record auto, by the
    nominal code ratios of K (x 2 per c5 / c6 code, x 10 per c8 code: tables 0x0802AEE4 / 0x0802AEEC)."""
    c8, c6, c5 = cell
    return (auto.a_v * 2.0 ** (c5 - auto.c5),
            auto.a_i * 2.0 ** (c6 - auto.c6) * 10.0 ** (c8 - auto.c8))


def skip_reason(pred, keep_min, margin):
    """ocal_run.py 7b963a3 skip_reason. Text when the predicted amplitudes rule a locked cell out by more than
    `margin` (below keep_min / margin, or above the saturation amplitude x margin), else None."""
    out = []
    for name, a in zip(('A_V', 'A_I'), pred):
        if a < keep_min / margin:
            out.append('%s %.0f below %.0f' % (name, a, keep_min / margin))
        elif a > AMP_SAT * margin:
            out.append('%s %.0f saturates (above %.0f)' % (name, a, AMP_SAT * margin))
    return 'skipped by rule: predicted ' + ', '.join(out) if out else None


def terminal_cell(auto_cell, kept):
    """ocal_run.py 7b963a3 terminal_cell. The cell a terminal part is locked at: the autoranged one when the
    resistors kept it, else the kept cell with the least (|dc8|, |dc5| + |dc6|, |dc5|, c8, c6, c5); None when
    kept is empty."""
    if not kept:
        return None
    if auto_cell in kept:
        return auto_cell
    a8, a6, a5 = auto_cell
    return min(kept, key=lambda c: (abs(c[0] - a8), abs(c[2] - a5) + abs(c[1] - a6), abs(c[2] - a5),
                                    c[0], c[1], c[2]))


def judge(rec, rule, fi, level_bits, bias_bits, codes=None, zero_ok=False, keep_min=300.0):
    """ocal_run.py 7b963a3 judge. 'kept' or 'rejected: ...' for a record. rule: 'auto' (resistor autoranged),
    'auto-terminal', 'neighbour', 'bridge', 'terminal' (locked short / open). codes: the locked cell (c8, c6, c5)
    or None (autoranged). zero_ok: Z_nom 0 allowed (the short). (rec.sig2_v / sig2_i of REF-LIB are
    rec.sigma2_v / sigma2_i here; rec.klass is bit 0 of byte 22, change 2.)"""
    why = []
    if rec.frequency != FREQ_HZ[fi]:
        why.append('frequency %d' % rec.frequency)
    if f32bits(rec.level) != level_bits:
        why.append('level %r' % rec.level)
    if f32bits(rec.bias) != bias_bits:
        why.append('bias %r' % rec.bias)
    if codes is not None and cell_of(rec) != tuple(codes):
        why.append('codes %r' % (cell_of(rec),))
    if rec.n < 3:
        why.append('N %d' % rec.n)
    vals = (rec.z_re, rec.z_im, rec.a_v, rec.a_i, rec.sigma2_v, rec.sigma2_i)
    if not all(math.isfinite(v) for v in vals):
        why.append('a value is not finite')
    else:
        if not (rec.a_v > 0 and rec.a_i > 0):
            why.append('amplitude 0')
        if not zero_ok and rec.z_re == 0 and rec.z_im == 0:
            why.append('Z_nom 0')
    if rec.flags:
        why.append('flags %d' % rec.flags)
    if rule in ('auto', 'neighbour', 'bridge') and rec.klass != 1:
        why.append('class %d' % rec.klass)
    if rule in ('neighbour', 'bridge') and math.isfinite(rec.a_v) and math.isfinite(rec.a_i) \
            and (rec.a_v < keep_min or rec.a_i < keep_min):
        why.append('A_V %.1f / A_I %.1f below %g' % (rec.a_v, rec.a_i, keep_min))
    return 'rejected: ' + '; '.join(why) if why else 'kept'


def entry(rec, fi, li, part, auto, bridge=False):
    """ocal_run.py 7b963a3 entry. The RUNFILE window of a kept record (field mapping)."""
    d = {'fi': fi, 'level': li, 'c5': rec.c5, 'c6': rec.c6, 'c8': rec.c8,
         'znom_re': rec.z_re, 'znom_im': rec.z_im, 'a_v': rec.a_v, 'a_i': rec.a_i,
         'sigma2_v': sigma2(rec.sigma2_v, rec.n), 'sigma2_i': sigma2(rec.sigma2_i, rec.n),
         'autoranged': bool(auto), 'target': part.name, 'window': rec.window, 'n': rec.n, 'class': rec.klass}
    if part.kind != 'resistor':
        d['insertion'] = part.insertion
    if bridge:
        d['bridge'] = True
    return d


def _jf(x):
    """ocal_run.py 7b963a3 _jf."""
    return x if not isinstance(x, float) or math.isfinite(x) else None


def rec_fields(rec):
    """ocal_run.py 7b963a3 rec_fields. The decoded OcalRaw fields, JSON-safe (non-finite floats as None), under
    REF-LIB's names (change 2: sig2_v / sig2_i from sigma2_v / sigma2_i, adc1 / adc2 from the six ADC words)."""
    return {'window': rec.window, 'c5': rec.c5, 'c6': rec.c6, 'c8': rec.c8, 'lock': rec.lock,
            'frequency': rec.frequency, 'level': _jf(rec.level), 'bias': _jf(rec.bias), 'n': rec.n,
            'class': rec.klass, 'ref_i': rec.ref_i, 'flags': rec.flags, 'z_re': _jf(rec.z_re), 'z_im': _jf(rec.z_im),
            'a_v': _jf(rec.a_v), 'a_i': _jf(rec.a_i), 'sig2_v': _jf(rec.sigma2_v), 'sig2_i': _jf(rec.sigma2_i),
            'adc1': [rec.max1, rec.min1, rec.mid1], 'adc2': [rec.max2, rec.min2, rec.mid2], 'tamp': _jf(rec.tamp)}


# ---------------------------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------------------------

@dataclass
class Part:
    """ocal_run.py 7b963a3 Part, plus `where` (shown in the prompts, as REF-RUN make_ask shows --where) and a
    per-part relative 1-sigma `uncertainty` (change 9). kind 'resistor' (value ohm; None in health mode),
    'short' or 'open' (insertion 0 / 1)."""
    name: str
    kind: str
    value: float | None = None
    insertion: int = 0
    where: str = ""
    uncertainty: float = 0.001

    def label(self):
        if self.kind == 'resistor':
            if self.value is None:
                return self.name
            return '%s (%g ohm)' % (self.name, self.value)
        return '%s%s' % ('short bar' if self.kind == 'short' else 'open terminals',
                         ' (insertion %d)' % self.insertion if self.kind == 'short' else '')


def default_parts(resistors):
    """ocal_run.py 7b963a3 default_parts on Part objects: the resistors as given, then short (insertion 0),
    open, short (insertion 1)."""
    return (list(resistors) +
            [Part('short', 'short', insertion=0), Part('open', 'open'), Part('short', 'short', insertion=1)])


@dataclass
class Plan:
    """ocal_run.py 7b963a3 Plan with the quick values fixed (REF-RUN main --quick: one level, bridges False,
    neighbours 'c5') and the part check's values (change 5). Times in seconds of the collector's clock.
    health: the parts are of unknown value (decision D7)."""
    parts: list
    level: int
    fis: tuple = (0, 1, 2, 3, 4, 5)
    speed: int = 0
    n_terminal: int = 8
    keep_min: float = 300.0
    margin: float = 1.4
    poll: float = 0.1
    every_measure: int = 5
    t_auto: float = 10.0
    t_cell: float = 3.0
    t_term: float = 3.0
    max_term: int = 16
    keepalive: float = 5.0
    set_tries: int = 3
    set_wait: float = 0.5
    check_tol: float = 0.02
    check_tries: int = 3
    check_fi: int = 2
    health: bool = False
    bridges: bool = field(default=False, init=False)
    neighbours: str = field(default='c5', init=False)

    def __post_init__(self):
        self.parts, self.fis = list(self.parts), tuple(self.fis)
        res = [p for p in self.parts if p.kind == 'resistor']
        names = [p.name for p in res]
        if not res or len(set(names)) != len(names) or any(n in ('short', 'open') or not n for n in names):
            raise ValueError('at least one resistor, names unique, not empty, not short / open')
        if self.health:
            if any(p.value is not None for p in res):
                raise ValueError('a health check takes parts without values')
        else:
            if not all(isinstance(p.value, (int, float)) and math.isfinite(p.value) and p.value > 0 for p in res):
                raise ValueError('resistor values finite > 0')
            if not all(isinstance(p.uncertainty, (int, float)) and math.isfinite(p.uncertainty)
                       and p.uncertainty > 0 for p in res):
                raise ValueError('uncertainty finite > 0')
        if any(p.kind not in ('resistor', 'short', 'open') for p in self.parts):
            raise ValueError('part kinds resistor / short / open')
        if any(p.kind != 'resistor' and (p.name != p.kind or p.insertion not in (0, 1)) for p in self.parts):
            raise ValueError('a short / open part is named short / open, insertion 0 or 1')
        if not self.fis or not set(self.fis) <= set(range(6)) or self.level not in (0, 1, 2):
            raise ValueError('fi 0..5, levels 0..2')
        if self.speed not in (0, 1, 2):
            raise ValueError('speed 0..2')
        if self.check_fi not in range(6) or not 0 < self.check_tol < 1 or self.check_tries < 0:
            raise ValueError('check_fi 0..5, check_tol in (0, 1), check_tries >= 0')

    @property
    def levels(self):
        return (self.level,)

    @property
    def uncertainty(self):
        """The largest per-part value: REF-RUN's single plan key, informative (change 9)."""
        vals = [p.uncertainty for p in self.resistors() if p.value is not None]
        return max(vals) if vals else None

    def resistors(self):
        return [p for p in self.parts if p.kind == 'resistor']

    def terminals(self):
        return [p for p in self.parts if p.kind != 'resistor']

    def as_dict(self):
        """REF-RUN Plan.as_dict's keys (vars without parts, plus fis, levels, parts) with change 9: levels =
        [level], uncertainty = the largest per-part value, bridges False, neighbours 'c5'; new keys check_tol,
        check_tries, check_fi, health, and per part where and uncertainty."""
        d = {'fis': list(self.fis), 'levels': list(self.levels), 'speed': self.speed,
             'uncertainty': self.uncertainty, 'bridges': self.bridges, 'neighbours': self.neighbours,
             'n_terminal': self.n_terminal, 'keep_min': self.keep_min, 'margin': self.margin, 'poll': self.poll,
             'every_measure': self.every_measure, 't_auto': self.t_auto, 't_cell': self.t_cell,
             't_term': self.t_term, 'max_term': self.max_term, 'keepalive': self.keepalive,
             'set_tries': self.set_tries, 'set_wait': self.set_wait, 'check_tol': self.check_tol,
             'check_tries': self.check_tries, 'check_fi': self.check_fi, 'health': self.health}
        d['parts'] = [{'name': p.name, 'kind': p.kind, 'value': p.value, 'insertion': p.insertion,
                       'where': p.where, 'uncertainty': p.uncertainty} for p in self.parts]
        return d


# ---------------------------------------------------------------------------------------------
# adapters (REF-RUN's clock and log objects on plain callables)
# ---------------------------------------------------------------------------------------------

class _Clock:
    def __init__(self, now, sleep):
        self.now, self.sleep = now, sleep


class _Log:
    def __init__(self, write):
        self.write = write


# ---------------------------------------------------------------------------------------------
# the collector
# ---------------------------------------------------------------------------------------------

class Collector:
    """ocal_run.py 7b963a3 Collector, quick path. dev: the LC1020E; plan: Plan; prompt(part, again): blocks until
    the part is in the terminals (may raise Cancelled); log(dict): one raw-log line; progress(fraction, text) or
    None; clock() / sleep(s): monotonic seconds; unix_time and note: the RUNFILE's META.

    After a run: `before[(part, fi)]` = (displayed |Z|, theta in degrees) of the MEASURE right after the
    autoranged reading (change 6); `restore_failures` the restore steps that failed; `check_note` the part check's
    last message (change 5), for the prompt to show."""

    def __init__(self, dev, plan, prompt, log, progress=None, clock=time.monotonic, sleep=time.sleep,
                 unix_time=0, note=''):
        self.m, self.plan, self.prompt = dev, plan, prompt
        self.clock = _Clock(clock, sleep)
        self.log = _Log(log)
        self.progress = progress
        self.note, self.unix_time = note, unix_time
        self._orig_call = None
        self._gate_depth = 0
        self._thread = None
        self.locked = False
        self.restoring = False
        self.t_keep = None
        self.last_hex = None
        self.found = None
        self.info = None
        self.uid = None
        self.ctx = {}
        self.windows = []
        self.autos = {}                          # (name, fi, li) -> autoranged OcalRaw
        self.kept = {}                           # (name, fi) -> set of kept cells (normal pass)
        self.kept_lv = {}                        # (name, fi, li) -> set of kept cells
        self.kept_all = {}                       # fi -> set of kept resistor cells
        self.points = []
        self.dropped_fi = set()
        self.short_points = []
        self.terminal_cells = []
        self.skipped = []
        self.abort = None
        self.restore_failures = []
        self.backups = []
        self.before = {}
        self.check_note = ''
        self._last_measure = b''
        self._done = 0
        self._total = len(plan.resistors()) * len(plan.fis) * 3 + len(plan.terminals()) * len(plan.fis)

    # -- transport (change 1) -------------------------------------------------------------------
    @contextmanager
    def _gate(self):
        """While the block runs, `dev.call` is the whitelist gate (an instance attribute that shadows the class
        method, so every device method passes it); the call it replaced is put back afterwards. Nested blocks
        (run calls restore) install once."""
        if self._gate_depth == 0:
            prev = self.m.__dict__.get('call')
            self._orig_call = self.m.call
            self._thread = threading.get_ident()
            self.m.call = self._gated_call
        else:
            prev = None
        self._gate_depth += 1
        try:
            yield
        finally:
            self._gate_depth -= 1
            if self._gate_depth == 0:
                if prev is None:
                    del self.m.call
                else:
                    self.m.call = prev
                self._orig_call = None

    def _gated_call(self, cmd, payload=b'', *, allow_dangerous=False):
        """Device.call behind REF-RUN's checks: a code outside ALLOWED raises NotAllowed before anything is sent
        (allow_dangerous is ignored: no dangerous code is in ALLOWED); on the collector's thread the keep-alive
        check of REF-RUN `_guarded` and the renewal of t_keep."""
        if cmd not in ALLOWED:
            raise NotAllowed('command 0x%02X is not one the collector sends' % cmd)
        if threading.get_ident() == self._thread:
            now = self.clock.now()
            if self.locked and not self.restoring and self.t_keep is not None and \
                    now - self.t_keep > self.plan.keepalive:
                raise Aborted('keep-alive: %.2f s since the last OCAL_LOCK / OCAL_RAW while locked (limit %g s)'
                              % (now - self.t_keep, self.plan.keepalive))
            if cmd in (lc.OCAL_LOCK, lc.OCAL_RAW, lc.OCAL_LEVEL):     # each renews the lock timeout
                self.t_keep = now
        return self._orig_call(cmd, payload)

    def _guarded(self, cmd, payload=b''):
        """ocal_run.py 7b963a3 _guarded as seen by the bodies: (status, data); the checks are in the gate."""
        try:
            return 0, self.m.call(cmd, payload)
        except StatusError as e:
            return e.status, e.data

    def _log(self, **d):
        """ocal_run.py 7b963a3 _log."""
        d['t'] = round(self.clock.now(), 4)
        d.update(self.ctx)
        self.log.write(d)

    def _rec(self, cmd, d):
        """ocal_run.py 7b963a3 _rec."""
        rec = lc.parse_ocal_raw(d)
        hx = bytes(d[:64]).hex()
        if hx != self.last_hex:
            self._log(cmd=cmd, lockstate=self.locked, hex=hx, **{'rec': rec_fields(rec)})
            self.last_hex = hx
        return rec, hx

    def _raw(self):
        """ocal_run.py 7b963a3 _raw."""
        st, d = self._guarded(lc.OCAL_RAW)
        if st:
            raise Aborted('OCAL_RAW: status %d' % st)
        return self._rec('OCAL_RAW', d)

    def _measure(self):
        """ocal_run.py 7b963a3 _measure. One MEASURE: (result number, |Z| bits); aborts when byte 65 bit 2
        disagrees with the lock the collector holds. The record is kept for change 6."""
        st, d = self._guarded(lc.MEASURE)
        if st:
            raise Aborted('MEASURE: status %d' % st)
        if len(d) < 66:
            raise Aborted('MEASURE record of %d bytes, 66 expected (capability bit 26)' % len(d))
        res, zb, oc = struct.unpack_from('<I', d, 0)[0], struct.unpack_from('<I', d, 41)[0], d[65]
        self._log(cmd='MEASURE', hex=bytes(d).hex(), result=res, z_bits=zb, ocal=oc)
        self._last_measure = bytes(d)
        if bool(oc & MEAS_LOCK) != self.locked:
            raise Aborted('lock lost (MEASURE byte 65 bit 2 clear while locked)' if self.locked else
                          'a lock the collector did not set (MEASURE byte 65 bit 2 set while released)')
        return res, zb

    def _lock(self, cell):
        """ocal_run.py 7b963a3 _lock."""
        self._measure()                          # the live lock bit before every OCAL_LOCK
        c8, c6, c5 = cell
        st, d = self._guarded(lc.OCAL_LOCK, bytes((c5, c6, c8)))
        if st:
            raise Aborted('OCAL_LOCK c5 %d c6 %d c8 %d: status %d (%s)'
                          % (c5, c6, c8, st, lc.STATUS_NAME.get(st, '?')))
        self.locked = True
        return self._rec('OCAL_LOCK', d)[0]

    def _release(self, check=True):
        """ocal_run.py 7b963a3 _release."""
        if check and self.locked:
            self._measure()
        st, d = self._guarded(lc.OCAL_LOCK, RELEASE)
        if st:
            raise Aborted('OCAL_LOCK release: status %d' % st)
        self.locked = False
        return self._rec('OCAL_LOCK', d)[0]

    def _set(self, name, index):
        """ocal_run.py 7b963a3 _set."""
        st, d = self._guarded(lc.LCR_SET, bytes((SETTINGS[name], index)))
        self._log(cmd='LCR_SET', setting=name, index=index, status=st)
        if st:
            raise Aborted('LCR_SET %s %d: status %d (%s)' % (name, index, st, lc.STATUS_NAME.get(st, '?')))

    def _set_retry(self, name, index):
        """ocal_run.py 7b963a3 _set_retry. LCR_SET for the restore: status 4 (a key held) retried, at most
        plan.set_tries times."""
        for k in range(self.plan.set_tries):
            st, d = self._guarded(lc.LCR_SET, bytes((SETTINGS[name], index)))
            self._log(cmd='LCR_SET', setting=name, index=index, status=st, attempt=k + 1)
            if st == 0:
                return
            if st != S_BUSY:
                raise Aborted('status %d (%s)' % (st, lc.STATUS_NAME.get(st, '?')))
            self.clock.sleep(self.plan.set_wait)
        raise Aborted('status 4 (busy) %d times' % self.plan.set_tries)

    def _state(self):
        """ocal_run.py 7b963a3 _state."""
        st, d = self._guarded(lc.STATE)
        if st:
            raise Aborted('STATE: status %d' % st)
        s = lc.parse_state(d)
        self._log(cmd='STATE', hex=bytes(d[:32]).hex())
        return s

    def _tick(self, done, text):
        """Change 7: progress(done / total, text)."""
        self._done = min(max(done, self._done), self._total)
        if self.progress is not None:
            self.progress(self._done / self._total if self._total else 1.0, text)

    # -- check and backup -----------------------------------------------------------------------
    def check(self, session_dir):
        """ocal_run.py 7b963a3 check. The refusals before a run (nothing sent but reads). Returns (Info, State);
        raises Refused. Change 8: the one-meter-per-folder rule on `session_dir`."""
        with self._gate():
            return self._check(Path(session_dir))

    def _check(self, outdir):
        try:
            info = self.m.read_info()                # first: the direct-command times need the capability word
        except REQUEST_ERRORS as e:
            raise Refused('INFO: %s' % e)
        if info.protocol != 1:
            raise Refused('protocol version %d, 1 expected' % info.protocol)
        for bit, what in ((lc.CAP_OCAL, 'own calibration area'), (lc.CAP_DIRECT_SET, 'direct changes'),
                          (22, 'frequency index 5 (60 Hz)')):
            if not info.has(bit):
                raise Refused('capability bit %d (%s) clear: firmware %s' % (bit, what, info.firmware))
        try:
            st = self._state()
        except Aborted as e:
            raise Refused(str(e))
        if st.screen != 1:
            raise Refused('screen %d: the measure screen (1) is needed (OCAL_LOCK, PROTOCOL.md 5.7)' % st.screen)
        for flag in ('calibration running', 'power off requested', 'powered-off mode', 'hold'):
            if st.flag(flag):
                raise Refused('STATE flag "%s" is set' % flag)
        lists = {}
        try:
            for name, lid in (('frequency', 2), ('level', 3), ('bias', 4)):
                lists[name] = self.m.lcr_tables(lid).entries
        except REQUEST_ERRORS as e:
            raise Refused('LCR_TABLES: %s' % e)
        freqs = [v for v, _ in lists['frequency']]
        if tuple(freqs) != FREQ_HZ:
            raise Refused('frequency list %r, %r expected (ocal_fit fi order)' % (freqs, FREQ_HZ))
        lbits = [f32bits(v) for v, _ in lists['level']]
        bbits = [f32bits(v) for v, _ in lists['bias']]
        if max(self.plan.levels) >= len(lbits) or len(bbits) < 1 or bbits[0] != 0:
            raise Refused('level list %r / bias list %r do not hold the plan' % (lbits, bbits))
        found = {'screen': st.screen, 'func': st.func, 'circuit': st.circuit, 'range': st.range, 'speed': st.speed}
        try:
            found['frequency'] = freqs.index(st.frequency)
            found['level'] = lbits.index(f32bits(st.level))
            found['bias'] = bbits.index(f32bits(st.bias))
        except ValueError:
            raise Refused('frequency %d / level %r / bias %r found: not in the lists, could not be restored'
                          % (st.frequency, st.level, st.bias))
        if not (0 <= st.range <= 4 and 0 <= st.speed <= 2):
            raise Refused('range %d / speed %d found: outside the lists' % (st.range, st.speed))
        uid = info.uid.hex().upper()
        if outdir.is_dir():
            for name in sorted(os.listdir(outdir)):
                mm = re.match(r'LC1020E-([0-9A-Fa-f]+)-', name)
                if mm and mm.group(1).upper() != uid:
                    raise Refused('%s holds %s of another meter (UID %s); one directory per meter'
                                  % (outdir, name, mm.group(1)))
        try:
            oi = self.m.ocal_info()
        except REQUEST_ERRORS as e:
            raise Refused('OCAL_INFO: %s' % e)
        self._log(cmd='OCAL_INFO', flags=oi.flags, slot=oi.active_slot, sequence=oi.active_sequence,
                  present=oi.sections_present, gain_freqs=oi.gain_frequencies)
        self.info, self.uid = info, uid
        self.lbits, self.bbits = lbits, bbits
        self.found = found
        self._log(event='check', uid=uid, firmware=info.firmware, capabilities=info.capabilities, found=found)
        return info, st

    def backup(self, folder):
        """Both settings copies (dev.backup: the Companion's JSON settings backup) and both area slots
        (dev.ocal_backup: the .ocal file) into `<folder>/LC1020E-<UID>/`, before any LCR_SET or OCAL_LOCK (REF-RUN
        backup wrote its own .settings / .ocal files into OUTDIR; the Companion keeps its backups where every
        other page finds them). Returns the two paths."""
        if self.found is None:
            raise RuntimeError('check() first')
        with self._gate():
            out = [Path(self.m.backup(folder)), Path(self.m.ocal_backup(folder))]
        self.backups = [str(p) for p in out]
        self._log(event='backup', files=self.backups)
        return out

    # -- one point ------------------------------------------------------------------------------
    def _point(self, fi, li):
        """ocal_run.py 7b963a3 _point. Release, LCR_SET frequency and level; the window number after the answers
        (w_ref)."""
        if self.locked:
            self._release()
        self._set('frequency', fi)
        self._set('level', li)
        return self._raw()[0].window

    @staticmethod
    def _ref(w_ref, w_enter):
        """ocal_run.py 7b963a3 _ref. The reference of a point: w_ref, or w_enter + 1 when that lies later."""
        if w_enter is None:
            return w_ref
        e = (w_enter + 1) & MASK32
        return e if after(e, w_ref) else w_ref

    def _wait(self, ref, limit, ovl_base=None):
        """ocal_run.py 7b963a3 _wait, with the cancel point of change 3 before each poll. Poll OCAL_RAW until a
        record with after(window, ref): (rec, hex); (None, None) after `limit`; ('overload', None) when ovl_base
        is given and a MEASURE (every every_measure-th poll) shows the overload set with a result number after
        ovl_base."""
        t0 = self.clock.now()
        k = 0
        while True:
            self.m._cancel_point()
            rec, hx = self._raw()
            if after(rec.window, ref):
                if bool(rec.lock) != self.locked:
                    raise Aborted('lock lost (record %d has lock byte 0)' % rec.window if self.locked else
                                  'record %d has lock byte 1 while released' % rec.window)
                return rec, hx
            if self.clock.now() - t0 >= limit:
                return None, None
            k += 1
            if ovl_base is not None and k % self.plan.every_measure == 0:
                res, zb = self._measure()
                if zb == OVL_Z and after(res, ovl_base):
                    return 'overload', None
            self.clock.sleep(self.plan.poll)

    def _decide(self, verdict, rec=None, hx=None, **kw):
        """ocal_run.py 7b963a3 _decide."""
        d = dict(kw)
        if rec is not None:
            d['window'] = rec.window
            d['hex'] = hx
        self._log(verdict=verdict, **d)

    def _overload_rec(self, rec, cell):
        """ocal_run.py 7b963a3 _overload_rec. True for the firmware's overload record of a locked, saturating
        cell: N 0, flags bit 1, the locked cell."""
        return cell is not None and rec.n == 0 and bool(rec.flags & 2) and cell_of(rec) == tuple(cell)

    def _reading(self, ref, limit, rule, fi, li, part, codes=None, ovl_base=None):
        """ocal_run.py 7b963a3 _reading. One judged window after ref with the carry-over rule (window ref + 1 with
        flags != 0 skipped once); for 'auto' / 'auto-terminal' the pair rule of _confirmed. Returns (verdict,
        rec)."""
        retried = False
        while True:
            rec, hx = self._wait(ref, limit, ovl_base)
            if rec is None:
                self._decide('no window', limit=limit)
                return 'no window', None
            if rec == 'overload':
                self._decide('overload')
                return 'overload', None
            if self.locked and self._overload_rec(rec, codes):
                self._decide('overload', rec, hx)
                return 'overload', rec
            if not retried and rec.window == (ref + 1) & MASK32 and rec.flags:
                self._decide('skipped: flags %d in window ref + 1 (they may predate the change)' % rec.flags, rec, hx)
                retried = True
                ref = rec.window
                continue
            if rule in ('auto', 'auto-terminal'):
                rec, hx = self._confirmed(rec, hx, limit)
                if rec is None:
                    self._decide('no window', limit=limit)
                    return 'no window', None
            v = judge(rec, rule, fi, self.lbits[li], self.bbits[0], codes=codes, zero_ok=part.kind == 'short',
                      keep_min=self.plan.keep_min)
            self._decide(v, rec, hx)
            return v, rec

    def _confirmed(self, cand, hx, limit):
        """ocal_run.py 7b963a3 _confirmed. Revision 18a.5: a candidate counts only when the next record
        (window + 1) carries the same cell; then that later record is returned. (None, None) when `limit`
        (counted from the first candidate) runs out."""
        t0 = self.clock.now()
        while True:
            left = limit - (self.clock.now() - t0)
            if left <= 0:
                return None, None
            nxt, nhx = self._wait(cand.window, left)
            if nxt is None:
                return None, None
            if nxt.window == (cand.window + 1) & MASK32 and cell_of(nxt) == cell_of(cand):
                return nxt, nhx
            if nxt.window != (cand.window + 1) & MASK32:
                self._decide('skipped: window + 1 not read (window %d came next)' % nxt.window, cand, hx)
            else:
                self._decide('skipped: cell changed after it (to %r)' % (cell_of(nxt),), cand, hx)
            cand, hx = nxt, nhx

    def _expect_state(self, fi, li):
        """ocal_run.py 7b963a3 _expect_state. STATE after a point: a field the collector did not set, or a lost
        lock, aborts."""
        s = self._state()
        bad = []
        exp = {'screen': 1, 'func': self.found['func'], 'circuit': self.found['circuit'], 'range': 0,
               'speed': self.plan.speed, 'frequency': FREQ_HZ[fi]}
        for k, v in exp.items():
            if getattr(s, k) != v:
                bad.append('%s %r (expected %r)' % (k, getattr(s, k), v))
        if f32bits(s.level) != self.lbits[li]:
            bad.append('level %r' % s.level)
        if f32bits(s.bias) != self.bbits[0]:
            bad.append('bias %r' % s.bias)
        for flag in ('hold', 'calibration running', 'power off requested', 'powered-off mode'):
            if s.flag(flag):
                bad.append('flag "%s"' % flag)
        if bad:
            raise Aborted('changed outside the collector: ' + ', '.join(bad))

    def _ask(self, part, again=False):
        """ocal_run.py 7b963a3 _ask."""
        if self.locked:
            self._release()
        self.ctx = {'part': part.name, 'insertion': part.insertion}
        self._log(event='prompt', label=part.label(), again=again)
        self.prompt(part, again)
        self._log(event='entered')
        return self._raw()[0].window

    def _keep(self, rec, fi, li, part, auto=False, bridge=False):
        """ocal_run.py 7b963a3 _keep."""
        self.windows.append(entry(rec, fi, li, part, auto, bridge))
        if part.kind == 'resistor':
            c = cell_of(rec)
            if not bridge:
                self.kept.setdefault((part.name, fi), set()).add(c)
            self.kept_lv.setdefault((part.name, fi, li), set()).add(c)
            self.kept_all.setdefault(fi, set()).add(c)

    def _try_cell(self, cell, auto, fi, li, part, rule, pt):
        """ocal_run.py 7b963a3 _try_cell. A locked cell (neighbour): the skip rule, else lock and judge one
        window."""
        why = skip_reason(predict(auto, cell), self.plan.keep_min, self.plan.margin)
        self.ctx['step'], self.ctx['lock'] = rule, [cell[2], cell[1], cell[0]]
        if why:
            self._decide(why, cell=list(cell))
            self.skipped.append({'part': part.name, 'fi': fi, 'level': li, 'cell': list(cell), 'reason': why})
            pt['skipped'].append(list(cell))
            return
        w_l = self._lock(cell).window
        base, _ = self._measure()
        v, rec = self._reading(w_l, self.plan.t_cell, rule, fi, li, part, codes=cell, ovl_base=base)
        pt['tried'].append([list(cell), v])
        if v == 'kept':
            self._keep(rec, fi, li, part, bridge=rule == 'bridge')

    # -- the parts ------------------------------------------------------------------------------
    @staticmethod
    def _measure_values(d):
        """(|Z|, theta degrees) of a MEASURE record: f32 at bytes 41 and 45 (Companion parse_measure)."""
        z, th = struct.unpack_from('<ff', d, 41)
        return z, th

    def _part_check(self, part, w_enter):
        """Change 5 (not in REF-RUN's quick path): at check_fi, the displayed |Z| of the MEASURE after the
        confirmed autoranged reading within relative check_tol of the part's value; a miss asks again (each
        re-prompt gives a new w_enter), at most check_tries times, then Aborted. Returns the w_enter of the last
        prompt (the first point's _ref uses it)."""
        fi, li = self.plan.check_fi, self.plan.level
        tries = 0
        while True:
            self.ctx.update(fi=fi, level=li, step='check', lock=None)
            w_ref = self._point(fi, li)
            v, rec = self._reading(self._ref(w_ref, w_enter), self.plan.t_auto, 'auto', fi, li, part)
            self._measure()
            z, _th = self._measure_values(self._last_measure)
            ok = v == 'kept' and math.isfinite(z) and abs(z / part.value - 1.0) <= self.plan.check_tol
            self._log(event='part check', reading=v, z=_jf(z), value=part.value, ok=ok)
            if ok:
                self.check_note = ''
                self._expect_state(fi, li)
                return w_enter
            if v != 'kept':
                self.check_note = ('The meter gave no steady reading at %s (%s): is %s connected?'
                                   % (_hz(FREQ_HZ[fi]), v, part.label()))
            else:
                self.check_note = ('The meter reads %s, the profile says %s: is the right part connected?'
                                   % (_ohm(z), _ohm(part.value)))
            if tries >= self.plan.check_tries:
                raise Aborted('%s: the part check missed %d times (%s)' % (part.name, tries + 1, self.check_note))
            tries += 1
            w_enter = self._ask(part, again=True)

    def _resistor(self, part):
        """ocal_run.py 7b963a3 _resistor, with the part check (change 5), the before reading (change 6) and the
        progress (change 7)."""
        w_enter = self._ask(part)
        if not self.plan.health:
            w_enter = self._part_check(part, w_enter)
        for fi in self.plan.fis:
            for li in self.plan.levels:
                start = self._done
                self.ctx.update(fi=fi, level=li, step='auto', lock=None)
                w_ref = self._point(fi, li)
                ref = self._ref(w_ref, w_enter)
                w_enter = None
                v, rec = self._reading(ref, self.plan.t_auto, 'auto', fi, li, part)
                self._measure()
                pt = {'part': part.name, 'pass': 'normal', 'fi': fi, 'level': li, 'auto': v,
                      'cell': list(cell_of(rec)) if rec else None, 'tried': [], 'skipped': []}
                self.points.append(pt)
                self._tick(start + 1, '%s, %s: autoranged reading %s' % (part.label(), _hz(FREQ_HZ[fi]), v))
                if v != 'kept':
                    self.dropped_fi.add(fi)
                else:
                    self.before[(part.name, fi)] = self._measure_values(self._last_measure)
                    self.autos[(part.name, fi, li)] = rec
                    self._keep(rec, fi, li, part, auto=True)
                    for n in self._neighbours(cell_of(rec)):
                        self._try_cell(n, rec, fi, li, part, 'neighbour', pt)
                        self._tick(self._done + 1, '%s, %s: neighbour c5 %d' % (part.label(), _hz(FREQ_HZ[fi]), n[2]))
                    self._release()
                self._expect_state(fi, li)
                self._tick(start + 3, '%s, %s done' % (part.label(), _hz(FREQ_HZ[fi])))

    def _neighbours(self, cell):
        """ocal_run.py 7b963a3 _neighbours. The c5 -1 / +1 neighbours ('c5', the quick calibration, OWN_CAL_DESIGN
        R11.1 item 2); the plan's neighbours is always 'c5' here."""
        if self.plan.neighbours is True:
            return neighbours(cell)
        if self.plan.neighbours == 'c5':
            return [n for n in neighbours(cell) if n[:2] == tuple(cell[:2]) and abs(n[2] - cell[2]) == 1]
        return []

    def _terminal(self, part):
        """ocal_run.py 7b963a3 _terminal, with the progress (change 7)."""
        w_enter = self._ask(part)
        for fi in self.plan.fis:
            for li in self.plan.levels:
                self._tick(self._done, '%s, %s' % (part.label(), _hz(FREQ_HZ[fi])))
                if self._terminal_point(part, fi, li, w_enter):
                    w_enter = None
                self._tick(self._done + 1, '%s, %s done' % (part.label(), _hz(FREQ_HZ[fi])))

    def _terminal_point(self, part, fi, li, w_enter):
        """The body of REF-RUN _terminal's inner loop (moved into its own method so that the progress tick runs
        after every `continue` of the source; the statements are the source's). Returns True when the point used
        w_enter (the source sets w_enter = None there), False for a dropped frequency (the source keeps it)."""
        self.ctx.update(fi=fi, level=li, step='auto', lock=None)
        name = {'part': part.name, 'insertion': part.insertion, 'fi': fi, 'level': li}
        if fi in self.dropped_fi:
            self.short_points.append(dict(name, windows=0, reason='frequency dropped (a resistor point failed)'))
            return False
        w_ref = self._point(fi, li)
        ref = self._ref(w_ref, w_enter)
        v, rec = self._reading(ref, self.plan.t_auto, 'auto-terminal', fi, li, part)
        self._measure()
        if v != 'kept':
            self.short_points.append(dict(name, windows=0, reason='autoranged reading: ' + v))
            self._expect_state(fi, li)
            return True
        t = terminal_cell(cell_of(rec), self.kept_all.get(fi, set()))
        if t is None:
            self.short_points.append(dict(name, windows=0, reason='no kept resistor cell at this frequency'))
            self._expect_state(fi, li)
            return True
        self.terminal_cells.append(dict(name, auto=list(cell_of(rec)), cell=list(t)))
        self.ctx.update(step='terminal', lock=[t[2], t[1], t[0]])
        w_l = self._lock(t).window
        last, got, seen = w_l, 0, 0
        while got < self.plan.n_terminal and seen < self.plan.max_term:
            r, hx = self._wait(last, self.plan.t_term)
            if r is None:
                self._decide('no window', limit=self.plan.t_term)
                break
            seen += 1
            last = r.window
            if r.window == (w_l + 1) & MASK32 and r.flags:
                self._decide('skipped: flags %d in window ref + 1 (they may predate the lock)' % r.flags, r, hx)
                continue
            vt = judge(r, 'terminal', fi, self.lbits[li], self.bbits[0], codes=t,
                       zero_ok=part.kind == 'short', keep_min=self.plan.keep_min)
            self._decide(vt, r, hx)
            if vt == 'kept':
                got += 1
                self._keep(r, fi, li, part)
        if got < self.plan.n_terminal:
            self.short_points.append(dict(name, windows=got, reason='%d of %d windows' % (got, self.plan.n_terminal)))
        self._release()
        self._expect_state(fi, li)
        return True

    # -- run and restore ------------------------------------------------------------------------
    def _prepare(self):
        """ocal_run.py 7b963a3 _prepare."""
        self.ctx = {'step': 'prepare'}
        self._release(check=False)               # a lock left from an earlier run
        self._measure()                          # released now: bit 2 must be clear
        self._set('bias', 0)
        self._set('speed', self.plan.speed)
        self._set('range', 0)

    def run(self):
        """ocal_run.py 7b963a3 run. The whole run inside `dev.ocal_session()` (the port held); the restore runs in
        `finally`, outside the cancellable phase (change 3). Returns the RUNFILE dict (also after a restore
        failure, which is in self.restore_failures); raises Aborted when the run did not complete. Health mode:
        no parse_run (the RUNFILE has no resistor values)."""
        if self.found is None:
            raise RuntimeError('check() first')
        with self.m.ocal_session(), self._gate():
            try:
                try:
                    with self.m._cancellable():
                        self._prepare()
                        res = self.plan.resistors()
                        for p in res:
                            self.m._cancel_point()
                            self._resistor(p)
                        for p in self.plan.terminals():
                            self.m._cancel_point()
                            self._terminal(p)
                        self.ctx = {'step': 'end'}
                        uid = self.m.read_info().uid.hex().upper()
                        if uid != self.uid:
                            raise Aborted('INFO UID %s at the end, %s at the start' % (uid, self.uid))
                except Cancelled:
                    self.abort = 'cancelled'
                except (Aborted, NotAllowed) as e:
                    self.abort = str(e)
                except REQUEST_ERRORS as e:
                    self.abort = 'request error: %s' % e
            finally:
                token = cancel_token()
                if token is not None and token.requested:
                    token.clear()
                self.restore()
        if self.abort:
            self._log(event='aborted', reason=self.abort, restore_failures=self.restore_failures)
            raise Aborted(self.abort)
        run = self.runfile()
        if not self.plan.health:
            try:
                qcal_fit.parse_run(run)
            except ValueError as e:
                raise Aborted('RUNFILE refused by ocal_fit.parse_run: %s' % e)
        return run

    def restore(self):
        """ocal_run.py 7b963a3 restore. OCAL_LEVEL 0 (capability 28); release; LCR_SET frequency, level, bias,
        speed, range to the values found; STATE compared; MEASURE byte 65 bit 2 clear. Every step runs even when
        an earlier one failed; the failures go to self.restore_failures and are returned. Not cancellable: it
        opens no cancellable phase."""
        with self._gate():
            self._restore()
        return list(self.restore_failures)

    def _restore(self):
        self.restoring = True
        self.ctx = {'step': 'restore'}
        fails = []

        def step(what, fn):
            try:
                fn()
            except Exception as e:           # every restore step runs and reports
                fails.append('%s: %s' % (what, e))
        f = self.found

        def olevel_off():                    # the DAC test amplitude ends before the release
            st, d = self._guarded(lc.OCAL_LEVEL, struct.pack('<f', 0.0))
            if st:
                raise Aborted('status %d' % st)
        info = getattr(self, 'info', None)   # set by check(); restore runs only after it
        if info is not None and info.has(lc.CAP_OLEVEL):
            step('OCAL_LEVEL 0', olevel_off)

        def rel():
            st, d = self._guarded(lc.OCAL_LOCK, RELEASE)
            if st:
                raise Aborted('status %d' % st)
            self.locked = False
        step('release', rel)
        if getattr(self, 'bias_changed', False):  # R6.6 item 7: bias 0 first (0.6 V is refused under bias)
            step('LCR_SET bias 0', lambda: self._set_retry('bias', 0))
        for name in ('frequency', 'level', 'bias', 'speed', 'range'):
            step('LCR_SET ' + name, lambda n=name: self._set_retry(n, f[n]))

        def compare():
            s = self._state()
            got = {'screen': s.screen, 'func': s.func, 'circuit': s.circuit, 'range': s.range, 'speed': s.speed}
            for k, v in got.items():
                if v != f[k]:
                    fails.append('STATE %s %r, found %r' % (k, v, f[k]))
            if s.frequency != FREQ_HZ[f['frequency']]:
                fails.append('STATE frequency %d, found %d' % (s.frequency, FREQ_HZ[f['frequency']]))
            if f32bits(s.level) != self.lbits[f['level']]:
                fails.append('STATE level %r' % s.level)
            if f32bits(s.bias) != self.bbits[f['bias']]:
                fails.append('STATE bias %r' % s.bias)
        step('STATE', compare)

        def lockbit():
            st, d = self._guarded(lc.MEASURE)
            if st or len(d) < 66:
                raise Aborted('MEASURE status %d, %d bytes' % (st, len(d)))
            if d[65] & MEAS_LOCK:
                raise Aborted('MEASURE byte 65 bit 2 still set')
        step('lock bit', lockbit)
        self.restore_failures = fails
        self._log(event='restore', failures=fails)
        self.restoring = False

    def runfile(self):
        """ocal_run.py 7b963a3 runfile. The RUNFILE dict: every window of a frequency with a failed resistor
        autoranged reading is left out. Change 9: each resistor's uncertainty is its Part's. Health mode: no
        "resistors" key (no value is known), "parts" names the parts instead."""
        wins = [w for w in self.windows if w['fi'] not in self.dropped_fi]
        run = {'windows': wins,
               'meta': {'time': int(self.unix_time) & MASK32, 'note': self.note},
               'collector': {'uid': self.uid, 'firmware': self.info.firmware,
                             'capabilities': self.info.capabilities, 'plan': self.plan.as_dict(),
                             'found': self.found, 'dropped_fi': sorted(self.dropped_fi),
                             'short_points': self.short_points, 'terminal_cells': self.terminal_cells,
                             'skipped': self.skipped, 'points': self.points, 'backups': self.backups}}
        if self.plan.health:
            run['parts'] = [p.name for p in self.plan.resistors()]
        else:
            run['resistors'] = {p.name: {'value': p.value, 'uncertainty': p.uncertainty}
                                for p in self.plan.resistors()}
        return run

    def summary(self):
        """ocal_run.py 7b963a3 summary (the normal-pass lines; the quick plan has no bridges)."""
        out = []
        for p in self.points:
            kept = [c for c, v in p['tried'] if v == 'kept']
            out.append('%s fi %d level %d: autoranged %s %s; tried %d, kept %d, skipped %d'
                       % (p['part'], p['fi'], p['level'], p['auto'], p['cell'], len(p['tried']), len(kept),
                          len(p['skipped'])))
        for t in self.terminal_cells:
            out.append('%s insertion %d fi %d level %d: autoranged %s, locked at %s'
                       % (t['part'], t['insertion'], t['fi'], t['level'], t['auto'], t['cell']))
        for s in self.short_points:
            out.append('named: %s insertion %d fi %d level %d: %s' % (s['part'], s['insertion'], s['fi'], s['level'],
                                                                     s['reason']))
        if self.dropped_fi:
            out.append('dropped frequencies (a resistor autoranged reading failed): %s' % sorted(self.dropped_fi))
        return out


def _hz(hz):
    return ('%g kHz' % (hz / 1000.0)) if hz >= 1000 else ('%g Hz' % hz)


def _ohm(v):
    if v >= 1e6:
        return '%.5g MOhm' % (v / 1e6)
    if v >= 1e3:
        return '%.5g kOhm' % (v / 1e3)
    return '%.5g Ohm' % v
