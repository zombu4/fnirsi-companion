"""Tests of the LC1020E calibration wizard's core (WIZARD_DESIGN.md 8.2): core.qcal_session, core.qcal_collect,
core.qcal_fit, core.refprofile and core.sheet_ocr against the fake meter's wizard model (tests/fake_lc1020e.py,
FakeMeter.wizard_model). No real meter.

The fake's model: the part in the terminals has Z_x = LEAD_ZS + R parallel OPEN_Z (FakeMeter.connect); the meter's
nominal quotient is Z_nom = Z_x / (zeta nu) with the factors `factor` below (invented, within the GAIN bounds); a
written GAIN that covers the cell in use multiplies the displayed |Z| by its zeta nu. So a correct fit gives back
zeta nu of every written cell, and the corrected display equals Z_x.
"""

import json
import math
import struct
import sys
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from fnirsi_companion.core import qcal_collect as qc                  # noqa: E402
from fnirsi_companion.core import qcal_fit, qcal_session as qs       # noqa: E402
from fnirsi_companion.core import refprofile as rp, sheet_ocr as so  # noqa: E402
from fnirsi_companion.devices import base, lc1020e as lc             # noqa: E402
import fake_lc1020e as fk                                             # noqa: E402
from test_lc1020e import Bench, FakeClock                             # noqa: E402

VALUES = {"r100": 100.02, "r1k": 999.87, "r10k": 9998.1, "r100k": 100012.0}     # invented certificate values
READS = {lc.INFO, lc.STATE, lc.LCR_TABLES, lc.OCAL_INFO, lc.OCAL_READ}
DATA = HERE / "data"


def zeta(fi, c8, c6):
    return complex(1.0 + 0.003 * (c8 + 1) + 0.0004 * fi, 0.0006 * c6 - 0.0002 * fi)


def nu(fi, c5):
    return complex(1.0 + 0.002 * c5 - 0.0003 * fi, -0.0004 * c5)


def factor(fi, c5, c6, c8):
    return zeta(fi, c8, c6) * nu(fi, c5)


def f32(x):
    return struct.unpack("<f", struct.pack("<f", x))[0]


def sheet_profile(values=None):
    p = rp.dmmcheck_profile(dict(values or VALUES), "TEST-0001", "11/23/2026", 23.0, "typed")
    for part in p.parts:
        part.confirmed = True
    return p


def own_profile(a=0.0005):
    parts = [rp.own_part(name, rp.DmmSpec(v, a, 0.0, 0.01, 0.0), "posts %s" % name) for name, v in VALUES.items()]
    return rp.RefProfile(rp.FORMAT, "own", "", "", None, parts, None, "test resistors")


def health_profile():
    parts = [rp.RefPart("part %d" % (i + 1), None, None, rp.DMMCHECK_UNC, "", True, "") for i in range(4)]
    return rp.RefProfile(rp.FORMAT, "none", "", "", None, parts, None, "health check")


HEALTH_VALUES = {"part %d" % (i + 1): v for i, v in enumerate(VALUES.values())}


class Rig:
    """A Bench whose meter runs the wizard model, and a session on it with a fast clock and no sleeping. The
    prompt connects the part the collector asks for (on_prompt(part, again) replaces that when set)."""

    def __init__(self, tc, caps=fk.WIZARD_CAPS, ref_i=0):
        self.tc = tc
        self.b = Bench(tc, caps=caps)
        self.m = self.b.meter.wizard_model(ref_i)
        self.m.factor_fn = factor
        self.folders = qs.SessionFolders(self.b.tmp / "cal", self.b.tmp / "bk")
        self.s = self.session()
        self.prompts = []
        self.on_prompt = None

    def session(self):
        return qs.QuickCalSession(self.b.dev, None, self.folders, now=self.b.now, sleep=lambda s: None,
                                  clock=FakeClock(0.001))

    def connect(self, part):
        if part.kind == "resistor":
            self.m.connect("resistor", part.value if part.value is not None else HEALTH_VALUES[part.name])
        else:
            self.m.connect(part.kind)

    def prompt(self, part, again, note):
        self.prompts.append((part.name, part.kind, again, note))
        if self.on_prompt is not None:
            self.on_prompt(part, again)
        else:
            self.connect(part)

    def collected(self, profile=None):
        rep = self.s.check()
        self.tc.assertTrue(rep.ok, [r.text for r in rep.failures()])
        self.s.set_profile(profile or sheet_profile())
        res = self.s.collect(self.prompt)
        return res

    def fitted(self, profile=None):
        res = self.collected(profile)
        self.tc.assertTrue(res.ok, res.text)
        return self.s.fit()

    def written(self):
        fr = self.fitted()
        wr = self.s.write("OK")
        self.tc.assertEqual(wr.outcome, "written", wr.text)
        return fr, wr

    def sent(self, code):
        return [p for c, p in self.m.log if c == code]

    def write_starts(self):
        return [p for p in self.sent(lc.OCAL_WRITE) if struct.unpack_from("<H", p, 2)[0] == 0]

    def assert_found_state(self):
        st = self.b.dev.read_state()
        self.tc.assertEqual((st.frequency, f32(st.level), st.bias, st.speed, st.range), (1000, f32(0.6), 0.0, 1, 0))
        self.tc.assertIsNone(self.m.lock)


