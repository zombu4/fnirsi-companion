"""Reading a DMMCheck Plus calibration certificate (WIZARD_DESIGN.md 6.1, 6.3): the OCR engine wrapper and the
parser of its word table. No Qt.

Engine: Tesseract, run as a separate program (`tesseract <in.png> stdout --psm 6 -l eng tsv`), with TESSDATA_PREFIX
set to the tessdata folder found next to it, a time limit and no shell. find_tesseract looks for the engine bundled
with the program first (the folder "ocr" next to the frozen executable, or inside the PyInstaller bundle), then, when
run from source, FNIRSI_TESSERACT and the PATH.

Parser rules (6.3, from the certificate's layout in 6.1): words grouped into lines by Tesseract's (block, paragraph,
line); a resistor row is a line whose left words read 100 / 1K / 10K / 100K, an ohm sign (read as one of
"Ω O Q 0" or glued to the number), then "Resistor"; its value is the right-hand number with an optional "k" before
the ohm sign, a comma taken as the decimal point. Serial: the right-hand text of the line starting "Serial". Date:
d/m/yyyy on the "Calibration Date" line, kept as written. Temperature: the number before "°C" on the "Calibration
Temperature" line. Capacitor / inductor lines by the words "Capacitor" / "Inductor" with their units.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

TIMEOUT_S = 60.0
ENGINE_NAME = "tesseract.exe" if sys.platform == "win32" else "tesseract"
RESISTOR_FIELDS = {"100": "r100", "1K": "r1k", "10K": "r10k", "100K": "r100k"}
RESISTOR_NOMINAL = {"r100": 100.0, "r1k": 1000.0, "r10k": 10000.0, "r100k": 100000.0}
NEEDED = ("serial", "cal_date", "cal_temp_c", "r100", "r1k", "r10k", "r100k")
# unit prefixes of the capacitor / inductor rows (WIZARD_DESIGN 6.1: uF, uH, mH)
PREFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1.0}
_OHM_SIGNS = "ΩOQ0o"
_NUM = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")


class OcrError(Exception):
    """The engine is missing, failed, or ran out of time."""


@dataclass
class Word:
    """One word of Tesseract's TSV: text, confidence (0..100, -1 for none), box, and (block, paragraph, line)."""
    text: str
    conf: float
    left: int
    top: int
    width: int
    height: int
    line: tuple


@dataclass
class SheetField:
    """One field read from the sheet: key (NEEDED or "c1".."c4" / "l1".."l4"), label as printed, the text read,
    the parsed value (None when it did not parse), the unit text, and the row's box (left, top, right, bottom) in
    the image's pixels for the crop the dialog shows."""
    key: str
    label: str
    text: str
    value: object
    unit: str
    box: tuple


def find_tesseract() -> tuple | None:
    """(executable, tessdata folder) or None. Order: the bundled engine (<bundle>/ocr/tesseract[.exe] with
    <bundle>/ocr/tessdata, where <bundle> is sys._MEIPASS of a frozen program, else the folder of the executable),
    then FNIRSI_TESSERACT, then the PATH; for the last two the tessdata folder is TESSDATA_PREFIX when set, else the
    engine's own default (None is returned as the folder, and TESSDATA_PREFIX is left as it is)."""
    bundled = bundled_tesseract()
    if bundled is not None:
        return bundled
    env = os.environ.get("FNIRSI_TESSERACT")
    if env and Path(env).is_file():
        return Path(env), _env_tessdata()
    found = shutil.which("tesseract")
    if found:
        return Path(found), _env_tessdata()
    return None


def bundled_tesseract() -> tuple | None:
    """(executable, tessdata folder) of the engine packaged with a frozen program (<bundle>/ocr, see
    find_tesseract), or None: not frozen, or the package has no complete engine."""
    roots = []
    if getattr(sys, "frozen", False):
        if getattr(sys, "_MEIPASS", None):
            roots.append(Path(sys._MEIPASS))
        roots.append(Path(sys.executable).resolve().parent)
    for root in roots:
        exe, data = root / "ocr" / ENGINE_NAME, root / "ocr" / "tessdata"
        if exe.is_file() and (data / "eng.traineddata").is_file():
            return exe, data
    return None


def _env_tessdata():
    v = os.environ.get("TESSDATA_PREFIX")
    return Path(v) if v and Path(v).is_dir() else None


