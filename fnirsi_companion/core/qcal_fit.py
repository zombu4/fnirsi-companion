"""The gain fit of the LC1020E quick calibration (OWN_CAL_DESIGN revision 11, R11.2: the revision-5 fit in
partial mode) and the body of the OCAL_WRITE record, without a meter and without Qt.

Ported, not imported (WIZARD_DESIGN.md 3.1, 3.3): every unit marked "ocal_fit.py 7b963a3 <name>" is the unit of
that name in LC1020E tools/ocal_fit.py at commit 7b963a3 ("REF-FIT") with its body unchanged, so a reader can
compare them line by line; REF-FIT's module-level numpy serves its revision-10c part, which is not ported, so this
module uses the standard library only. The changes from REF-FIT, each with its reason:
  - build_body takes META and GAIN only (owner's decision D1: the body is META + GAIN, as the run that was
    written on 2026-12-05); sections_from_run refuses a RUNFILE that carries other sections.
  - body_for (new): build_body on the fit, then the Companion's own host checks of OCD 2.4
    (devices.lc1020e.validate_body), so both value rule sets have passed before a write.
  - fit_health (new, decision D7, WIZARD_DESIGN 5.1): a run without known values gives no anchor, so it has its
    own unit that never calls fit_frequency, gain_section or build_body; its HealthReport holds no factor a body
    could be built from.
  - plain_result, frequency_lines, vendor_words (new): the result page in words (WIZARD_DESIGN P5).
  - drop_cells (new, WIZARD_DESIGN 5.2): the cells the own-references write rule leaves on the vendor path.

Model per frequency (REF-FIT docstring): ln Z_nom = ln Z_x - ln zeta[c8][c6] - ln nu[c5] with complex logs; the
magnitude and the phase are two real weighted least-squares systems; the anchors are the resistors' known values.
In partial mode (the RUNFILE's plan has neighbours other than true) an autoranged cell without its four bits does
not block its frequency: it keeps the vendor path, and residual ratios above RESID_K are notes, not blocks.
"""

from __future__ import annotations

import copy
import math
import struct
from dataclasses import dataclass, field

from ..devices import lc1020e as lc

FREQ_HZ = (100.0, 120.0, 1000.0, 10000.0, 100000.0, 60.0)    # host list order, fi 0..5
RANK_TOL = 1e-9          # QR: a pivot below this fraction of the first pivot ends the rank
NULL_TOL = 1e-6          # identifiability: norm of the null-space part of a factor's unit vector
RESID_K = 3.0            # residual RMS at most 3 x the expected RMS
ANCHOR_K = 3.0           # anchor residual at most 3 x its uncertainty
PARA_L = 10e-9           # assumed series inductance of a leaded resistor [J]
PARA_C = 0.3e-12         # assumed parallel capacitance [J]
PHASE_FLOOR = 1e-4       # radians, lowest phase anchor sigma [J]
LOW_MAG = (95.0, 1e5)    # magnitude anchors below 5 kHz, ohms (owner 2026-11-28: low end 95 ohm)
HIGH_MAG = (95.0, 1e4)   # magnitude anchors at 10 kHz and 100 kHz
LOW_PHA = (0.0, 1e5)     # phase anchors below 5 kHz (owner 2026-11-28: up to 100 kohm)
HIGH_PHA = (95.0, 1e4)   # phase anchors at 10 kHz and 100 kHz (owner 2026-11-28: 95 ohm .. 10 kohm)
BODY_MAX = 0x1FA0        # REF-FIT BODY_MAX = LC1020E tools/lc1020e.py BODY_MAX (staging 0x2001E000 + 0x40 header)
SEC_META, SEC_GAIN = 0, 1
GAIN_LEN = 6 * (12 + 32 * 8 + 8 * 8)       # 1992
COMPS = ('mag', 'pha')


# ---------------------------------------------------------------------------------------------
# numerics: weighted linear least squares by pivoted Householder QR
# ---------------------------------------------------------------------------------------------

class Sol(object):
    """ocal_fit.py 7b963a3 Sol. Result of wls(): x, ident (per column: unit vector in the row space), rank, h
    (leverage per row), wr (weighted residual per row), nrows."""


def _back(cols, rank, rhs):
    """ocal_fit.py 7b963a3 _back. Solve R11 y = rhs for the upper triangle R11 held in cols[j][i] (i <= j <
    rank)."""
    y = [0.0] * rank
    for i in range(rank - 1, -1, -1):
        s = rhs[i]
        for j in range(i + 1, rank):
            s -= cols[j][i] * y[j]
        y[i] = s / cols[i][i]
    return y


def wls(rows, n):
    """ocal_fit.py 7b963a3 wls. Weighted least squares of rows = [([(col, coef), ...], rhs, weight), ...] over n
    unknowns. Rows are scaled by sqrt(weight), columns to unit norm, then Householder QR with column pivoting.
    Free (rank-deficient) unknowns are set 0 in the returned basic solution x; ident[j] is True when the unit
    vector of unknown j is in the row space (unique value). h[i] is the leverage of row i, wr[i] = sqrt(weight)
    * (rhs - A x) the weighted residual."""
    m = len(rows)
    cols = [[0.0] * m for _ in range(n)]
    b = [0.0] * m
    for i, (coef, rhs, wt) in enumerate(rows):
        s = math.sqrt(wt)
        for j, v in coef:
            cols[j][i] += s * v
        b[i] = s * rhs
    scale = []
    for j in range(n):
        nrm = math.sqrt(sum(v * v for v in cols[j]))
        if nrm > 0.0:
            cols[j] = [v / nrm for v in cols[j]]
        else:
            nrm = 1.0
        scale.append(nrm)
    scaled = [c[:] for c in cols]               # untouched copy, for the leverages
    perm = list(range(n))
    rank = 0
    first = 0.0
    for k in range(min(m, n)):
        best, bj = -1.0, k
        for j in range(k, n):
            s = sum(v * v for v in cols[j][k:])
            if s > best:
                best, bj = s, j
        nk = math.sqrt(best)
        if k == 0:
            first = nk
        if first <= 0.0 or nk <= RANK_TOL * first:
            break
        cols[k], cols[bj] = cols[bj], cols[k]
        perm[k], perm[bj] = perm[bj], perm[k]
        x = cols[k]
        alpha = -math.copysign(nk, x[k])
        v = x[k:]
        v[0] -= alpha
        vv = sum(t * t for t in v)
        cnt = len(v)
        for col in cols[k + 1:] + [b]:           # b is transformed with the columns
            d = 2.0 * sum(v[i] * col[k + i] for i in range(cnt)) / vv
            if d != 0.0:
                for i in range(cnt):
                    col[k + i] -= d * v[i]
        x[k] = alpha
        for i in range(k + 1, m):
            x[i] = 0.0
        rank += 1
    sol = Sol()
    sol.rank = rank
    sol.nrows = m
    yb = _back(cols, rank, b[:rank]) if rank else []
    sol.x = [0.0] * n
    for k in range(rank):
        sol.x[perm[k]] = yb[k] / scale[perm[k]]
    # null space: for each free unknown f the vector (-R11^-1 R12 e_f, e_f), orthonormalised
    basis = []
    for f in range(rank, n):
        zb = _back(cols, rank, [-cols[f][i] for i in range(rank)]) if rank else []
        v = zb + [0.0] * (n - rank)
        v[f] = 1.0
        for _ in range(2):
            for u in basis:
                d = sum(p * q for p, q in zip(u, v))
                v = [p - d * q for p, q in zip(v, u)]
        nv = math.sqrt(sum(t * t for t in v))
        basis.append([t / nv for t in v])
    sol.ident = [True] * n
    for k in range(n):
        if sum(u[k] * u[k] for u in basis) > NULL_TOL * NULL_TOL:
            sol.ident[perm[k]] = False
    # leverages: q = R11^-T a_i, h = |q|^2
    sol.h = []
    for i in range(m):
        q = []
        for j in range(rank):
            s = scaled[perm[j]][i]
            for t in range(j):
                s -= cols[j][t] * q[t]
            q.append(s / cols[j][j])
        sol.h.append(sum(t * t for t in q))
    sol.wr = []
    for coef, rhs, wt in rows:
        r = rhs - sum(sol.x[j] * v for j, v in coef)
        sol.wr.append(math.sqrt(wt) * r)
    return sol