# ---------------------------------------------------------------------------------------------
# whole sessions
# ---------------------------------------------------------------------------------------------

class HappyPath(unittest.TestCase):
    def test_sheet_profile_from_check_to_finish(self):
        r = Rig(self)
        s = r.s
        fr, wr = r.written()
        # the fit gives back zeta nu of every written cell
        self.assertTrue(fr.written)
        gain = lc.unpack_gain(lc.parse_body(fr.body)[lc.SEC_GAIN])
        n = 0
        for fi in s.written:
            g = gain[fi]
            for c8 in range(4):
                for c6 in range(8):
                    for c5 in range(8):
                        if g.cell_calibrated(c5, c6, c8):
                            got = g.zeta[8 * c8 + c6] * g.nu[c5]
                            self.assertLess(abs(got / factor(fi, c5, c6, c8) - 1.0), 1e-6, (fi, c5, c6, c8))
                            n += 1
        self.assertGreater(n, 0)
        # the body sent is body_for of the run, and it is what the meter holds
        self.assertEqual(fr.body, qcal_fit.body_for(s.run, qcal_fit.fit_run(s.run)))
        self.assertEqual(b"".join(p[10:] for p in r.sent(lc.OCAL_WRITE)), fr.body)
        _oi, sections = r.b.dev.ocal_active_sections()
        self.assertEqual(sections, lc.parse_body(fr.body))
        self.assertEqual(len(r.write_starts()), 1)
        self.assertTrue(s.retake_needed)
        self.assertEqual(s.step, "written")
        # P7: short (the leads are still shorted from the run), then open
        rs = s.retake("short", "OK")
        self.assertTrue(rs.ok, rs.text)
        self.assertEqual(s.step, "short-retaken")
        r.m.connect("open")
        ro = s.retake("open", "OK")
        self.assertTrue(ro.ok, ro.text)
        self.assertEqual([p[0] for p in r.sent(lc.CALIBRATE)], [0, 11])
        ok, text = s.retake_status()
        self.assertTrue(ok, text)
        self.assertFalse(s.retake_needed)
        # P8: the corrected readings are the parts behind the leads
        ac = s.after_check(r.prompt)
        self.assertFalse(ac.cancelled)
        self.assertEqual((ac.text, ac.restore_failures), ("", []))
        self.assertEqual(len(ac.rows), 4 * 6)
        applied = [x for x in ac.rows if x.gain_applied]
        self.assertTrue(applied)
        for x in applied:
            self.assertLess(abs(x.after), 6e-4, x)                # 0.05 ohm of leads on 100 ohm is 5e-4
            self.assertLess(abs(x.after), abs(x.before), x)
            self.assertFalse(x.worse, x)
        self.assertEqual({x.readings for x in ac.rows}, {5})
        r.assert_found_state()
        s.summary_text()
        self.assertEqual(s.step, "finished")
        for name in ("session.json", "raw.jsonl", "run.json", "fit-report.txt", "fit-report.json", "body.bin",
                     "write.json", "retake.json", "check.json", "summary.txt"):
            self.assertTrue((s.dir / name).is_file(), name)
        self.assertEqual(s.dir.parent.name, "LC1020E-" + r.b.dev.info.uid_hex)

    def test_vendor_path_keeps_the_frequency(self):
        # 100 kohm gives no anchor at 10 / 100 kHz (REF-FIT HIGH_MAG 95 ohm .. 10 kohm): its autoranged cell stays
        # on the vendor path, the frequency is still written
        r = Rig(self)
        r.fitted()
        rf = qcal_fit.fit_run(r.s.run)
        for fi in (3, 4):
            ff = rf.fits[fi]
            self.assertTrue(ff.ok, ff.reasons)
            self.assertIn([3, 3, 2], [v["cell"] for v in ff.vendor_cells])
        self.assertIn(10000.0, r.s.fit_result.written)