def ocr_tsv(png: bytes, psm: int = 6, timeout: float = TIMEOUT_S, engine: tuple | None = None) -> list:
    """The words Tesseract reads in a PNG image. engine: (executable, tessdata) from find_tesseract (found when
    None). Raises OcrError when no engine is found, it fails or it runs past `timeout`."""
    engine = engine or find_tesseract()
    if engine is None:
        raise OcrError("no OCR engine found")
    exe, data = engine
    env = dict(os.environ)
    if data is not None:
        env["TESSDATA_PREFIX"] = str(data)
    with tempfile.TemporaryDirectory(prefix="fnirsi-ocr-") as tmp:
        src = Path(tmp) / "sheet.png"
        src.write_bytes(png)
        try:
            # stdin from the null device (a windowed program has none); on Windows no console window opens
            proc = subprocess.run([str(exe), str(src), "stdout", "--psm", str(int(psm)), "-l", "eng", "tsv"],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=env,
                                  shell=False, check=False,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise OcrError("the OCR engine took longer than %g s" % timeout) from None
        except OSError as e:
            raise OcrError("the OCR engine could not be started (%s)" % e) from e
    if proc.returncode != 0:
        raise OcrError("the OCR engine failed (exit %d): %s"
                       % (proc.returncode, proc.stderr.decode("utf-8", "replace").strip()[:300]))
    return parse_tsv(proc.stdout.decode("utf-8", "replace"))


def parse_tsv(text: str) -> list:
    """Words of Tesseract's TSV output (level 5 rows with text; the header row and empty words left out)."""
    out = []
    lines = text.splitlines()
    if not lines:
        return out
    head = lines[0].split("\t")
    try:
        ix = {k: head.index(k) for k in ("level", "block_num", "par_num", "line_num", "left", "top", "width",
                                         "height", "conf", "text")}
    except ValueError:
        raise OcrError("the OCR engine's output is not a TSV table") from None
    for row in lines[1:]:
        f = row.split("\t")
        if len(f) <= ix["text"] or f[ix["level"]] != "5":
            continue
        t = f[ix["text"]].strip()
        if not t:
            continue
        try:
            out.append(Word(t, float(f[ix["conf"]]), int(f[ix["left"]]), int(f[ix["top"]]), int(f[ix["width"]]),
                            int(f[ix["height"]]), (int(f[ix["block_num"]]), int(f[ix["par_num"]]),
                                                   int(f[ix["line_num"]]))))
        except ValueError:
            continue
    return out


def lines_of(words: list) -> list:
    """The words grouped by (block, paragraph, line), each line ordered left to right, lines top to bottom."""
    groups = {}
    for w in words:
        groups.setdefault(w.line, []).append(w)
    lines = [sorted(ws, key=lambda w: w.left) for ws in groups.values()]
    return sorted(lines, key=lambda ws: min(w.top for w in ws))


def parse_value(text: str, unit: str) -> float | None:
    """A number read from the sheet in the base unit of `unit` ("ohm", "F", "H", "C"): a comma is the decimal
    point; a "k" (ohm) or a p / n / u / µ / m prefix (F, H) before the unit scales it; the ohm sign may be read as
    one of "Ω O Q 0" or be missing. None when it is not a number."""
    t = text.strip().replace(" ", "").replace(",", ".")
    if unit == "ohm":
        mm = re.match(r"^([+-]?\d+(?:\.\d+)?)([kKmM]?)([ΩOQ0o]?)$", t)
        if mm is None:
            return None
        num, pre = mm.group(1), mm.group(2)
        # an ohm sign read as "0" right after the digits of a number with a decimal point stays part of the number:
        # a trailing zero after the decimal point does not change the value ("99.9860" is 99.986)
        scale = {"k": 1e3, "K": 1e3, "m": 1e-3, "M": 1e6, "": 1.0}[pre]
        return float(num) * scale
    if unit in ("F", "H"):
        mm = re.match(r"^([+-]?\d+(?:\.\d+)?)([pnuµμm]?)" + unit + "?$", t)
        if mm is None:
            return None
        return float(mm.group(1)) * PREFIX[mm.group(2)]
    if unit == "C":
        mm = re.match(r"^([+-]?\d+(?:\.\d+)?)", t)
        return float(mm.group(1)) if mm else None
    raise ValueError("unit ohm, F, H or C")


def _box(ws):
    return (min(w.left for w in ws), min(w.top for w in ws), max(w.left + w.width for w in ws),
            max(w.top + w.height for w in ws))


def _resistor_key(ws) -> str | None:
    """The field key of a resistor row: its first word (or first two) reads 100 / 1K / 10K / 100K with an ohm sign
    and a later word "Resistor"."""
    texts = [w.text for w in ws]
    if not any(t.lower().startswith("resistor") for t in texts):
        return None
    first = texts[0].upper().replace("Ω", "O")
    for nominal, key in sorted(RESISTOR_FIELDS.items(), key=lambda kv: -len(kv[0])):
        tail = first[len(nominal):]
        if first.startswith(nominal) and (tail == "" or (len(tail) == 1 and tail in "OQ0")):
            if tail == "" and len(texts) > 1 and texts[1].upper().replace("Ω", "O") not in ("O", "Q", "0") \
                    and not texts[1].lower().startswith("resistor"):
                continue
            return key
    return None


def _value_words(ws, after_word: str) -> list:
    """The words right of the first word that starts with after_word (case-insensitive)."""
    for i, w in enumerate(ws):
        if w.text.lower().startswith(after_word.lower()):
            return ws[i + 1:]
    return []


def _ohm_value(ws) -> tuple:
    """(text, value) of a resistor row's value: the right-hand number, joined with a following unit word
    ("1.0000 kΩ", "99.986 Ω", "9,9979 kQ")."""
    vw = _value_words(ws, "resistor")
    text = " ".join(w.text for w in vw)
    joined = "".join(w.text for w in vw).replace(",", ".")
    mm = re.match(r"^([+-]?\d+(?:\.\d+)?)([kK]?)", joined)
    if mm is None:
        return text, None
    return text, parse_value(mm.group(1) + mm.group(2), "ohm")


def parse_zlm20(words: list) -> dict:
    """{key: SheetField} of the fields found (NEEDED, plus c1..c4 / l1..l4 for the capacitor and inductor rows in
    their order on the sheet). A field not found is absent; a field whose value did not parse has value None."""
    out = {}
    caps = inds = 0
    for ws in lines_of(words):
        texts = [w.text for w in ws]
        low = [t.lower() for t in texts]
        key = _resistor_key(ws)
        if key is not None and key not in out:
            text, value = _ohm_value(ws)
            out[key] = SheetField(key, "%s Resistor" % texts[0], text, value, "ohm", _box(ws))
            continue
        if low and low[0].startswith("serial") and "serial" not in out:
            vw = _value_words(ws, "number") or ws[1:]
            text = " ".join(w.text for w in vw).strip(" :")
            out["serial"] = SheetField("serial", "Serial Number", text, text or None, "", _box(ws))
            continue
        if len(low) > 1 and low[0].startswith("calibration") and low[1].startswith("date") and "cal_date" not in out:
            line = " ".join(texts[2:])
            mm = re.search(r"\d{1,2}/\d{1,2}/\d{4}", line)
            out["cal_date"] = SheetField("cal_date", "Calibration Date", line, mm.group(0) if mm else None, "",
                                         _box(ws))
            continue
        if len(low) > 1 and low[0].startswith("calibration") and low[1].startswith("temp") \
                and "cal_temp_c" not in out:
            line = " ".join(texts[2:])
            mm = re.search(r"([+-]?\d+(?:[.,]\d+)?)\s*°?\s*C\b", line)
            value = float(mm.group(1).replace(",", ".")) if mm else None
            out["cal_temp_c"] = SheetField("cal_temp_c", "Calibration Temperature", line, value, "°C", _box(ws))
            continue
        for word, unit, prefix in (("capacitor", "F", "c"), ("inductor", "H", "l")):
            if any(t.startswith(word) for t in low):
                n = caps + 1 if prefix == "c" else inds + 1
                if n > 4:
                    break
                vw = _value_words(ws, "@")
                vw = vw[2:] if len(vw) >= 2 else _value_words(ws, word)
                joined = "".join(w.text for w in vw)
                mm = re.match(r"^([+-]?\d+(?:[.,]\d+)?)([pnuµμm]?)" + unit, joined)
                value = parse_value(mm.group(1) + mm.group(2), unit) if mm else None
                key2 = "%s%d" % (prefix, n)
                out[key2] = SheetField(key2, " ".join(texts[:2]), " ".join(w.text for w in vw), value, unit, _box(ws))
                if prefix == "c":
                    caps += 1
                else:
                    inds += 1
                break
    return out


def missing(fields: dict) -> list:
    """The NEEDED keys that are absent or have no value."""
    return [k for k in NEEDED if k not in fields or fields[k].value is None]
