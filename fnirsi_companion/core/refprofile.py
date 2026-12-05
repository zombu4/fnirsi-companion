"""Reference profiles of the LC1020E calibration wizard (WIZARD_DESIGN.md 6.2) and the write rule for own references
(WIZARD_DESIGN 5.2). No Qt.

A profile is the set of reference parts one calibration uses:
  kind "dmmcheck"  the four resistors of a DMMCheck Plus certificate, typed or read by OCR, each confirmed by the
                   user; every resistor gets the relative 1-sigma 0.001 that the owner's run used (WIZARD_DESIGN 5.2,
                   last paragraph: REF-RUN Plan default, run.json plan uncertainty 0.001; the certificate states none)
  kind "own"       the user's resistors read with the user's multimeter, with the meter's stated accuracy (DmmSpec)
  kind "none"      parts of unknown value for the health check (decision D7): names only, value None
Profiles are JSON files in <documents>/References (core.settings.Settings.references_folder), written to a .tmp file
and renamed with os.replace, as devices/lc1020e.py writes its backups.

Rule 5.2 (own references): with B_ref the reference's stated bound, B_par the parasitic bound of the fit's assumed
PARA_L / PARA_C (core.qcal_fit) and u_win the window noise, a cell is written only when (a) one component shows an
error the reference can see, |E_b| - U_b >= M_RULE * U_after, and (b) neither component is expected to end worse than
its worst plausible error before, U_after <= |E_b| + U_b (coverage K_COVER = 2, margin M_RULE = 2: decision D3).
The rule is new (not in REF-RUN / REF-FIT).
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import qcal_fit

FORMAT = 1
KINDS = ("dmmcheck", "own", "none")
SOURCES = ("typed", "ocr", "dmm", "")
DMMCHECK_UNC = 0.001            # relative 1-sigma of a certificate resistor (WIZARD_DESIGN 5.2, REF-RUN Plan default)
PLAUSIBLE = 2e-3                # a sheet value within this relative distance of its nominal (WIZARD_DESIGN 6.3 item 4)
K_COVER = 2.0                   # coverage factor (decision D3)
M_RULE = 2.0                    # margin m of rule (a) (decision D3)
# the DMMCheck Plus resistors (WIZARD_DESIGN 6.1): name, nominal, where the clips go
SHEET_RESISTORS = (
    ("r100", 100.0, "the two binding posts either side of the 100 Ohm resistor"),
    ("r1k", 1000.0, "the two binding posts either side of the 1 kOhm resistor"),
    ("r10k", 10000.0, "the two binding posts either side of the 10 kOhm resistor"),
    ("r100k", 100000.0, "the two binding posts either side of the 100 kOhm resistor"),
)
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class DmmSpec:
    """The inputs of rule 5.2 for one resistor, typed by the user: the multimeter's reading R_d (ohm), its stated
    resistance accuracy on that range +-(a x reading + n counts) with the count size q (ohm), and the reading with
    the leads shorted after its relative / zero function r_0 (ohm; 0 for a 4-wire reading)."""
    reading: float
    a: float
    n: float
    q: float
    r0: float

    def problems(self) -> list:
        out = []
        for name in ("reading", "a", "n", "q", "r0"):
            v = getattr(self, name)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
                out.append("%s is not a number" % name)
        if out:
            return out
        if self.reading <= 0:
            out.append("the reading must be above 0")
        if self.a < 0 or self.n < 0 or self.q < 0:
            out.append("the accuracy figures must not be negative")
        if self.a == 0 and (self.n == 0 or self.q == 0):
            out.append("the accuracy is empty (no part of reading and no counts)")
        return out


@dataclass
class RefPart:
    """One reference part. value is the confirmed value (ohm; None in kind "none"); rel_unc the relative 1-sigma
    the fit weights with; where the connection text the prompts show."""
    name: str
    nominal: float | None
    value: float | None
    rel_unc: float
    where: str = ""
    confirmed: bool = False
    source: str = "typed"
    dmm: DmmSpec | None = None


@dataclass
class RefProfile:
    """A set of references (WIZARD_DESIGN 6.2). name: the profile's own name for kinds "own" / "none" (the file
    name; the serial names a "dmmcheck" profile); extra: the sheet's other fields (capacitors, inductors) as read,
    kept with the profile and not used by the calibration."""
    format: int
    kind: str
    serial: str
    cal_date: str
    cal_temp_c: float | None
    parts: list
    photo_sha256: str | None = None
    name: str = ""
    extra: dict = field(default_factory=dict)

    def validate(self) -> list:
        """What keeps the profile from being used ([] = usable): names unique, not empty, not short / open;
        kinds "dmmcheck" / "own": every part confirmed, value finite > 0, rel_unc finite > 0, an own part with a
        complete DmmSpec whose reading is the value; kind "none": every value None."""
        out = []
        if self.format != FORMAT:
            out.append("profile format %r, %d expected" % (self.format, FORMAT))
        if self.kind not in KINDS:
            out.append("kind %r is not one of %s" % (self.kind, ", ".join(KINDS)))
            return out
        if not self.parts:
            out.append("the profile has no part")
        names = [p.name for p in self.parts]
        if len(set(names)) != len(names):
            out.append("two parts have the same name")
        for p in self.parts:
            label = p.name or "a part without a name"
            if not p.name or not p.name.strip():
                out.append("a part has no name")
            elif p.name in ("short", "open"):
                out.append("%s: the names short and open are taken by the terminals" % label)
            if self.kind == "none":
                if p.value is not None:
                    out.append("%s: a health check takes parts without values" % label)
                continue
            if not p.confirmed:
                out.append("%s: not confirmed" % label)
            if not isinstance(p.value, (int, float)) or isinstance(p.value, bool) or not math.isfinite(p.value) \
                    or p.value <= 0:
                out.append("%s: the value must be a number above 0" % label)
            if not isinstance(p.rel_unc, (int, float)) or not math.isfinite(p.rel_unc) or p.rel_unc <= 0:
                out.append("%s: the uncertainty must be a number above 0" % label)
            if self.kind == "own":
                if p.dmm is None:
                    out.append("%s: the multimeter's figures are missing" % label)
                else:
                    out += ["%s: %s" % (label, t) for t in p.dmm.problems()]
                    if not p.dmm.problems() and p.value != p.dmm.reading:
                        out.append("%s: the value is not the multimeter's reading" % label)
        return out

    def resistors(self) -> list:
        return list(self.parts)

    def file_stem(self) -> str:
        """<kind>-<serial or name>, with every character outside letters, digits, '.', '_', '-' made '_'."""
        label = self.serial if self.kind == "dmmcheck" else self.name
        label = _SAFE.sub("_", (label or "").strip()).strip("._") or "unnamed"
        return "%s-%s" % (self.kind, label)

    def as_dict(self) -> dict:
        return asdict(self)


def dmmcheck_profile(values: dict, serial: str, cal_date: str, cal_temp_c: float | None, source: str,
                     photo_sha256: str | None = None, extra: dict | None = None) -> RefProfile:
    """A "dmmcheck" profile from {name: value} of SHEET_RESISTORS (the parts not confirmed yet)."""
    parts = [RefPart(n, nom, values.get(n), DMMCHECK_UNC, where, False, source) for n, nom, where in SHEET_RESISTORS]
    return RefProfile(FORMAT, "dmmcheck", serial, cal_date, cal_temp_c, parts, photo_sha256, "", dict(extra or {}))


def own_part(name: str, dmm: DmmSpec, where: str = "") -> RefPart:
    """A confirmed own reference: value = the multimeter's reading; rel_unc = B_ref / sqrt(3), the standard
    uncertainty of the stated bound taken as rectangular (WIZARD_DESIGN 5.2)."""
    return RefPart(name, None, dmm.reading, b_ref(dmm) / math.sqrt(3.0), where, True, "dmm", dmm)


def plausible(part: RefPart) -> bool:
    """A sheet value within relative PLAUSIBLE of its nominal (WIZARD_DESIGN 6.3 item 4)."""
    if part.nominal is None or part.value is None or not math.isfinite(part.value):
        return False
    return abs(part.value / part.nominal - 1.0) <= PLAUSIBLE


def anchors_at(value: float, fi: int) -> tuple:
    """(magnitude anchor, phase anchor) of a reference of this value at frequency index fi (REF-FIT LOW_MAG,
    HIGH_MAG, LOW_PHA, HIGH_PHA)."""
    high = qcal_fit.FREQ_HZ[fi] >= 5000.0
    return (qcal_fit._anchor_ok(value, qcal_fit.HIGH_MAG if high else qcal_fit.LOW_MAG),
            qcal_fit._anchor_ok(value, qcal_fit.HIGH_PHA if high else qcal_fit.LOW_PHA))


def gives_anchor(value: float) -> bool:
    """True when the value anchors the magnitude at some frequency (95 ohm .. 100 kohm, REF-FIT LOW_MAG)."""
    return any(anchors_at(value, fi)[0] for fi in range(6))


# ---------------------------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------------------------

def _part_from(d: dict) -> RefPart:
    dmm = d.get("dmm")
    return RefPart(str(d["name"]), d.get("nominal"), d.get("value"), float(d["rel_unc"]), str(d.get("where", "")),
                   bool(d.get("confirmed", False)), str(d.get("source", "typed")),
                   DmmSpec(**dmm) if isinstance(dmm, dict) else None)


def profile_from_dict(d: dict) -> RefProfile:
    """A profile from its JSON dict; ValueError when keys are missing or of the wrong kind."""
    try:
        return RefProfile(int(d["format"]), str(d["kind"]), str(d.get("serial", "")), str(d.get("cal_date", "")),
                          d.get("cal_temp_c"), [_part_from(p) for p in d["parts"]], d.get("photo_sha256"),
                          str(d.get("name", "")), dict(d.get("extra") or {}))
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError("not a reference profile (%s)" % e) from e


def save_profile(p: RefProfile, folder: Path) -> Path:
    """Writes <folder>/<kind>-<serial or name>.json (replacing a profile of the same name) through a .tmp file and
    os.replace; refuses a profile validate() does not accept."""
    problems = p.validate()
    if problems:
        raise ValueError("the profile is not complete: " + "; ".join(problems))
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (p.file_stem() + ".json")
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(p.as_dict(), f, indent=1, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return path


def load_profiles(folder: Path) -> list:
    """Every readable profile in folder as (path, profile), sorted by file name; files that are not profiles are
    left out."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    out = []
    for path in sorted(folder.glob("*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                out.append((path, profile_from_dict(json.load(f))))
        except (OSError, ValueError):
            continue
    return out


# ---------------------------------------------------------------------------------------------
# rule 5.2
# ---------------------------------------------------------------------------------------------

def b_ref(dmm: DmmSpec) -> float:
    """B_ref = a + n q / R_d + |r_0| / R_d (relative bound of the reference)."""
    return dmm.a + dmm.n * dmm.q / dmm.reading + abs(dmm.r0) / dmm.reading


def b_par(value: float, fi: int) -> tuple:
    """(magnitude, phase) parasitic bounds at frequency index fi with REF-FIT's PARA_L / PARA_C: magnitude
    ((w L / R)^2 + (w R C)^2) / 2, phase w L / R + w R C."""
    w = 2.0 * math.pi * qcal_fit.FREQ_HZ[fi]
    a, b = w * qcal_fit.PARA_L / value, w * value * qcal_fit.PARA_C
    return (a * a + b * b) / 2.0, a + b


def reachable(part: RefPart, fi: int, u_win: float) -> tuple:
    """(U_after magnitude, U_after phase), the expanded uncertainty after the correction:
    K_COVER sqrt(B_ref^2 / 3 + B_par^2 / 3 + u_win^2). For a part without DmmSpec B_ref is sqrt(3) rel_unc (the
    same standard uncertainty)."""
    br = b_ref(part.dmm) if part.dmm is not None else math.sqrt(3.0) * part.rel_unc
    pm, pp = b_par(part.value, fi)
    return tuple(K_COVER * math.sqrt(br * br / 3.0 + p * p / 3.0 + u_win * u_win) for p in (pm, pp))


@dataclass
class CellDecision:
    """Rule 5.2 for one part at one frequency: the numbers and the outcome."""
    part: str
    fi: int
    cell: tuple
    e_b: tuple              # (magnitude ln(|Z_disp| / R_d), phase theta in radians)
    u_b: float
    u_after: tuple
    write: bool
    text: str


def decide(part: RefPart, fi: int, cell: tuple, z_disp: float, theta_deg: float, u_win: float) -> CellDecision:
    """Rule 5.2 (a) and (b) for the cell `cell` (c8, c6, c5) the part was autoranged into at fi."""
    br = b_ref(part.dmm) if part.dmm is not None else math.sqrt(3.0) * part.rel_unc
    e_b = (math.log(z_disp / part.value), math.radians(theta_deg))
    u_b = K_COVER * math.sqrt(br * br / 3.0 + u_win * u_win)
    u_after = reachable(part, fi, u_win)
    sees = any(abs(e) - u_b >= M_RULE * ua for e, ua in zip(e_b, u_after))
    worse = any(ua > abs(e) + u_b for e, ua in zip(e_b, u_after))
    write = sees and not worse
    hz = qcal_fit._hz_text(qcal_fit.FREQ_HZ[fi])
    known = "Your %s reference is known to %.1g of its value" % (qcal_fit._ohm_text(part.value), br)
    if write:
        text = "%s; the meter's error at %s (%.2g in magnitude, %.2g rad in phase) is larger: corrected" % (
            known, hz, e_b[0], e_b[1])
    elif not sees:
        text = "%s; the meter's error at %s is smaller than that: left unchanged" % (known, hz)
    else:
        text = ("%s; after a correction the meter could end worse than its error before at %s: left unchanged"
                % (known, hz))
    return CellDecision(part.name, fi, tuple(cell), e_b, u_b, u_after, write, text)


def u_win_of(run: dict, part: str, fi: int) -> float:
    """sqrt(Win.var) of the part's autoranged window at fi in a RUNFILE (the last one when there are several)."""
    names = {p: None for p in run.get("resistors", {})}
    wins = [qcal_fit.Win(d, names) for d in run.get("windows", [])
            if d.get("target") == part and int(d.get("fi", -1)) == fi and d.get("autoranged")]
    if not wins:
        raise ValueError("no autoranged window of %s at frequency index %d" % (part, fi))
    return math.sqrt(wins[-1].var)


def rule_cells(run: dict, profile: RefProfile, before: dict) -> tuple:
    """Rule 5.2 over every part and frequency of an "own" run: ([CellDecision], {fi: set of (c8, c6)} to drop with
    qcal_fit.drop_cells). before: {(part, fi): (|Z| displayed, theta degrees)} of the collector."""
    decisions, drop = [], {}
    by_name = {p.name: p for p in profile.parts}
    for d in run.get("windows", []):
        if not d.get("autoranged") or d.get("target") not in by_name:
            continue
        name, fi = d["target"], int(d["fi"])
        if (name, fi) not in before or any(x.part == name and x.fi == fi for x in decisions):
            continue
        z, th = before[(name, fi)]
        cell = (int(d["c8"]), int(d["c6"]), int(d["c5"]))
        dec = decide(by_name[name], fi, cell, z, th, u_win_of(run, name, fi))
        decisions.append(dec)
        if not dec.write:
            drop.setdefault(fi, set()).add(cell[:2])
    return decisions, drop