class Cancel(unittest.TestCase):
    def test_cancel_during_the_third_part(self):
        r = Rig(self)
        token = base.CancelToken()
        names = []

        def on_prompt(part, again):
            r.connect(part)
            names.append(part.name)
            if len(names) == 3:
                self.assertTrue(token.request())

        r.on_prompt = on_prompt
        r.s.check()
        r.s.set_profile(sheet_profile())
        with base.cancel_scope(token):
            res = r.s.collect(r.prompt)
        self.assertFalse(res.ok)
        self.assertIn("cancelled", res.text)
        self.assertEqual(res.restore_failures, [])
        self.assertFalse(token.requested)
        self.assertEqual(names, ["r100", "r1k", "r10k"])
        r.assert_found_state()
        self.assertEqual(r.sent(lc.OCAL_WRITE), [])
        self.assertFalse((r.s.dir / "run.json").exists())
        self.assertTrue((r.s.dir / "raw.jsonl").is_file())

    def test_cancel_accepted_at_the_end_of_the_phase(self):
        # the last request of the cancellable phase is INFO (the UID check); a cancel accepted right there makes
        # the phase's end raise Cancelled: the abort is "cancelled", the restore runs complete and raises nothing
        r = Rig(self)
        token = base.CancelToken()
        armed = []
        handle = r.m.handle

        def wrapped(cmd, payload):
            if armed and cmd == lc.INFO:
                armed.clear()
                self.assertTrue(token.request())
            return handle(cmd, payload)

        def on_prompt(part, again):
            r.connect(part)
            if part.kind == "short" and part.insertion == 1:
                armed.append(True)

        r.m.handle = wrapped
        r.on_prompt = on_prompt
        r.s.check()
        r.s.set_profile(sheet_profile())
        with base.cancel_scope(token):
            res = r.s.collect(r.prompt)
        self.assertFalse(res.ok)
        self.assertIn("cancelled", res.text)
        self.assertEqual(res.restore_failures, [])
        self.assertFalse(token.requested)
        r.assert_found_state()


class Write(unittest.TestCase):
    def test_not_confirmed_sends_nothing(self):
        r = Rig(self)
        r.fitted()
        rep = r.s.write("")
        self.assertEqual(rep.outcome, "refused")
        self.assertEqual(r.sent(lc.OCAL_WRITE), [])

    def test_no_frequency_written_offers_no_write(self):
        # own references known to 5 %: rule 5.2 (a) fails everywhere, every cell is dropped
        r = Rig(self)
        fr = r.fitted(own_profile(a=0.05))
        self.assertEqual(fr.written, [])
        self.assertTrue(fr.decisions)
        self.assertFalse(any(d.write for d in fr.decisions))
        with self.assertRaises(qs.WriteRefused):
            r.s.plan_write()
        self.assertEqual(r.s.write("OK").outcome, "refused")
        self.assertEqual(r.sent(lc.OCAL_WRITE), [])

    def test_read_back_mismatch_stops_and_offers_the_rollback(self):
        r = Rig(self)
        r.fitted()
        r.m.corrupt_readback = True
        rep = r.s.write("OK")
        self.assertEqual(rep.outcome, "mismatch")
        self.assertTrue(any(m.startswith("slot") for m in rep.mismatches), rep.mismatches)
        self.assertFalse(r.s.retake_needed)
        self.assertNotEqual(r.s.step, "written")
        r.s.rollback("OK")
        self.assertIn("revoke", [op[0] for op in r.m.ocal_ops])
        self.assertEqual(r.s.step, "rolled-back")

    def test_same_gain_after_a_retake_needs_no_retake(self):
        r = Rig(self)
        r.written()
        self.assertTrue(r.s.retake("short", "OK").ok)
        r.m.connect("open")
        self.assertTrue(r.s.retake("open", "OK").ok)
        self.assertTrue(r.s.retake_status()[0])
        r.s.write_sent = False                                   # as a later write of the same body (rule under test)
        rep = r.s.write("OK")                                    # the same GAIN once more
        self.assertEqual(rep.outcome, "written", rep.text)
        self.assertFalse(r.s.retake_needed)
        self.assertFalse(rep.flags >> lc.OF_RETAKE & 1)
        self.assertEqual(r.s.step, "retaken")