# ---------------------------------------------------------------------------------------------
# factors, bounds, packing
# ---------------------------------------------------------------------------------------------

def _f32(x):
    """ocal_fit.py 7b963a3 _f32. Round x to float32 (OverflowError when it does not fit)."""
    return struct.unpack('<f', struct.pack('<f', x))[0]


def factor_in_bounds(re, im):
    """ocal_fit.py 7b963a3 factor_in_bounds. The value rules for one factor: finite float32, 0.25 <= re^2 + im^2
    <= 4, re > 0 and 4 re^2 >= re^2 + im^2."""
    try:
        r, i = _f32(re), _f32(im)
    except (OverflowError, struct.error):
        return False
    if not (math.isfinite(r) and math.isfinite(i)):
        return False
    s = r * r + i * i
    return 0.25 <= s <= 4.0 and r > 0.0 and 4.0 * r * r >= s


def _cexp(lm, lp):
    """ocal_fit.py 7b963a3 _cexp. exp(lm) * (cos lp + j sin lp); an overflow gives an infinite real part (fails
    the bounds)."""
    try:
        m = math.exp(lm)
    except OverflowError:
        return complex(float('inf'), 0.0)
    return complex(m * math.cos(lp), m * math.sin(lp))


class Factors(object):
    """ocal_fit.py 7b963a3 Factors. zeta[32] (index 8*c8 + c6), nu[8] and the four masks; default: all (1, 0),
    masks 0."""

    def __init__(self):
        self.zeta = [complex(1.0, 0.0) for _ in range(32)]
        self.nu = [complex(1.0, 0.0) for _ in range(8)]
        self.zmag = self.zpha = self.nmag = self.npha = 0

    def product(self, c8, c6, c5):
        """zeta * nu of the cell when all four bits are set, else None."""
        i = 8 * c8 + c6
        if (self.zmag >> i) & 1 and (self.zpha >> i) & 1 and (self.nmag >> c5) & 1 and (self.npha >> c5) & 1:
            return self.zeta[i] * self.nu[c5]
        return None

    def missing(self, c8, c6, c5):
        """Names of the bits the cell lacks."""
        i = 8 * c8 + c6
        out = []
        if not (self.zmag >> i) & 1:
            out.append('zeta magnitude')
        if not (self.zpha >> i) & 1:
            out.append('zeta phase')
        if not (self.nmag >> c5) & 1:
            out.append('nu magnitude')
        if not (self.npha >> c5) & 1:
            out.append('nu phase')
        return out


def gain_section(fits):
    """ocal_fit.py 7b963a3 gain_section. The GAIN section (id 1, length 1992) with its 4-byte header from fits, a
    dict fi -> FreqFit (absent frequencies get masks 0). A factor with neither bit is written (1.0, 0.0)."""
    body = b''
    for fi in range(6):
        ff = fits.get(fi)
        f = ff.out if ff is not None else Factors()
        body += struct.pack('<IIBBH', f.zmag, f.zpha, f.nmag, f.npha, 0)
        for i in range(32):
            z = f.zeta[i] if ((f.zmag | f.zpha) >> i) & 1 else complex(1.0, 0.0)
            body += struct.pack('<ff', z.real, z.imag)
        for c in range(8):
            z = f.nu[c] if ((f.nmag | f.npha) >> c) & 1 else complex(1.0, 0.0)
            body += struct.pack('<ff', z.real, z.imag)
    if len(body) != GAIN_LEN:
        raise ValueError('GAIN body is %d bytes, not %d' % (len(body), GAIN_LEN))
    return struct.pack('<HH', SEC_GAIN, GAIN_LEN) + body


def validate_gain_section(sec):
    """ocal_fit.py 7b963a3 validate_gain_section. The GAIN rules on a packed section (with header): structure, pad
    0, and for every factor with a bit set the bounds. Raises ValueError naming the frequency and factor."""
    if len(sec) != 4 + GAIN_LEN or struct.unpack_from('<HH', sec, 0) != (SEC_GAIN, GAIN_LEN):
        raise ValueError('GAIN section: wrong header or length')
    for fi in range(6):
        base = 4 + fi * 332
        zm, zp, nm, npa, pad = struct.unpack_from('<IIBBH', sec, base)
        if pad:
            raise ValueError('GAIN fi %d: pad is not 0' % fi)
        for i in range(32):
            if ((zm | zp) >> i) & 1:
                re, im = struct.unpack_from('<ff', sec, base + 12 + 8 * i)
                if not factor_in_bounds(re, im):
                    raise ValueError('GAIN fi %d: zeta[%d] (%g, %g) outside the value bounds' % (fi, i, re, im))
        for c in range(8):
            if ((nm | npa) >> c) & 1:
                re, im = struct.unpack_from('<ff', sec, base + 12 + 256 + 8 * c)
                if not factor_in_bounds(re, im):
                    raise ValueError('GAIN fi %d: nu[%d] (%g, %g) outside the value bounds' % (fi, c, re, im))


