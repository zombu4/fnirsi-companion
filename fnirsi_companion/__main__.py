"""Start of the program: python -m fnirsi_companion [--no-autoconnect] [--config-dir DIR] [--ocr-selftest [FILE]].

--no-autoconnect   no meter is opened by itself; the device bar's Connect opens the chosen one
                   (a meter the user opened is still followed across its restarts).
--config-dir DIR   settings.json, events.log and the release cache in DIR instead of the user's
                   folders (core.paths), for tests and portable use.
--ocr-selftest [FILE]
                   no window: finds the OCR engine (core.sheet_ocr.find_tesseract; in a packaged program only the
                   engine packaged with it), lets it read a rendered line "99.986" and exits 0 when it reads it
                   back, else 1 (the package smoke test, .github/workflows/build.yml). Its result line is printed
                   and, with FILE, also written there (a windowed Windows program has no output to print to).
"""

from __future__ import annotations

import argparse
import os
import sys


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="fnirsi_companion",
                                 description="FNIRSI Companion for the 2C53T and the LC1020E")
    ap.add_argument("--no-autoconnect", action="store_true",
                    help="do not open a meter by itself")
    ap.add_argument("--config-dir", metavar="DIR",
                    help="folder of settings.json, events.log and the release cache")
    ap.add_argument("--ocr-selftest", nargs="?", const="", default=None, metavar="FILE",
                    help="check the OCR engine on a rendered number and exit (result also written to FILE)")
    return ap.parse_args(argv)


def ocr_selftest(report: str = "") -> int:
    """Renders "99.986" into a PNG with Qt, reads it with the OCR engine and reports what it found (printed, and
    written to `report` when given). 0 when the text comes back, 1 otherwise (no engine, a failure or another
    reading). A packaged program accepts only its own engine, so an engine installed on the machine cannot hide a
    broken package. Qt runs on the system's own platform; only Linux without a display gets "offscreen"."""
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
    from PySide6.QtGui import QFont, QGuiApplication, QImage, QPainter

    from .core import sheet_ocr

    def say(line: str, code: int) -> int:
        if sys.stdout is not None:
            print(line)
        if report:
            try:
                with open(report, "w", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                return 1
        return code

    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    frozen = getattr(sys, "frozen", False)
    engine = sheet_ocr.bundled_tesseract() if frozen else sheet_ocr.find_tesseract()
    if engine is None:
        return say("ocr-selftest: no OCR engine found%s" % (" in the package" if frozen else ""), 1)
    img = QImage(480, 120, QImage.Format_RGB32)
    img.fill(Qt.white)
    p = QPainter(img)
    f = QFont()
    f.setPixelSize(64)
    p.setFont(f)
    p.setPen(Qt.black)
    p.drawText(img.rect(), Qt.AlignCenter, "99.986")
    p.end()
    ink = sum(1 for y in range(0, img.height(), 2) for x in range(0, img.width(), 2)
              if img.pixelColor(x, y).lightness() < 128)        # drawn text: dark pixels of every second row / column
    where = "platform %s, font %r, %d dark sample pixels" % (QGuiApplication.platformName(), f.family(), ink)
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    try:
        words = sheet_ocr.ocr_tsv(bytes(data), psm=7, engine=engine)
    except sheet_ocr.OcrError as e:
        return say("ocr-selftest: engine %s (%s): %s" % (engine[0], where, e), 1)
    text = " ".join(w.text for w in words)
    ok = "99.986" in text
    del app
    return say("ocr-selftest: engine %s (%s), read %r: %s" % (engine[0], where, text, "OK" if ok else "FAILED"),
               0 if ok else 1)


def main(argv=None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.ocr_selftest is not None:
        return ocr_selftest(args.ocr_selftest)
    from PySide6.QtWidgets import QApplication

    from . import __version__
    from .core import eventlog, settings as settings_mod
    from .link.discover import Watcher
    from .ui.main_window import MainWindow

    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("FNIRSI Companion")
    if args.config_dir:
        cfg = os.path.abspath(os.path.expanduser(args.config_dir))
        settings_path = os.path.join(cfg, "settings.json")
        log_path = os.path.join(cfg, "events.log")
        cache = os.path.join(cfg, "cache")
    else:
        settings_path = settings_mod.config_path()
        log_path = settings_mod.event_log_path()
        cache = None
    settings = settings_mod.Settings(settings_path)
    notes = []
    log = eventlog.EventLog(log_path, __version__, on_error=notes.append)
    watcher = Watcher()
    win = MainWindow(settings, watcher=watcher, eventlog=log, autoconnect=not args.no_autoconnect,
                     cache_dir=cache, version=__version__)
    for n in notes:
        win.note(n)
    log.on_error = win.note
    if settings.problem:
        win.note(settings.problem)
    if not args.config_dir:
        problem = settings.write_data_folders()       # the uninstaller's list of the user's data folders
        if problem:
            win.note(problem)
    win.resize(1200, 860)
    win.show()
    watcher.start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