class WriteFaults(unittest.TestCase):
    def fault(self, name=None, fail_attempts=0):
        r = Rig(self)
        r.fitted()
        r.m.write_fault = name
        r.m.ocal_fail_attempts = fail_attempts
        rep = r.s.write("OK")
        self.assertEqual(len(r.write_starts()), 1)              # never sent a second time
        return r, rep

    def test_answer_lost_after_the_commit(self):
        r, rep = self.fault("timeout-committed")
        self.assertEqual(rep.outcome, "written", rep.text)
        self.assertIn("a record was committed", rep.text)

    def test_answer_lost_nothing_committed(self):
        r, rep = self.fault("timeout-uncommitted")
        self.assertEqual(rep.outcome, "nothing committed", rep.text)
        self.assertEqual(r.s.step, "fitted")
        r.s.plan_write()                                          # a new write may be confirmed

    def test_commit_result_not_zero(self):
        r, rep = self.fault(fail_attempts=2)
        self.assertEqual(rep.outcome, "nothing committed", rep.text)

    def test_offset_mismatch_leaves_the_transfer_open(self):
        r, rep = self.fault("offset")
        self.assertEqual(rep.outcome, "stopped", rep.text)
        self.assertIn("open transfer", rep.text)

    def test_answer_lost_mid_transfer(self):
        r, rep = self.fault("timeout-mid")
        self.assertEqual(rep.outcome, "stopped", rep.text)
        again = r.s.recheck_write()
        self.assertEqual(again.outcome, "stopped")

    def test_read_back_lost_after_the_commit_never_writes_again(self):
        # critique 2026-12-05 #1: a read-back that raised must not re-enable the write
        r = Rig(self)
        r.fitted()
        r.m.readback_lost = True
        rep = r.s.write("OK")
        self.assertEqual(rep.outcome, "stopped", rep.text)
        self.assertIn("a record was committed", rep.text)
        self.assertTrue(r.s.write_sent)
        with self.assertRaises(qs.WriteRefused):
            r.s.plan_write()
        self.assertEqual(r.s.write("OK").outcome, "refused")
        self.assertEqual(len(r.write_starts()), 1)
        r.m.readback_lost = False
        self.assertEqual(r.s.recheck_write().outcome, "written")

    def test_backup_failure_before_the_write_sends_nothing(self):
        # critique #7: step "writing" only once the first chunk goes out
        r = Rig(self)
        r.fitted()
        with mock.patch.object(r.b.dev, "_ocal_backup_before", side_effect=OSError(28, "No space left on device")):
            rep = r.s.write("OK")
        self.assertEqual(rep.outcome, "refused", rep.text)
        self.assertIn("nothing was sent", rep.text)
        self.assertEqual((r.s.step, r.s.write_sent), ("fitted", False))
        self.assertEqual(r.write_starts(), [])
        r.s.plan_write()                                          # a new confirmation may write

    def test_resumed_session_offers_no_undo_and_compares_no_settings(self):
        # critique #2 and #4: a record found after a resume is not known to be this session's
        r = Rig(self)
        r.fitted()
        r.m.readback_lost = True
        self.assertEqual(r.s.write("OK").outcome, "stopped")
        s2 = qs.QuickCalSession.resume(r.b.dev, r.folders, now=r.b.now, sleep=lambda s: None,
                                       clock=FakeClock(0.001))
        self.assertEqual((s2.step, s2.write_sent, s2.resumed), ("writing", True, True))
        r.m.readback_lost = False
        r.m.corrupt_readback = True
        rep = s2.recheck_write()
        self.assertEqual(rep.outcome, "mismatch", rep.text)
        self.assertFalse(rep.undo_ok)
        self.assertFalse(any(m.startswith("settings copy") for m in rep.mismatches), rep.mismatches)
        self.assertTrue(any("not compared" in m for m in rep.mismatches))
        with self.assertRaises(qs.WriteRefused):
            s2.rollback("OK")
        self.assertNotIn("revoke", [op[0] for op in r.m.ocal_ops])

    def test_undo_refused_when_the_active_record_changed(self):
        r = Rig(self)
        r.fitted()
        r.m.corrupt_readback = True
        rep = r.s.write("OK")
        self.assertTrue(rep.undo_ok)
        r.s.write_report.result = lc.OcalWriteResult(0, 1 - rep.result.slot, rep.result.sequence + 1)
        with self.assertRaises(qs.WriteRefused):
            r.s.rollback("OK")
        self.assertNotIn("revoke", [op[0] for op in r.m.ocal_ops])