def _section(sid, body):
    """ocal_fit.py 7b963a3 _section. {id u16, length u16} + body."""
    return struct.pack('<HH', sid, len(body)) + body


def build_body(gain=None, meta=None):
    """ocal_fit.py 7b963a3 build_body for META and GAIN only (decision D1). The record body: the sections given,
    ascending ids, each checked by the value rules above. gain: the bytes of gain_section(); meta: (time u32, note
    str <= 28 ASCII). A section left None is absent."""
    out = b''
    if meta is not None:
        t, note = meta
        raw = note.encode('ascii')
        if not 0 <= t <= 0xFFFFFFFF or len(raw) > 28:
            raise ValueError('META: time must be a u32 and the note at most 28 ASCII characters')
        out += _section(SEC_META, struct.pack('<I', t) + raw + b'\0' * (28 - len(raw)))
    if gain is not None:
        validate_gain_section(gain)
        out += gain
    if len(out) > BODY_MAX:
        raise ValueError('body of %d bytes exceeds the staging buffer room of %d' % (len(out), BODY_MAX))
    return out


# ---------------------------------------------------------------------------------------------
# run file
# ---------------------------------------------------------------------------------------------

class Win(object):
    """ocal_fit.py 7b963a3 Win. One window of the run file, validated."""

    def __init__(self, d, resistors):
        try:
            self.fi, self.level = int(d['fi']), int(d['level'])
            self.c5, self.c6, self.c8 = int(d['c5']), int(d['c6']), int(d['c8'])
            self.z = complex(float(d['znom_re']), float(d['znom_im']))
            self.av, self.ai = float(d['a_v']), float(d['a_i'])
            self.s2v, self.s2i = float(d['sigma2_v']), float(d['sigma2_i'])
            self.auto = bool(d.get('autoranged', False))
            self.target = d['target']
            self.ins = int(d.get('insertion', 0))
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError('window %r: %s' % (d, e))
        if not (0 <= self.fi <= 5 and self.level >= 0 and 0 <= self.c5 <= 7 and 0 <= self.c6 <= 7
                and 0 <= self.c8 <= 3):
            raise ValueError('window %r: fi 0..5, level >= 0, c5 0..7, c6 0..7, c8 0..3' % (d,))
        vals = (self.z.real, self.z.imag, self.av, self.ai, self.s2v, self.s2i)
        if not all(math.isfinite(v) for v in vals) or self.av <= 0 or self.ai <= 0 or self.s2v < 0 or self.s2i < 0:
            raise ValueError('window %r: finite values, amplitudes > 0, variances >= 0' % (d,))
        if self.target not in ('short', 'open') and self.target not in resistors:
            raise ValueError('window %r: unknown target' % (d,))
        if self.target != 'short' and self.z == 0:
            raise ValueError('window %r: Znom is 0' % (d,))
        self.var = self.s2v / (self.av * self.av) + self.s2i / (self.ai * self.ai)
        if self.target not in ('short', 'open') and not self.var > 0.0:
            raise ValueError('window %r: zero variance gives no weight' % (d,))


def parse_run(run):
    """ocal_fit.py 7b963a3 parse_run. (resistors {name: (value, uncertainty)}, windows [Win]) from the run
    dict."""
    res = {}
    for name, r in run.get('resistors', {}).items():
        v, u = float(r['value']), float(r['uncertainty'])
        if name in ('short', 'open') or not (math.isfinite(v) and v > 0 and math.isfinite(u) and u > 0):
            raise ValueError('resistor %r: value > 0, uncertainty > 0, name not short / open' % name)
        res[name] = (v, u)
    return res, [Win(d, res) for d in run.get('windows', [])]


# ---------------------------------------------------------------------------------------------
# the fit of one frequency
# ---------------------------------------------------------------------------------------------

class FreqFit(object):
    """ocal_fit.py 7b963a3 FreqFit. Result of one frequency: ok, reasons (why masks are 0), raw (identified
    Factors before the bounds), out (Factors written), pass1 (Factors of the first fit or None), the residual
    ratios, anchors, terminals, steps, failing cells, bound violations, ranks."""

    def __init__(self, fi):
        self.fi = fi
        self.ok = False
        self.reasons = []
        self.raw = Factors()
        self.out = Factors()
        self.pass1 = None
        self.resid = {}
        self.anchors = {}
        self.terminal = {}
        self.steps = {}
        self.bad_cells = []
        self.violations = []
        self.rank = {}
        self.nwin = 0
        self.partial = False
        self.vendor_cells = []      # partial fit (revision 11): autoranged cells left on the vendor path
        self.notes = []             # partial fit: the residual ratios above RESID_K (reported, not blocking)
        self.after = []             # partial fit: per autoranged window, ln |F Znom| / arg against its anchor


def _anchor_ok(r, lim):
    """ocal_fit.py 7b963a3 _anchor_ok. r inside lim = (lo, hi) with a relative slack of 1e-9."""
    return lim[0] * (1 - 1e-9) <= r <= lim[1] * (1 + 1e-9)


def _anchors(fi, resistors, targets, zs, yo, dzs):
    """ocal_fit.py 7b963a3 _anchors. Anchor rows for the resistors in targets: {'mag': [...], 'pha': [...]} of
    dicts with target, value, sigma, dropped, resid."""
    hz = FREQ_HZ[fi]
    w = 2.0 * math.pi * hz
    high = hz >= 5000.0
    out = {'mag': [], 'pha': []}
    for t in sorted(targets):
        r, u = resistors[t]
        za = zs + 1.0 / (1.0 / r + yo)
        if za == 0:
            raise ValueError('anchor of %s is 0 ohm' % t)
        sm = math.sqrt(u * u + (dzs / r) ** 2)
        sp = math.sqrt(PHASE_FLOOR ** 2 + (w * PARA_L / r) ** 2 + (w * r * PARA_C) ** 2 + (dzs / r) ** 2)
        if _anchor_ok(r, HIGH_MAG if high else LOW_MAG):
            out['mag'].append({'target': t, 'value': math.log(abs(za)), 'sigma': sm, 'dropped': False, 'resid': None})
        if _anchor_ok(r, HIGH_PHA if high else LOW_PHA):
            out['pha'].append({'target': t, 'value': math.atan2(za.imag, za.real), 'sigma': sp, 'dropped': False, 'resid': None})
    return out


