"""Tests of the proposal functions of core/ocal_constants.py (the constants card of the calibration area page):
propose_clip from the lock sweeps' ADC extremes, propose_settle from a recorded trace (OCD 6.3). Synthetic inputs
with exactly known answers; no meter."""

import math
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from fnirsi_companion.core import ocal_constants as oc      # noqa: E402
from fnirsi_companion.devices import lc1020e as lc          # noqa: E402


def trace_entries(z):
    """Trace entries every 5 ms from tick 1005 with the complex values z."""
    return [lc.TraceEntry(1000 + 5 * (i + 1), v.real, v.imag, 0, 2, 2, 1) for i, v in enumerate(z)]


class ProposeClip(unittest.TestCase):
    def test_propose_clip(self):
        # (min, max) over the parts: the ADC clips at 4095 (hi stays), or the analog stage clips below it
        obs = {(0, 3): (5, 4095), (1, 2): (40, 4010), (0, 7): (0, 4095)}
        prop = oc.propose_clip(obs, 16)
        self.assertEqual(len(prop), 16)
        self.assertEqual(prop[3], (21, 4095))                  # 5 + 16
        self.assertEqual(prop[8 + 2], (56, 3994))              # 40 + 16, 4010 - 16
        self.assertEqual(prop[7], (0, 4095))                   # the minimum reaches 0: lo stays 0
        self.assertEqual(prop[0], (0, 4095))                   # no data: the defaults
        lc.validate_section(lc.SEC_CLIP, lc.pack_clip(prop))


class ProposeSettle(unittest.TestCase):
    def test_propose_settle(self):
        # Zm_i = 1000 + 500 exp(-i / 4) every 5 ms from tick 1000: final = mean of the last 8 = 1000.6056,
        # spread = 499.39 (entry 0), band = 49.94; entry 9 is 52.09 away, entry 10 is 40.44 away, so the
        # first entry inside the band for good is no. 10, at tick 1055: 55 ms
        z = [1000 + 500 * math.exp(-i / 4) + 0j for i in range(32)]
        self.assertEqual(oc.propose_settle(trace_entries(z), 1000), 55)

    def test_too_few_entries_or_no_transient(self):
        z = [1000 + 500 * math.exp(-i / 4) + 0j for i in range(32)]
        self.assertIsNone(oc.propose_settle(trace_entries(z[:7]), 1000))           # fewer than 8 entries
        self.assertIsNone(oc.propose_settle(trace_entries([1000 + 0j] * 32), 1000))  # no transient

    def test_unsettled_trace_gives_the_maximum(self):
        late = [1000 + 0j] * 31 + [1100 + 0j]                  # the last entry is out of the band: unsettled
        self.assertEqual(oc.propose_settle(trace_entries(late), 1000), lc.SETTLE_MAX)


if __name__ == "__main__":
    unittest.main()