class Retake(unittest.TestCase):
    def test_lead_check_refuses_open_leads(self):
        r = Rig(self)
        r.written()
        r.m.connect("open")
        rep = r.s.retake("short", "OK")
        self.assertFalse(rep.ok)
        self.assertFalse(rep.lead.ok)
        self.assertEqual(r.sent(lc.CALIBRATE), [])
        r.m.connect("short")
        rep = r.s.retake("short", "OK")
        self.assertTrue(rep.ok, rep.text)
        self.assertEqual([p[0] for p in r.sent(lc.CALIBRATE)], [0])

    def test_factory_table_changed(self):
        r = Rig(self)
        r.written()
        r.m.cal_touches_factory = True
        rep = r.s.retake("short", "OK")
        self.assertFalse(rep.ok)
        self.assertTrue(rep.factory_changes)
        self.assertTrue(rep.factory_changes[0].startswith("copy A"))
        self.assertTrue(Path(rep.backup).is_file())
        self.assertNotIn("short", r.s.retakes)

    def test_sweep_answer_lost_blocks_a_new_start_until_compared(self):
        # critique #5: an unknown end of the sweep, the factory table compared before any new CALIBRATE
        r = Rig(self)
        r.written()
        r.m.cal_lost = True
        rep = r.s.retake("short", "OK")
        self.assertFalse(rep.ok)
        self.assertIn("not known", rep.text)
        self.assertIn("short", r.s.retake_unknown)
        r.m.cal_lost = False
        n = len(r.sent(lc.CALIBRATE))
        self.assertIn("Check the factory table", r.s.retake("short", "OK").text)
        self.assertEqual(len(r.sent(lc.CALIBRATE)), n)           # no second start
        (kind, chk), = r.s.retake_check()
        self.assertEqual(kind, "short")
        self.assertIn("unchanged", chk.text)
        self.assertEqual(r.s.retake_unknown, {})
        self.assertTrue(r.s.retake("short", "OK").ok)

    def test_resume_at_written_offers_the_retake(self):
        r = Rig(self)
        r.written()
        s2 = qs.QuickCalSession.resume(r.b.dev, r.folders, now=r.b.now, sleep=lambda s: None,
                                       clock=FakeClock(0.001))
        self.assertIsNotNone(s2)
        self.assertEqual((s2.step, s2.dir), ("written", r.s.dir))
        self.assertTrue(s2.retake_needed)
        self.assertTrue(s2.retake("short", "OK").ok)


class MeterCheck(unittest.TestCase):
    def test_wrong_firmware(self):
        for bit in (lc.CAP_OCAL, lc.CAP_DIRECT_SET, lc.CAP_FREQ_60HZ, lc.CAP_CAL_SWEEP):
            with self.subTest(bit=bit):
                r = Rig(self, caps=fk.WIZARD_CAPS & ~(1 << bit))
                rep = r.s.check()
                self.assertFalse(rep.ok)
                self.assertIn("capability %d" % bit, [x.name for x in rep.failures()])
                self.assertLessEqual(set(r.m.cmds()), READS)

    def test_wrong_frequency_order(self):
        r = Rig(self)
        r.m.frequency_order = False
        rep = r.s.check()
        self.assertIn("frequency list", [x.name for x in rep.failures()])

    def test_part_check_miss(self):
        r = Rig(self)

        def on_prompt(part, again):
            if part.kind == "resistor":
                r.m.connect("resistor", part.value * 1.1)             # the wrong part, every time
            else:
                r.connect(part)

        r.on_prompt = on_prompt
        res = r.collected()
        self.assertFalse(res.ok)
        self.assertIn("part check missed 4 times", res.text)
        self.assertEqual([p[2] for p in r.prompts], [False, True, True, True])
        self.assertIn("the profile says", r.prompts[-1][3])
        self.assertEqual(res.restore_failures, [])
        r.assert_found_state()


class Transport(unittest.TestCase):
    def test_whitelist_and_port_held(self):
        r = Rig(self)
        seen = []

        def on_prompt(part, again):
            r.connect(part)
            if not seen:
                seen.append(r.b.link.exclusive_depth)
                with self.assertRaises(qc.NotAllowed):
                    r.b.dev.call(lc.OCAL_WRITE, b"")
                with self.assertRaises(qc.NotAllowed):
                    r.b.dev.call(lc.SETTINGS_SAVE, b"")

        r.on_prompt = on_prompt
        res = r.collected()
        self.assertTrue(res.ok, res.text)
        self.assertGreater(seen[0], 0)                            # the session holds the port while it runs
        self.assertNotIn("call", r.b.dev.__dict__)                # the original Device.call is back
        self.assertEqual(r.sent(lc.OCAL_WRITE), [])
        self.assertEqual(r.sent(lc.SETTINGS_SAVE), [])

    def test_ref_i_set_records_are_kept(self):
        r = Rig(self, ref_i=1)
        res = r.collected()
        self.assertTrue(res.ok, res.text)
        self.assertEqual({w["class"] for w in res.run["windows"] if w["target"] not in ("short", "open")}, {1})