def _terminal(shorts, opens, factor_fn):
    """ocal_fit.py 7b963a3 _terminal. Zs, Yo, dZs and notes from the short / open windows, each referred back by
    factor_fn(window) (a complex zeta*nu or None = not identified, taken as 1)."""
    notes = []

    def fac(w):
        f = factor_fn(w)
        if f is None:
            notes.append('%s window cell c8=%d c6=%d c5=%d not referred (factor not identified)' % (w.target, w.c8, w.c6, w.c5))
            return complex(1.0, 0.0)
        return f
    zs, dzs = complex(0.0, 0.0), 0.0
    if shorts:
        ref = [(w.ins, w.z * fac(w)) for w in shorts]
        zs = sum(v for _, v in ref) / len(ref)
        means = []
        for ins in sorted({i for i, _ in ref}):
            vs = [v for i, v in ref if i == ins]
            means.append(sum(vs) / len(vs))
        dzs = max(abs(a - b) for a in means for b in means) / 2.0
    yo = complex(0.0, 0.0)
    if opens:
        ref = [(1.0 / w.z) / fac(w) for w in opens]
        yo = sum(ref) / len(ref)
    return zs, yo, dzs, notes


def _columns(res, gauge):
    """ocal_fit.py 7b963a3 _columns. Unknown index per key: ('x', resistor), ('z', 8*c8 + c6), ('n', c5) for c5
    != gauge."""
    cols = {}
    for w in res:
        keys = [('x', w.target), ('z', 8 * w.c8 + w.c6)]
        if w.c5 != gauge:
            keys.append(('n', w.c5))
        for k in keys:
            if k not in cols:
                cols[k] = len(cols)
    return cols


def _rows(comp, res, cols, gauge, anchors):
    """ocal_fit.py 7b963a3 _rows. Window rows (in the order of res) followed by the active anchor rows."""
    rows = []
    for w in res:
        co = [(cols[('x', w.target)], 1.0), (cols[('z', 8 * w.c8 + w.c6)], -1.0)]
        if w.c5 != gauge:
            co.append((cols[('n', w.c5)], -1.0))
        v = math.log(abs(w.z)) if comp == 'mag' else math.atan2(w.z.imag, w.z.real)
        rows.append((co, v, 1.0 / w.var))
    for a in anchors:
        if not a['dropped']:
            rows.append(([(cols[('x', a['target'])], 1.0)], a['value'], 1.0 / (a['sigma'] ** 2)))
    return rows


def _solve_comp(comp, res, cols, gauge, anchors, reject):
    """ocal_fit.py 7b963a3 _solve_comp. Solve one component; with reject the worst anchor beyond ANCHOR_K sigma is
    dropped and the fit repeated until none is. Returns the Sol (rows: windows, then active anchors)."""
    while True:
        sol = wls(_rows(comp, res, cols, gauge, anchors), len(cols))
        active = [a for a in anchors if not a['dropped']]
        for k, a in enumerate(active):
            a['resid'] = sol.wr[len(res) + k]
        if not reject or not active:
            return sol
        worst = max(active, key=lambda a: abs(a['resid']))
        if abs(worst['resid']) <= ANCHOR_K:
            return sol
        worst['dropped'] = True


def _factors_from(cols, gauge, sols, c5s):
    """ocal_fit.py 7b963a3 _factors_from. Raw Factors (identified values only) from the two solutions."""
    f = Factors()
    sm, sp = sols['mag'], sols['pha']
    for i in range(32):
        j = cols.get(('z', i))
        if j is None:
            continue
        mi, pi = sm.ident[j], sp.ident[j]
        f.zeta[i] = _cexp(sm.x[j] if mi else 0.0, sp.x[j] if pi else 0.0)
        f.zmag |= int(mi) << i
        f.zpha |= int(pi) << i
    for c in c5s:
        if c == gauge:
            f.nmag |= 1 << c
            f.npha |= 1 << c
            continue
        j = cols[('n', c)]
        mi, pi = sm.ident[j], sp.ident[j]
        f.nu[c] = _cexp(sm.x[j] if mi else 0.0, sp.x[j] if pi else 0.0)
        f.nmag |= int(mi) << c
        f.npha |= int(pi) << c
    return f


def _ratio(obs, exp):
    """ocal_fit.py 7b963a3 _ratio. sqrt(obs / exp) with the empty case defined: 0 when both vanish, infinity when
    only exp does."""
    if exp < 1e-6:
        return 0.0 if obs < 1e-6 else float('inf')
    return math.sqrt(obs / exp)


def _residuals(sols, res):
    """ocal_fit.py 7b963a3 _residuals. Residual ratios per component: {'all': r, 'levels': {level: r}} over the
    window rows."""
    out = {}
    for comp in COMPS:
        sol = sols[comp]
        acc = {}
        for k, w in enumerate(res):
            o = acc.setdefault(w.level, [0.0, 0.0])
            o[0] += sol.wr[k] ** 2
            o[1] += 1.0 - min(sol.h[k], 1.0)
        to = sum(a[0] for a in acc.values())
        te = sum(a[1] for a in acc.values())
        out[comp] = {'all': _ratio(to, te), 'levels': {l: _ratio(a[0], a[1]) for l, a in sorted(acc.items())}}
    return out


def _steps(f):
    """ocal_fit.py 7b963a3 _steps. Steps between neighbouring codes of the identified factors (zeta along c6 and
    c8, nu along c5): largest |ln magnitude ratio| and largest phase difference in degrees."""
    pairs = []
    for c8 in range(4):
        for c6 in range(8):
            if c6 < 7:
                pairs.append((8 * c8 + c6, 8 * c8 + c6 + 1, 'z'))
            if c8 < 3:
                pairs.append((8 * c8 + c6, 8 * (c8 + 1) + c6, 'z'))
    pairs += [(c, c + 1, 'n') for c in range(7)]
    mags, phas = [], []
    for a, b, kind in pairs:
        if kind == 'z':
            ok = all((f.zmag >> i) & 1 and (f.zpha >> i) & 1 for i in (a, b))
            za, zb = f.zeta[a], f.zeta[b]
        else:
            ok = all((f.nmag >> i) & 1 and (f.npha >> i) & 1 for i in (a, b))
            za, zb = f.nu[a], f.nu[b]
        if ok:
            mags.append(abs(math.log(abs(zb) / abs(za))))
            q = zb / za
            phas.append(abs(math.degrees(math.atan2(q.imag, q.real))))
    mm, mp = (max(mags), max(phas)) if mags else (0.0, 0.0)
    return {'n': len(mags), 'max_mag': mm, 'max_phase_deg': mp,
            'little': bool(mags) and mm < 1e-3 and mp < 0.05}


