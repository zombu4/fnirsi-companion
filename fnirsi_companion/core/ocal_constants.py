"""The host procedures and proposals for the constants and the level monitor of the LC1020E's own calibration
area (OWN_CAL_DESIGN.md "OCD" 6.3) that the "Calibration area (advanced)" page uses, as functions of a connected
LC1020E. They were part of core/ocal_run.py and core/ocal_solve.py, whose gain collector and solver of OCD revision 3
were replaced by the calibration wizard (core/qcal_collect.py, core/qcal_fit.py; WIZARD_DESIGN.md 3.5); the bodies
are unchanged.

Every function works through the lock (OCAL_LOCK), the raw record (OCAL_RAW) and the settle trace (OCAL_TRACE) of
devices.lc1020e.LC1020E and waits for windows with a deadline (ocal_wait_window); none writes to the meter's flash.
The caller holds the port (LC1020E.ocal_session); the lock is released in the `finally` of each function.

  meter_points    the frequency and level indices the meter's lists offer
  settle_point    release, frequency and level, the settle, an autoranged window (the level monitor's capture)
  lock_cell       a cell locked and the window closed after the change
  sweep_clip      OCD 6.3: every gain code locked, max / min of ADC1 and ADC2 per code
  merge_clip      the observations of several parts folded together
  measure_trace   OCD 6.3: one settle trace after a change of a kind, and its proposed settle time
  propose_clip    OCD 2.4, 6.3: CLIP entries from the sweeps
  propose_settle  OCD 2.3, 6.3: a settle time from a trace
"""

from __future__ import annotations

import math
from typing import Callable

from ..devices import lc1020e as lc

Progress = Callable[[float, str], None]

# LCR_SET setting numbers are the LCR_TABLES list ids (SL 5.3)
LIST_FREQUENCY, LIST_LEVEL, LIST_BIAS, LIST_SPEED = 2, 3, 4, 6
KIND_LIST = {1: LIST_FREQUENCY, 2: LIST_LEVEL, 3: LIST_BIAS, 4: LIST_SPEED}   # settle kind -> list
SETTLE_WINDOWS = 2               # the window closed after a change is the second one


def _say(progress: Progress | None, frac: float, text: str) -> None:
    if progress is not None:
        progress(frac, text)


def meter_points(dev) -> tuple:
    """(frequency index of each fi in OCAL_FREQ that the meter's frequency list offers,
    [(level in volts, list index)]) from LCR_TABLES lists 2 and 3."""
    freqs = {int(v): i for i, (v, _t) in enumerate(dev.lcr_tables(LIST_FREQUENCY).entries)}
    by_fi = {fi: freqs[hz] for fi, hz in enumerate(lc.OCAL_FREQ) if hz in freqs}
    levels = [(float(v), i) for i, (v, _t) in enumerate(dev.lcr_tables(LIST_LEVEL).entries)]
    return by_fi, levels


def settle_point(dev, freq_index: int, level_index: int):
    """OCD 3.3 step 2: release the lock, LCR_SET frequency and level, wait for the settle (the
    second window after the change), then MEASURE with autoranging. Returns the OCAL_RAW record of
    the autoranged cell (an unlocked window)."""
    dev.ocal_release()
    dev.lcr_set(LIST_FREQUENCY, freq_index)
    dev.lcr_set(LIST_LEVEL, level_index)
    w0 = dev.ocal_raw().window
    dev.ocal_wait_window(w0, SETTLE_WINDOWS)
    dev.measure()
    raw = dev.ocal_wait_window(dev.ocal_raw().window, 1)
    if raw.locked:
        raise lc.DeviceError("the meter reports a lock after the release")
    return raw


def lock_cell(dev, cell: tuple):
    """Locks a cell and returns the window closed after the change (the second one)."""
    first = dev.ocal_lock(*cell)
    return dev.ocal_wait_window(first.window, SETTLE_WINDOWS)


def sweep_clip(dev, progress: Progress | None = None) -> dict:
    """OCD 6.3 (MFD M8): with the part in the terminals, every gain code locked in turn (c5 = c6 =
    code, the range of the autoranged cell); returns {(channel, code): (minimum, maximum)} of ADC1
    (channel 0, V) and ADC2 (channel 1, I) from the raw record of the window. The lock is released."""
    out: dict = {}
    try:
        dev.ocal_release()
        dev.measure()
        c8 = dev.ocal_wait_window(dev.ocal_raw().window, 1).c8
        for code in range(8):
            _say(progress, code / 8, "gain code %d" % code)
            dev._cancel_point()
            r = lock_cell(dev, (code, code, c8))
            out[(0, code)] = (r.min1, r.max1)
            out[(1, code)] = (r.min2, r.max2)
    finally:
        dev.ocal_release()
    _say(progress, 1.0, "gain codes done")
    return out