class RestoreFailure(unittest.TestCase):
    def test_restore_failure_blocks_the_write_until_restored(self):
        r = Rig(self)

        def on_prompt(part, again):
            r.connect(part)
            if part.kind == "short" and part.insertion == 1:
                r.m.busy_setting = 6                              # LCR_SET speed answers status 4 from now on

        r.on_prompt = on_prompt
        res = r.collected()
        self.assertTrue(res.ok, res.text)
        self.assertTrue(any(f.startswith("LCR_SET speed") for f in res.restore_failures), res.restore_failures)
        self.assertTrue((r.s.dir / "run.json").is_file())
        r.s.fit()
        with self.assertRaises(qs.WriteRefused):
            r.s.plan_write()
        r.m.busy_setting = None
        self.assertEqual(r.s.restore_again(), [])
        r.s.plan_write()
        r.assert_found_state()


class AfterCheckState(unittest.TestCase):
    def test_after_check_sets_the_plan_and_restores_when_cancelled(self):
        r = Rig(self)
        r.written()
        self.assertTrue(r.s.retake("short", "OK").ok)
        r.m.connect("open")
        self.assertTrue(r.s.retake("open", "OK").ok)
        r.m.log.clear()
        token = base.CancelToken()
        names = []

        def on_prompt(part, again):
            r.connect(part)
            names.append(part.name)
            if len(names) == 2:
                self.assertTrue(token.request())

        r.on_prompt = on_prompt
        with base.cancel_scope(token):
            ac = r.s.after_check(r.prompt)
        self.assertTrue(ac.cancelled)
        self.assertEqual(ac.restore_failures, [])
        sets = [tuple(p[:2]) for p in r.sent(lc.LCR_SET)]
        self.assertEqual(sets[:4], [(4, 0), (6, 0), (5, 0), (3, r.s.level)])
        self.assertEqual(len(ac.rows), 6)                         # the first part's six frequencies
        r.assert_found_state()

    def test_restore_failure_of_the_after_check_is_kept_and_restored_again(self):
        # critique #6: the failures stay in the session, the summary names them, "Restore again" clears them
        r = Rig(self)
        r.written()
        self.assertTrue(r.s.retake("short", "OK").ok)
        r.m.connect("open")
        self.assertTrue(r.s.retake("open", "OK").ok)
        r.m.busy_setting = 6                                      # LCR_SET speed answers status 4
        ac = r.s.after_check(r.prompt)
        self.assertTrue(any(f.startswith("LCR_SET speed") for f in ac.restore_failures), ac.restore_failures)
        self.assertEqual(r.s.restore_failures, ac.restore_failures)
        self.assertIn("NOT RESTORED", r.s.summary_text())
        r.m.busy_setting = None
        self.assertEqual(r.s.restore_again(), [])
        self.assertNotIn("NOT RESTORED", r.s.summary_text())
        r.assert_found_state()


class HealthMode(unittest.TestCase):
    def test_health_check_never_writes(self):
        r = Rig(self)
        fr = r.fitted(health_profile())
        self.assertTrue(fr.health)
        self.assertIsNone(fr.body)
        self.assertNotIn("resistors", r.s.run)
        self.assertEqual(r.s.run["parts"], list(HEALTH_VALUES))
        with self.assertRaises(qs.WriteRefused):
            r.s.plan_write()
        self.assertEqual(r.s.write("OK").outcome, "refused")
        with self.assertRaises(qs.WriteRefused):
            r.s.after_check(r.prompt)
        self.assertEqual(r.sent(lc.OCAL_WRITE), [])
        self.assertTrue((r.s.dir / "health.json").is_file())
        self.assertTrue((r.s.dir / "health-report.txt").is_file())
        self.assertFalse((r.s.dir / "run.json").exists())


class Budget(unittest.TestCase):
    def test_projection_limits_the_parts(self):
        n = qs.max_parts()
        self.assertLessEqual(qs.projection(n), qs.BUDGET_S)
        self.assertGreater(qs.projection(n + 1), qs.BUDGET_S)
        self.assertGreaterEqual(n, 4)                             # a DMMCheck Plus sheet fits


# ---------------------------------------------------------------------------------------------
# pieces without a session
# ---------------------------------------------------------------------------------------------

class PortGolden(unittest.TestCase):
    def test_port_gives_the_reference_body(self):
        with open(DATA / "quickcal_golden_run.json", encoding="utf-8") as f:
            run = json.load(f)
        self.assertIn("provenance", run)
        want = bytes.fromhex((DATA / "quickcal_golden_body.hex").read_text(encoding="ascii").replace("\n", ""))
        body = qcal_fit.body_for(run, qcal_fit.fit_run(run))
        self.assertEqual(body, want)