def fit_frequency(fi, resistors, wins, partial=False):
    """ocal_fit.py 7b963a3 fit_frequency. Fit one frequency from its windows; see the module docstring. partial
    (OWN_CAL_DESIGN R11.2, the quick calibration): an autoranged cell without its four bits does not block the
    frequency; it is listed in vendor_cells (the firmware gives it the vendor path) and the frequency is written
    when one cell has all four."""
    ff = FreqFit(fi)
    ff.partial = bool(partial)
    res = [w for w in wins if w.target not in ('short', 'open')]
    shorts = [w for w in wins if w.target == 'short']
    opens = [w for w in wins if w.target == 'open']
    ff.nwin = len(res)
    if not res:
        ff.reasons.append('no resistor windows')
        return ff
    count = {}
    for w in res:
        count[w.c5] = count.get(w.c5, 0) + 1
    gauge = min(count, key=lambda c: (-count[c], c))
    cols = _columns(res, gauge)
    c5s = sorted(count)
    targets = {w.target for w in res}
    if shorts or opens:
        zs, yo, dzs, notes = _terminal(shorts, opens, lambda w: 1.0 + 0j)
        anc = _anchors(fi, resistors, targets, zs, yo, dzs)
        sols = {c: _solve_comp(c, res, cols, gauge, anc[c], False) for c in COMPS}
        ff.pass1 = _factors_from(cols, gauge, sols, c5s)
        zs, yo, dzs, notes = _terminal(shorts, opens, lambda w: ff.pass1.product(w.c8, w.c6, w.c5))
        ff.terminal = {'zs': [zs.real, zs.imag], 'yo': [yo.real, yo.imag], 'dzs': dzs, 'notes': notes}
    else:
        zs = yo = complex(0.0, 0.0)
        dzs = 0.0
    anc = _anchors(fi, resistors, targets, zs, yo, dzs)
    sols = {c: _solve_comp(c, res, cols, gauge, anc[c], True) for c in COMPS}
    ff.anchors = {c: [dict(a) for a in anc[c]] for c in COMPS}
    ff.rank = {c: [sols[c].rank, len(cols)] for c in COMPS}
    ff.raw = _factors_from(cols, gauge, sols, c5s)
    ff.resid = _residuals(sols, res)
    ff.steps = _steps(ff.raw)
    # value bounds: a factor outside clears both its bits (value stays (1, 0))
    out = Factors()
    r = ff.raw
    for i in range(32):
        if not ((r.zmag | r.zpha) >> i) & 1:
            continue
        z = r.zeta[i]
        if factor_in_bounds(z.real, z.imag):
            out.zeta[i] = z
            out.zmag |= r.zmag & (1 << i)
            out.zpha |= r.zpha & (1 << i)
        else:
            ff.violations.append({'kind': 'zeta', 'index': i, 're': z.real, 'im': z.imag})
    for c in range(8):
        if not ((r.nmag | r.npha) >> c) & 1:
            continue
        z = r.nu[c]
        if factor_in_bounds(z.real, z.imag):
            out.nu[c] = z
            out.nmag |= r.nmag & (1 << c)
            out.npha |= r.npha & (1 << c)
        else:
            ff.violations.append({'kind': 'nu', 'index': c, 're': z.real, 'im': z.imag})
    # all-or-nothing: residuals, then the autoranged cells (partial: the residuals are notes, R11.2 item 3)
    for comp in COMPS:
        txt = []
        if ff.resid[comp]['all'] > RESID_K:
            txt.append('%s residual ratio %.3g > %g over the frequency' % (comp, ff.resid[comp]['all'], RESID_K))
        for lv, v in ff.resid[comp]['levels'].items():
            if v > RESID_K:
                txt.append('%s residual ratio %.3g > %g at level %d' % (comp, v, RESID_K, lv))
        (ff.notes if partial else ff.reasons).extend(txt)
    autos = sorted({(w.c8, w.c6, w.c5) for w in res if w.auto})
    if not autos:
        ff.reasons.append('no autoranged cell in the run')
    for (c8, c6, c5) in autos:
        miss = out.missing(c8, c6, c5)
        if miss and partial:
            ff.vendor_cells.append({'cell': [c8, c6, c5], 'missing': miss,
                                    'parts': sorted({w.target for w in res if w.auto and (w.c8, w.c6, w.c5) == (c8, c6, c5)})})
        elif miss:
            ff.bad_cells.append({'cell': [c8, c6, c5], 'missing': miss})
            ff.reasons.append('autoranged cell c8=%d c6=%d c5=%d lacks %s' % (c8, c6, c5, ', '.join(miss)))
    if partial and autos and len(ff.vendor_cells) == len(autos):
        ff.reasons.append('no autoranged cell has all four bits')
    if partial:
        av = {a['target']: a['value'] for a in anc['mag']}
        ap = {a['target']: a['value'] for a in anc['pha']}
        for w in res:
            f = out.product(w.c8, w.c6, w.c5) if w.auto else None
            if f is None or w.target not in av or w.target not in ap:
                continue
            z = f * w.z
            ff.after.append({'target': w.target, 'cell': [w.c8, w.c6, w.c5],
                             'mag_ppm': (math.log(abs(z)) - av[w.target]) * 1e6,
                             'pha_urad': (math.atan2(z.imag, z.real) - ap[w.target]) * 1e6})
    ff.ok = not ff.reasons
    ff.out = out if ff.ok else Factors()
    return ff


class RunFit(object):
    """ocal_fit.py 7b963a3 RunFit. fits: dict fi -> FreqFit for the frequencies that have windows."""

    def __init__(self):
        self.fits = {}


def fit_run(run):
    """ocal_fit.py 7b963a3 fit_run. Fit every frequency of a run dict (see the module docstring); a run whose plan
    has neighbours other than true (the quick calibration, OWN_CAL_DESIGN revision 11: 'c5' or false) is fitted in
    partial mode."""
    resistors, wins = parse_run(run)
    partial = run.get('collector', {}).get('plan', {}).get('neighbours', True) is not True
    rf = RunFit()
    for fi in range(6):
        w = [x for x in wins if x.fi == fi]
        if w:
            rf.fits[fi] = fit_frequency(fi, resistors, w, partial)
    return rf


# ---------------------------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------------------------

def _jf(x):
    """ocal_fit.py 7b963a3 _jf. JSON-safe number: None for inf / nan, else x."""
    return None if isinstance(x, float) and not math.isfinite(x) else x