def merge_clip(total: dict, part: dict) -> dict:
    """Folds the observations of one part into the lowest minimum / highest maximum so far."""
    for key, (mn, mx) in part.items():
        old = total.get(key)
        total[key] = (mn, mx) if old is None else (min(old[0], mn), max(old[1], mx))
    return total


def measure_trace(dev, kind: int, fi: int, progress: Progress | None = None) -> tuple:
    """One settle trace for the kind of change 1..4 (frequency, level, bias, speed: LCR_SET lists
    2, 3, 4, 6) or 6 (a change of the gain codes by the lock) at frequency index `fi`, and the
    settle time propose_settle makes of it. Procedure: set the first choice of the list (not
    traced), wait the settle, arm, change to the second choice (the traced change), wait until the
    trace is full. Kinds 0 (restart) and 5 (screen) have no trigger here: ValueError. Returns
    (OcalTrace, proposed ms or None); the trace is disarmed and the lock released at the end."""
    if kind not in (1, 2, 3, 4, 6):
        raise ValueError("settle kind %d cannot be triggered from here: enter its time by hand" % kind)
    by_fi, _levels = meter_points(dev)
    if fi not in by_fi:
        raise lc.DeviceError("the meter's frequency list has no %d Hz" % lc.OCAL_FREQ[fi])
    try:
        dev.ocal_release()
        dev.ocal_trace_disarm()
        dev.lcr_set(LIST_FREQUENCY, by_fi[fi])
        if kind == 6:
            a, b = (2, 2, 1), (3, 3, 1)
            _say(progress, 0.1, "first codes")
            lock_cell(dev, a)
            dev.ocal_trace_arm()
            _say(progress, 0.4, "traced change of codes")
            dev.ocal_lock(*b)
        else:
            lid = KIND_LIST[kind]
            lst = dev.lcr_tables(lid)
            if len(lst.entries) < 2:
                raise lc.DeviceError("list %s has fewer than two choices" % lst.name)
            first, second = (0, 1)
            if kind == 1:                      # the traced change is the one onto frequency fi
                first = next(i for i in range(len(lst.entries)) if i != by_fi[fi])
                second = by_fi[fi]
            _say(progress, 0.1, "first choice of %s" % lst.name)
            dev.lcr_set(lid, first)
            w0 = dev.ocal_raw().window
            dev.ocal_wait_window(w0, SETTLE_WINDOWS)
            dev.ocal_trace_arm()
            _say(progress, 0.4, "traced change of %s" % lst.name)
            dev.lcr_set(lid, second)
        trace = dev.ocal_wait_trace()
    finally:
        try:
            dev.ocal_trace_disarm()
        finally:
            dev.ocal_release()
    ms = propose_settle(trace.entries, trace.change_tick)
    _say(progress, 1.0, "trace of %d entries" % len(trace.entries))
    return trace, ms


def propose_clip(observed: dict, margin: int = 16) -> list:
    """Proposed CLIP entries from lock sweeps: observed[(channel, code)] = (lowest minimum,
    highest maximum) in ADC counts over the parts of the sweep (open, short, 1 kohm). When the
    highest maximum reaches 4095 the ADC itself clips and hi stays 4095; otherwise the analog stage
    clips below it and hi = maximum - margin. lo likewise (0 when the minimum reaches 0, else
    minimum + margin). Entries without data keep 0 / 4095. Returns 16 (lo, hi) pairs, index
    8 * channel + code; the meter's bounds (OCD 2.4) are checked when the body is built."""
    out = []
    for ch in range(2):
        for code in range(8):
            mn, mx = observed.get((ch, code), (0, 4095))
            lo = 0 if mn <= 0 else min(mn + margin, 4095)
            hi = 4095 if mx >= 4095 else max(mx - margin, 0)
            out.append((int(lo), int(hi)))
    return out


def propose_settle(entries: list, change_tick: int) -> int | None:
    """Settle time in ms from a trace (OCD 6.3): the time after the change at which |Zm - final|
    stays below 0.1 x the window spread. final = mean of the last 8 entries, the spread = the
    largest |Zm - final| of the recorded acquisitions (the size of the transient); the time is
    that of the first entry from which every later entry is inside the 0.1 band. Rounded up to a
    whole millisecond and limited to 1 .. 500 (OCD 2.4). None with fewer than 8 entries or no
    transient (spread 0)."""
    if len(entries) < 8:
        return None
    z = [e.z for e in entries]
    final = sum(z[-8:]) / 8.0
    dev = [abs(v - final) for v in z]
    spread = max(dev)
    if spread <= 0:
        return None
    band = 0.1 * spread
    first = len(z)
    for i in range(len(z) - 1, -1, -1):
        if dev[i] <= band:
            first = i
        else:
            break
    ms = max(entries[first].tick - change_tick, 0) if first < len(z) else lc.SETTLE_MAX
    return int(min(max(math.ceil(ms), lc.SETTLE_MIN), lc.SETTLE_MAX))