class WriteRule(unittest.TestCase):
    PART = rp.own_part("r1k", rp.DmmSpec(1000.0, 0.0005, 0.0, 0.01, 0.0))

    def test_a_passes(self):
        d = rp.decide(self.PART, 2, (1, 2, 3), 1000.0 * math.exp(0.003), 0.05, 0.0)
        self.assertTrue(d.write, d.text)
        self.assertIn("corrected", d.text)

    def test_a_fails(self):
        d = rp.decide(self.PART, 2, (1, 2, 3), 1000.0 * math.exp(0.001), 0.05, 0.0)
        self.assertFalse(d.write)
        self.assertIn("smaller than that", d.text)

    def test_b_fails(self):
        # 100 kohm at 100 kHz: the parasitic phase bound (w R C = 0.0188 rad) exceeds the error seen
        part = rp.own_part("r100k", rp.DmmSpec(100000.0, 0.0005, 0.0, 0.01, 0.0))
        d = rp.decide(part, 4, (3, 3, 2), 100000.0 * math.exp(0.01), 0.05, 0.0)
        self.assertFalse(d.write)
        self.assertIn("could end worse", d.text)

    def test_dropped_cell_keeps_its_frequency(self):
        with open(DATA / "quickcal_golden_run.json", encoding="utf-8") as f:
            run = json.load(f)
        rf = qcal_fit.fit_run(run)
        self.assertTrue(rf.fits[2].ok)
        self.assertEqual(rf.fits[2].out.nmag & 0x1F, 0x1F)
        out = qcal_fit.drop_cells(rf, {2: {(2, 3)}}, run)        # the 10 kohm part's (c8, c6) at 1 kHz
        ff = out.fits[2]
        self.assertTrue(ff.ok)
        self.assertIsNone(ff.out.product(2, 3, 1))
        self.assertIsNotNone(ff.out.product(0, 2, 2))
        for c5 in (0, 1, 4):                                      # used by no written autoranged cell any more
            self.assertFalse(ff.out.nmag >> c5 & 1, c5)
            self.assertFalse(ff.out.npha >> c5 & 1, c5)
        for c5 in (2, 3):
            self.assertTrue(ff.out.nmag >> c5 & 1, c5)
        self.assertEqual(rf.fits[2].out.nmag & 0x1F, 0x1F)       # the input is left as it was


class Profiles(unittest.TestCase):
    def test_round_trip_and_refusals(self):
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        p = sheet_profile()
        path = rp.save_profile(p, tmp)
        self.assertEqual(path.name, "dmmcheck-TEST-0001.json")
        loaded = rp.load_profiles(tmp)
        self.assertEqual([(q, prof) for q, prof in loaded], [(path, p)])
        o = own_profile()
        rp.save_profile(o, tmp)
        self.assertEqual(rp.load_profiles(tmp)[1][1], o)
        bad = sheet_profile()
        bad.parts[0].confirmed = False
        with self.assertRaises(ValueError):
            rp.save_profile(bad, tmp)
        self.assertIn("r100: not confirmed", bad.validate())

    def test_plausibility_window(self):
        part = rp.RefPart("r1k", 1000.0, 1001.9, rp.DMMCHECK_UNC)
        self.assertTrue(rp.plausible(part))
        part.value = 1003.0
        self.assertFalse(rp.plausible(part))


class ClassByte(unittest.TestCase):
    def test_class_bit_tamp_and_cell_order(self):
        lbits, bbits = qc.f32bits(0.6), qc.f32bits(0.0)
        rec = lc.parse_ocal_raw(fk.build_ocal_raw(cls=3))
        self.assertEqual((rec.klass, rec.ref_i), (1, 1))
        self.assertEqual(qc.judge(rec, "auto", 2, lbits, bbits), "kept")
        rec2 = lc.parse_ocal_raw(fk.build_ocal_raw(cls=2))
        self.assertEqual((rec2.klass, rec2.ref_i), (0, 1))
        self.assertEqual(qc.judge(rec2, "auto", 2, lbits, bbits), "rejected: class 0")
        rec3 = lc.parse_ocal_raw(fk.build_ocal_raw()[:60] + struct.pack("<f", 0.25))
        self.assertEqual(rec3.tamp, 0.25)
        self.assertEqual(qc.cell_of(rec), (1, 2, 2))             # (c8, c6, c5) of build_ocal_raw's defaults
        e = qc.entry(rec, 2, 2, qc.Part("r1k", "resistor", 1000.0), True)
        self.assertEqual((e["c8"], e["c6"], e["c5"], e["class"]), (1, 2, 2, 1))


# ---------------------------------------------------------------------------------------------
# the certificate
# ---------------------------------------------------------------------------------------------

