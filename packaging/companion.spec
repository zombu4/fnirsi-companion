# PyInstaller spec of the FNIRSI Companion: one-folder application with everything it needs (Python, PySide6 / Qt,
# pyqtgraph, numpy, pyserial, certifi).  Build on each system:
#   APP_VERSION=1.2.3 APP_ICON=<icon> pyinstaller --noconfirm packaging/companion.spec
# APP_VERSION defaults to __version__ of fnirsi_companion/__init__.py.  APP_ICON: .icns (macOS), .ico (Windows).
# macOS: "FNIRSI Companion.app".  No usage strings: the program uses no Bluetooth, camera or microphone.
#
# OCR_DIR (required): the folder packaging/ocr/build_tesseract.sh (macOS, Linux) or build_tesseract.ps1 (Windows) wrote.
# The engine is collected as a binary into "ocr", its data into "ocr/tessdata" and the licences of the engine and of
# the libraries built into it into "ocr/licenses".  In the running package (sys._MEIPASS: <program folder>/_internal on
# Windows and Linux, <app>/Contents/Frameworks on macOS, where PyInstaller puts binaries in Frameworks and data in
# Resources and links each data folder back into Frameworks, PyInstaller building/osx.py) the program finds:
#   <sys._MEIPASS>/ocr/tesseract (tesseract.exe on Windows)   the engine
#   <sys._MEIPASS>/ocr/tessdata                               TESSDATA_PREFIX (eng.traineddata, configs/tsv)
# A package build without OCR_DIR, or with an OCR_DIR that lacks one of these files, stops here.
import os
import re
import sys

root = os.path.abspath(os.path.join(SPECPATH, '..'))
version = os.environ.get('APP_VERSION')
if not version:
    with open(os.path.join(root, 'fnirsi_companion', '__init__.py'), encoding='utf-8') as f:
        version = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', f.read(), re.M).group(1)
icon = os.environ.get('APP_ICON') or None

ocr_dir = os.environ.get('OCR_DIR')
if not ocr_dir:
    raise SystemExit('companion.spec: OCR_DIR is not set (the folder packaging/ocr/build_tesseract.sh or .ps1 wrote)')
ocr_dir = os.path.abspath(ocr_dir)
ocr_exe = os.path.join(ocr_dir, 'tesseract.exe' if sys.platform == 'win32' else 'tesseract')
ocr_files = [ocr_exe, os.path.join(ocr_dir, 'tessdata', 'eng.traineddata'),
             os.path.join(ocr_dir, 'tessdata', 'configs', 'tsv')]
missing = [f for f in ocr_files if not os.path.isfile(f)]
if missing:
    raise SystemExit('companion.spec: OCR_DIR %s lacks %s' % (ocr_dir, ', '.join(missing)))
# licence texts of the engine and of what is built into it (packaging/licenses, also in THIRD_PARTY_LICENSES.txt)
ocr_licences = [os.path.join(root, 'packaging', 'licenses', n) for n in
                ('tesseract-LICENSE.txt', 'leptonica-LICENSE.txt', 'libpng-LICENSE.txt', 'zlib-LICENSE.txt')]

# Qt modules the program does not use (PySide6-Essentials ships them all); an excluded module keeps its libraries and
# plug-ins out of the folder.  If a page ever imports one of these, the packaged program fails at start and the CI
# smoke test (.github/scripts/smoke.py) reports it: remove the name here.
unused_qt = ['QtQml', 'QtQuick', 'QtQuickWidgets', 'QtQuickControls2', 'QtQuick3D', 'QtDesigner', 'QtHelp', 'QtTest',
             'QtSql', 'QtWebChannel', 'QtWebEngineCore', 'QtWebEngineWidgets', 'QtWebEngineQuick', 'QtMultimedia',
             'QtMultimediaWidgets', 'Qt3DCore', 'Qt3DRender', 'Qt3DInput', 'Qt3DLogic', 'Qt3DAnimation', 'Qt3DExtras',
             'QtCharts', 'QtDataVisualization', 'QtBluetooth', 'QtNfc', 'QtPositioning', 'QtSensors',
             'QtRemoteObjects', 'QtScxml', 'QtStateMachine', 'QtTextToSpeech', 'QtWebSockets', 'QtPdf', 'QtPdfWidgets',
             'QtUiTools', 'QtConcurrent', 'QtXml']

a = Analysis(
    [os.path.join(root, 'packaging', 'entry.py')],
    pathex=[root],
    binaries=[(ocr_exe, 'ocr')],
    datas=[(os.path.join(root, 'LICENSE'), '.'),
           (os.path.join(ocr_dir, 'tessdata', 'eng.traineddata'), os.path.join('ocr', 'tessdata')),
           (os.path.join(ocr_dir, 'tessdata', 'configs'), os.path.join('ocr', 'tessdata', 'configs'))]
          + [(f, os.path.join('ocr', 'licenses')) for f in ocr_licences],
    hiddenimports=['fnirsi_companion.__main__'],
    excludes=['tkinter', 'matplotlib', 'PIL', 'IPython', 'scipy', 'pytest'] + ['PySide6.' + m for m in unused_qt],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='fnirsi-companion', icon=icon, console=False)
coll = COLLECT(exe, a.binaries, a.datas, name='fnirsi-companion')
if sys.platform == 'darwin':
    app = BUNDLE(coll, name='FNIRSI Companion.app', icon=icon, bundle_identifier='io.github.zombu4.fnirsi-companion',
                 info_plist={'CFBundleName': 'FNIRSI Companion', 'CFBundleDisplayName': 'FNIRSI Companion',
                             'CFBundleShortVersionString': version, 'CFBundleVersion': version,
                             'NSHighResolutionCapable': True})