def report_dict(rf):
    """ocal_fit.py 7b963a3 report_dict. The report as a JSON-able dict, per frequency index."""
    out = {}
    for fi, ff in sorted(rf.fits.items()):
        out[str(fi)] = {
            'hz': FREQ_HZ[fi], 'ok': ff.ok, 'reasons': ff.reasons, 'resistor_windows': ff.nwin,
            'rank': ff.rank,
            'identified': {'zeta_mag': ff.raw.zmag, 'zeta_pha': ff.raw.zpha, 'nu_mag': ff.raw.nmag, 'nu_pha': ff.raw.npha},
            'written': {'zeta_mag': ff.out.zmag, 'zeta_pha': ff.out.zpha, 'nu_mag': ff.out.nmag, 'nu_pha': ff.out.npha},
            'residual_ratio': {c: {'all': _jf(ff.resid[c]['all']),
                                   'levels': {str(l): _jf(v) for l, v in ff.resid[c]['levels'].items()}}
                               for c in ff.resid},
            'anchors': {c: [{'target': a['target'], 'sigma': a['sigma'], 'dropped': a['dropped'],
                             'resid_sigma': _jf(a['resid'])} for a in ff.anchors[c]] for c in ff.anchors},
            'terminal': ff.terminal, 'steps': ff.steps, 'bad_cells': ff.bad_cells, 'bound_violations': ff.violations,
            'partial': ff.partial, 'vendor_cells': ff.vendor_cells, 'notes': ff.notes, 'after': ff.after,
        }
    return out


def report_text(rf):
    """ocal_fit.py 7b963a3 report_text. The report as text lines."""
    lines = []
    for fi, ff in sorted(rf.fits.items()):
        lines.append('fi %d (%g Hz): %s, %d resistor windows' % (fi, FREQ_HZ[fi], 'GAIN written' if ff.ok else 'masks 0', ff.nwin))
        for r in ff.reasons:
            lines.append('  blocked: ' + r)
        for v in ff.vendor_cells:
            lines.append('  vendor path: cell c8=%d c6=%d c5=%d (%s) lacks %s'
                         % (tuple(v['cell']) + (', '.join(v['parts']), ', '.join(v['missing']))))
        for n in ff.notes:
            lines.append('  note (not blocking, quick calibration): ' + n)
        for a in ff.after:
            lines.append('  after: %s in cell c8=%d c6=%d c5=%d: %+.0f ppm, %+.0f urad against its anchor'
                         % ((a['target'],) + tuple(a['cell']) + (a['mag_ppm'], a['pha_urad'])))
        for c in ff.rank:
            lines.append('  %s system rank %d of %d unknowns; residual ratio %.3g; levels %s; anchors dropped %s'
                         % (c, ff.rank[c][0], ff.rank[c][1], ff.resid[c]['all'],
                            ', '.join('%d:%.3g' % (l, v) for l, v in ff.resid[c]['levels'].items()),
                            [a['target'] for a in ff.anchors[c] if a['dropped']] or 'none'))
        lines.append('  identified masks zeta mag %08X pha %08X, nu mag %02X pha %02X; written %08X %08X %02X %02X'
                     % (ff.raw.zmag, ff.raw.zpha, ff.raw.nmag, ff.raw.npha, ff.out.zmag, ff.out.zpha, ff.out.nmag, ff.out.npha))
        for v in ff.violations:
            lines.append('  bound violation: %s[%d] = (%g, %g), bits cleared' % (v['kind'], v['index'], v['re'], v['im']))
        if ff.terminal:
            lines.append('  Zs %s ohm, Yo %s S, dZs %g' % (ff.terminal['zs'], ff.terminal['yo'], ff.terminal['dzs']))
            for n in ff.terminal['notes']:
                lines.append('    ' + n)
        s = ff.steps
        lines.append('  steps over %d neighbour pairs: max %.3g in magnitude, %.3g deg%s'
                     % (s['n'], s['max_mag'], s['max_phase_deg'], '; the correction changes little' if s['little'] else ''))
    return '\n'.join(lines)


def sections_from_run(run, gain):
    """ocal_fit.py 7b963a3 sections_from_run for META and GAIN only (decision D1). Keyword arguments for
    build_body from the run's optional meta and the GAIN bytes; a run with a "sections" key (constants of other
    sections) is refused, the wizard writes META + GAIN only."""
    if run.get('sections'):
        raise ValueError('the RUNFILE carries sections %s: the quick calibration writes META + GAIN only (D1)'
                         % sorted(run['sections']))
    kw = {'gain': gain}
    if 'meta' in run:
        kw['meta'] = (int(run['meta']['time']), str(run['meta'].get('note', '')))
    return kw


# ---------------------------------------------------------------------------------------------
# the Companion's own units (new; WIZARD_DESIGN 3.3, 5.1, 5.2, P5)
# ---------------------------------------------------------------------------------------------

def body_for(run, rf):
    """The record body of the quick calibration: META + GAIN only (D1), as REF-FIT main writes it for a quick
    RUNFILE (build_body(**sections_from_run(run, gain_section(rf.fits)))), then the Companion's host checks of OCD
    2.4 (devices.lc1020e.validate_body). Raises ValueError or lc.OcalValidationError."""
    body = build_body(**sections_from_run(run, gain_section(rf.fits)))
    lc.validate_body(body)
    return body


def written_frequencies(rf):
    """The frequency indices whose GAIN entry is written (FreqFit.ok)."""
    return [fi for fi, ff in sorted(rf.fits.items()) if ff.ok]


def auto_cells(run):
    """{fi: set of (c8, c6, c5)} of the autoranged resistor windows of a RUNFILE."""
    _res, wins = parse_run(run)
    out = {}
    for w in wins:
        if w.auto and w.target not in ('short', 'open'):
            out.setdefault(w.fi, set()).add((w.c8, w.c6, w.c5))
    return out


def drop_cells(rf, cells, run):
    """WIZARD_DESIGN 5.2: a copy of rf with the zeta magnitude and phase bits of the named cells cleared, cells =
    {fi: set of (c8, c6)}; the nu bits of a c5 are cleared when no written autoranged cell of the run (one whose
    four bits stay set) uses that c5; a frequency with no written cell left gets masks 0 (ok False, the reason
    named). The run gives the autoranged cells (the fit does not keep them)."""
    out = copy.deepcopy(rf)
    autos = auto_cells(run)
    for fi, ff in out.fits.items():
        drop = set(cells.get(fi, ()))
        if not ff.ok or not drop:
            continue
        f = ff.out
        for (c8, c6) in drop:
            i = 8 * c8 + c6
            f.zmag &= ~(1 << i)
            f.zpha &= ~(1 << i)
            f.zeta[i] = complex(1.0, 0.0)
        written = [c for c in sorted(autos.get(fi, ())) if f.product(*c) is not None]
        used = {c[2] for c in written}
        for c5 in range(8):
            if c5 not in used and ((f.nmag | f.npha) >> c5) & 1:
                f.nmag &= ~(1 << c5)
                f.npha &= ~(1 << c5)
                f.nu[c5] = complex(1.0, 0.0)
        if not written:
            ff.reasons.append('every autoranged cell left on the vendor path by the write rule of your references')
            ff.ok = False
            ff.out = Factors()
        ff.after = [a for a in ff.after if f.product(*a['cell']) is not None] if ff.ok else []
    return out