SHEET_LINES = [
    ["Serial", "Number:", "2099-0042"],
    ["Calibration", "Date:", "11/23/2026"],
    ["Calibration", "Temperature:", "23.0°C"],
    ["100Ω", "Resistor", "99.986", "Ω"],
    ["1KO", "Resistor", "1.0000", "kΩ"],
    ["10KΩ", "Resistor", "9,9979", "kQ"],
    ["100KΩ", "Resistor", "100.02", "kΩ"],
    ["1nF", "Capacitor", "@", "1", "kHz", "1.0021", "nF"],
]


def tsv(lines):
    """Tesseract TSV of the words in `lines` (one block, one paragraph, a line each; invented boxes)."""
    out = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
    for n, words in enumerate(lines, 1):
        out.append("4\t1\t1\t1\t%d\t0\t10\t%d\t600\t30\t-1\t" % (n, 40 * n))
        for k, w in enumerate(words, 1):
            out.append("5\t1\t1\t1\t%d\t%d\t%d\t%d\t%d\t30\t95.0\t%s" % (n, k, 10 + 120 * k, 40 * n, 100, w))
    return "\n".join(out) + "\n"


class SheetParse(unittest.TestCase):
    def test_fields_of_the_sheet(self):
        f = so.parse_zlm20(so.parse_tsv(tsv(SHEET_LINES)))
        self.assertEqual(so.missing(f), [])
        self.assertEqual((f["serial"].value, f["cal_date"].value, f["cal_temp_c"].value),
                         ("2099-0042", "11/23/2026", 23.0))
        self.assertAlmostEqual(f["r100"].value, 99.986, places=9)
        self.assertAlmostEqual(f["r1k"].value, 1000.0, places=9)               # "1KO": the ohm sign read as O
        self.assertAlmostEqual(f["r10k"].value, 9997.9, places=9)              # "9,9979 kQ"
        self.assertAlmostEqual(f["r100k"].value, 100020.0, places=6)
        self.assertAlmostEqual(f["c1"].value, 1.0021e-9, places=18)

    def test_values(self):
        self.assertAlmostEqual(so.parse_value("9,9979kQ", "ohm"), 9997.9, places=9)
        self.assertAlmostEqual(so.parse_value("99.986O", "ohm"), 99.986, places=9)
        self.assertIsNone(so.parse_value("abc", "ohm"))
        self.assertAlmostEqual(so.parse_value("10.03uH", "H"), 10.03e-6, places=15)
        self.assertEqual(so.parse_value("23,5", "C"), 23.5)

    def test_missing_fields(self):
        f = so.parse_zlm20(so.parse_tsv(tsv(SHEET_LINES[:3])))
        self.assertEqual(so.missing(f), ["r100", "r1k", "r10k", "r100k"])


class SheetValueText(unittest.TestCase):
    def test_read_values_are_shown_unrounded(self):
        # critique #8: the text the user ticks is the value saved, every digit
        from fnirsi_companion.ui.lc1020e import sheet
        self.assertEqual(sheet._show("r100k", 100012.3), "100012.3")
        self.assertEqual(sheet._show("r100", 99.98654), "99.98654")
        self.assertEqual(sheet._show("r1k", 1000.0), "1000")
        self.assertEqual(float(sheet._show("c1", 9.6312e-07)), 9.6312e-07)


class OcrEngine(unittest.TestCase):
    """A sheet drawn with QPainter (invented values) read by the OCR engine; skipped without an engine."""

    def test_drawn_sheet(self):
        engine = so.find_tesseract()
        if engine is None:
            self.skipTest("no OCR engine found (bundled, FNIRSI_TESSERACT or PATH)")
        from PySide6.QtCore import QBuffer, QByteArray, QIODevice
        from PySide6.QtGui import QColor, QFont, QImage, QPainter
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        img = QImage(1400, 60 + 70 * len(SHEET_LINES), QImage.Format_RGB32)
        img.fill(QColor("white"))
        p = QPainter(img)
        font = QFont("Arial")
        font.setPixelSize(36)
        p.setFont(font)
        p.setPen(QColor("black"))
        for n, words in enumerate(SHEET_LINES):
            text = " ".join(words).replace("1KO", "1KΩ").replace("kQ", "kΩ").replace("9,9979", "9.9979")
            p.drawText(30, 70 + 70 * n, text)
        p.end()
        buf = QByteArray()
        dev = QBuffer(buf)
        dev.open(QIODevice.WriteOnly)
        img.save(dev, "PNG")
        f = so.parse_zlm20(so.ocr_tsv(bytes(buf), engine=engine))
        self.assertEqual(so.missing(f), [])
        self.assertEqual((f["r100"].value, f["r1k"].value), (99.986, 1000.0))
        self.assertAlmostEqual(f["r10k"].value, 9997.9, places=9)
        self.assertAlmostEqual(f["r100k"].value, 100020.0, places=6)


if __name__ == "__main__":
    unittest.main()