@dataclass
class ResultRow:
    """One line of the result page (P5): a reference at one frequency."""
    part: str
    fi: int
    hz: int
    value: float
    before: float | None        # relative error of the displayed |Z| before (|Z_disp| / value - 1), None unknown
    before_theta: float | None  # displayed theta in degrees
    after: float | None         # expected relative error after (exp(ln |F Z_nom| - anchor) - 1), None unknown
    corrected: bool
    reason: str


def _hz_text(hz):
    return ('%g kHz' % (hz / 1000.0)) if hz >= 1000 else ('%g Hz' % hz)


def _ohm_text(v):
    if v >= 1e6:
        return '%g MOhm' % (v / 1e6)
    if v >= 1e3:
        return '%g kOhm' % (v / 1e3)
    return '%g Ohm' % v


def _limits_text(fi):
    """The anchor limits at frequency index fi in words."""
    if FREQ_HZ[fi] >= 5000.0:
        return 'magnitude %s .. %s, phase %s .. %s' % (_ohm_text(HIGH_MAG[0]), _ohm_text(HIGH_MAG[1]),
                                                     _ohm_text(HIGH_PHA[0]), _ohm_text(HIGH_PHA[1]))
    return 'magnitude %s .. %s, phase up to %s' % (_ohm_text(LOW_MAG[0]), _ohm_text(LOW_MAG[1]), _ohm_text(LOW_PHA[1]))


def _no_anchor(value, fi):
    """The parts of the anchor rule a reference of this value fails at fi: [] when it anchors both."""
    high = FREQ_HZ[fi] >= 5000.0
    out = []
    if not _anchor_ok(value, HIGH_MAG if high else LOW_MAG):
        out.append('magnitude')
    if not _anchor_ok(value, HIGH_PHA if high else LOW_PHA):
        out.append('phase')
    return out


def plain_result(run, rf, before):
    """Per (part, fi) of the run's resistors: the before error from `before` {(part, fi): (|Z| displayed, theta
    degrees)}, the expected after error from FreqFit.after, and whether the part's autoranged cell is corrected,
    with the reason in words when it is not. Rows ordered by part (the run's order) then frequency 60, 100, 120,
    1000, 10000, 100000 Hz."""
    resistors, wins = parse_run(run)
    order = sorted(range(6), key=lambda f: FREQ_HZ[f])
    rows = []
    for name, (value, _u) in resistors.items():
        for fi in order:
            hz = int(FREQ_HZ[fi])
            disp = before.get((name, fi))
            b = (disp[0] / value - 1.0) if disp is not None and math.isfinite(disp[0]) else None
            bt = disp[1] if disp is not None else None
            ff = rf.fits.get(fi)
            mine = [w for w in wins if w.fi == fi and w.target == name and w.auto]
            if ff is None or not mine:
                rows.append(ResultRow(name, fi, hz, value, b, bt, None, False,
                                      'no reading of this part at this frequency'))
                continue
            cell = [mine[-1].c8, mine[-1].c6, mine[-1].c5]
            aft = [a for a in ff.after if a['target'] == name and a['cell'] == cell]
            if ff.ok and ff.out.product(*cell) is not None:
                after = math.expm1(aft[-1]['mag_ppm'] * 1e-6) if aft else None
                why = '' if aft else 'corrected; no expected figure (this reference is not an anchor here)'
                rows.append(ResultRow(name, fi, hz, value, b, bt, after, True, why))
                continue
            if not ff.ok:
                why = 'this frequency is not written: ' + '; '.join(ff.reasons)
            else:
                miss = ff.out.missing(*cell)
                why = 'keeps the factory correction: its cell lacks %s' % ', '.join(miss)
                fail = _no_anchor(value, fi)
                if fail:
                    why += ' (a %s reference gives no %s anchor at %s: %s)' % (
                        _ohm_text(value), ' or '.join(fail), _hz_text(hz), _limits_text(fi))
            rows.append(ResultRow(name, fi, hz, value, b, bt, None, False, why))
    return rows


def frequency_lines(rf):
    """One line per frequency 60 .. 100000 Hz: "will be corrected" or the reason it is not."""
    out = []
    for fi in sorted(range(6), key=lambda f: FREQ_HZ[f]):
        ff = rf.fits.get(fi)
        hz = _hz_text(FREQ_HZ[fi])
        if ff is None:
            out.append('%s: not corrected (no readings at this frequency)' % hz)
        elif ff.ok:
            out.append('%s: will be corrected' % hz)
        else:
            out.append('%s: not corrected: %s' % (hz, '; '.join(ff.reasons)))
    return out


def vendor_words(run, rf):
    """The autoranged cells that keep the factory correction (FreqFit.vendor_cells), in words, one line per range
    and cell with the frequencies where it happens and why."""
    resistors, _wins = parse_run(run)
    groups = {}
    for fi, ff in sorted(rf.fits.items()):
        if not ff.ok:
            continue
        for v in ff.vendor_cells:
            key = (tuple(v['cell']), tuple(v['parts']))
            groups.setdefault(key, []).append((fi, v['missing']))
    out = []
    for (cell, parts), items in sorted(groups.items()):
        c8, c6, c5 = cell
        fis = sorted((fi for fi, _m in items), key=lambda f: FREQ_HZ[f])
        where = ' and '.join(_hz_text(FREQ_HZ[f]) for f in fis)
        text = 'The %s range (cell c8 %d, c6 %d, c5 %d; read by %s) at %s keeps the factory correction' % (
            _ohm_text(lc.OCAL_RANGE_OHM[c8]), c8, c6, c5, ', '.join(parts), where)
        fail = sorted({p for p in parts if p in resistors for f in fis if _no_anchor(resistors[p][0], f)})
        if fail:
            text += ': at %s %s %s not used as a reference (%s; above 10 kOhm the stray capacitance makes a ' \
                    'resistor no longer a pure resistance at 10 kHz and 100 kHz)' % (
                        where, ', '.join(fail), 'is' if len(fail) == 1 else 'are', _limits_text(fis[-1]))
        else:
            text += ': the fit could not identify its factors (it lacks %s)' % ', '.join(items[0][1])
        out.append(text)
    return out


# ---------------------------------------------------------------------------------------------
# the health check without references (decision D7, WIZARD_DESIGN 5.1)
# ---------------------------------------------------------------------------------------------

@dataclass
class HealthReport:
    """What a run without known values establishes (WIZARD_DESIGN 5.1): the gain steps between neighbouring c5
    codes against their nominal ratio (x 2 per code is in K already, so a perfect step reads 1), the window
    scatter per cell, the leads' Zs / Yo per frequency. No field holds a factor a body could be built from."""
    parts: list
    steps: list = field(default_factory=list)       # dicts: part, fi, hz, cell (c8, c6, c5), to_c5, mag, pha, sigma
    scatter: list = field(default_factory=list)     # dicts: part, fi, hz, cell, n, predicted, mag_spread, pha_spread
    terminal: dict = field(default_factory=dict)    # fi -> {'zs': [re, im], 'yo': [re, im], 'dzs': float}
    notes: list = field(default_factory=list)

    SENTENCE = ('This check finds inconsistencies between gain steps; it cannot correct the meter because no '
                'known value was used.')

    def as_dict(self):
        return {'parts': list(self.parts), 'steps': self.steps, 'scatter': self.scatter,
                'terminal': {str(k): v for k, v in sorted(self.terminal.items())}, 'notes': self.notes}

    def text(self):
        lines = [self.SENTENCE, '']
        if self.steps:
            lines.append('Gain steps between neighbouring voltage gain codes (1 = exactly nominal):')
            for s in self.steps:
                lines.append('  %s at %s, cell c8 %d c6 %d: c5 %d -> %d: magnitude %+.1f ppm, phase %+.1f urad '
                             '(window noise %.1f ppm)%s'
                             % (s['part'], _hz_text(s['hz']), s['cell'][0], s['cell'][1], s['cell'][2], s['to_c5'],
                                s['mag'] * 1e6, s['pha'] * 1e6, s['sigma'] * 1e6,
                                '  <- more than 3 x its noise' if abs(s['mag']) > 3 * s['sigma']
                                or abs(s['pha']) > 3 * s['sigma'] else ''))
        else:
            lines.append('No neighbouring gain codes were read (no step can be compared).')
        if self.scatter:
            lines.append('')
            lines.append('Window scatter per cell:')
            for c in self.scatter:
                spread = ('observed %.1f ppm / %.1f urad over %d windows' % (c['mag_spread'] * 1e6,
                                                                             c['pha_spread'] * 1e6, c['n'])
                          if c['n'] > 1 else 'one window')
                lines.append('  %s at %s, cell c8 %d c6 %d c5 %d: predicted %.1f ppm, %s'
                             % (c['part'], _hz_text(c['hz']), c['cell'][0], c['cell'][1], c['cell'][2],
                                c['predicted'] * 1e6, spread))
        if self.terminal:
            lines.append('')
            lines.append('Leads (short and open, not referred back: no factor is known):')
            for fi, t in sorted(self.terminal.items()):
                lines.append('  %s: Zs %.4g %+.4gj ohm, Yo %.4g %+.4gj S, short repeat %.3g ohm'
                             % (_hz_text(FREQ_HZ[fi]), t['zs'][0], t['zs'][1], t['yo'][0], t['yo'][1], t['dzs']))
        lines += [''] + self.notes if self.notes else []
        return '\n'.join(lines)


def _wmean(ws):
    """Weighted mean of ln Z_nom (complex) over windows, weight 1 / var; returns (mean, variance of the mean)."""
    sw = sum(1.0 / w.var for w in ws)
    m = sum(complex(math.log(abs(w.z)), math.atan2(w.z.imag, w.z.real)) / w.var for w in ws) / sw
    return m, 1.0 / sw


def fit_health(run):
    """The health check of a run without known values (decision D7): no anchor rows, no fit_frequency, no
    gain_section, no build_body. Per part, frequency and (c8, c6): for each pair of read c5 codes one apart, the
    step ratio Z_nom(c5) / Z_nom(c5 + 1) = nu(c5 + 1) / nu(c5) (the part's Z_x and the zeta of the cell cancel;
    K holds the nominal x 2 per code, so a perfect step reads 1), given as ln magnitude and phase with the window
    noise of both; the scatter per cell (predicted from REF-FIT Win.var, observed when a cell has several windows);
    the leads' Zs / Yo by REF-FIT _terminal with every factor taken as 1 (none is known). The estimator is new (not
    in REF-FIT)."""
    parts = list(run.get('parts', []))
    names = {p: None for p in parts}
    wins = [Win(d, names) for d in run.get('windows', [])]
    rep = HealthReport(parts=parts)
    for fi in range(6):
        fw = [w for w in wins if w.fi == fi]
        shorts = [w for w in fw if w.target == 'short']
        opens = [w for w in fw if w.target == 'open']
        if shorts or opens:
            zs, yo, dzs, _notes = _terminal(shorts, opens, lambda w: complex(1.0, 0.0))
            rep.terminal[fi] = {'zs': [zs.real, zs.imag], 'yo': [yo.real, yo.imag], 'dzs': dzs}
        for p in parts:
            pw = [w for w in fw if w.target == p]
            cells = {}
            for w in pw:
                cells.setdefault((w.c8, w.c6, w.c5), []).append(w)
            for cell, ws in sorted(cells.items()):
                pred = math.sqrt(sum(w.var for w in ws) / len(ws))
                if len(ws) > 1:
                    lm = [math.log(abs(w.z)) for w in ws]
                    lp = [math.atan2(w.z.imag, w.z.real) for w in ws]
                    ms, ps = max(lm) - min(lm), max(lp) - min(lp)
                else:
                    ms = ps = 0.0
                rep.scatter.append({'part': p, 'fi': fi, 'hz': int(FREQ_HZ[fi]), 'cell': list(cell), 'n': len(ws),
                                    'predicted': pred, 'mag_spread': ms, 'pha_spread': ps})
            for (c8, c6, c5), ws in sorted(cells.items()):
                up = cells.get((c8, c6, c5 + 1))
                if not up:
                    continue
                ma, va = _wmean(ws)
                mb, vb = _wmean(up)
                d = ma - mb
                rep.steps.append({'part': p, 'fi': fi, 'hz': int(FREQ_HZ[fi]), 'cell': [c8, c6, c5], 'to_c5': c5 + 1,
                                  'mag': d.real, 'pha': d.imag, 'sigma': math.sqrt(va + vb)})
    if not wins:
        rep.notes.append('the run kept no window')
    return rep
