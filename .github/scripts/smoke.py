"""smoke.py - the packaged program starts, stays up and ends when asked; the OCR engine inside the package starts.

    python3 -I .github/scripts/smoke.py EXECUTABLE [--seconds 8]
    python3 -I .github/scripts/smoke.py --ocr PACKAGE

Starts EXECUTABLE with --no-autoconnect (the program does not open any serial port) and QT_QPA_PLATFORM=offscreen
(no display needed), waits SECONDS and checks that the process is still running, then ends it and checks that it ended
within 30 s and that its output holds no Python traceback.  Ending: SIGTERM on macOS / Linux (the exit status must be 0,
-15 or 143); on Windows Process.terminate(), the only way to ask a program without a console window (status 0 or 1).
No meter is needed.  Exits with 0 when every check passes.

--ocr PACKAGE: PACKAGE is the program's executable, its folder or the .app.  The engine folder "ocr" is looked for where
packaging/companion.spec puts it (<folder>/_internal/ocr on Windows and Linux, <app>/Contents/Frameworks/ocr on macOS).
Checks: the engine, tessdata/eng.traineddata, tessdata/configs/tsv and the four licence files are there; with
TESSDATA_PREFIX set to the bundled tessdata, `tesseract --version` exits with 0 and names Tesseract and Leptonica, and
`tesseract --list-langs` exits with 0 and lists eng; on Windows the engine imports no Visual C++ runtime DLL (it is built
with the static runtime, packaging/ocr/build_tesseract.ps1).  Prints the size of the folder.
"""
import os
import signal
import struct
import subprocess
import sys
import tempfile
import time

GRACE = 30.0
OCR_TIMEOUT = 60.0
LICENCES = ('tesseract-LICENSE.txt', 'leptonica-LICENSE.txt', 'libpng-LICENSE.txt', 'zlib-LICENSE.txt')
CRT_DLLS = ('vcruntime', 'msvcp', 'api-ms-win-crt-', 'ucrtbase', 'concrt', 'vcomp')


def pe_imports(path):
    """Names of the DLLs in the import directory of a PE file (PE32 or PE32+)."""
    with open(path, 'rb') as f:
        d = f.read()
    pe = struct.unpack_from('<I', d, 0x3C)[0]
    if d[pe:pe + 4] != b'PE\0\0':
        raise ValueError('%s is not a PE file' % path)
    nsec, = struct.unpack_from('<H', d, pe + 6)
    optsize, = struct.unpack_from('<H', d, pe + 20)
    opt = pe + 24
    magic, = struct.unpack_from('<H', d, opt)
    imp_rva, _size = struct.unpack_from('<II', d, opt + (112 if magic == 0x20B else 96) + 8)  # data directory 1
    sections = []
    for i in range(nsec):
        vsize, va, rawsize, rawptr = struct.unpack_from('<IIII', d, opt + optsize + 40 * i + 8)
        sections.append((va, max(vsize, rawsize), rawptr))

    def offset(rva):
        for va, size, raw in sections:
            if va <= rva < va + size:
                return rva - va + raw
        raise ValueError('RVA 0x%x of %s is in no section' % (rva, path))

    names = []
    if imp_rva == 0:
        return names
    o = offset(imp_rva)
    while True:
        oft, _ts, _fwd, name_rva, ft = struct.unpack_from('<IIIII', d, o)
        if not (oft or name_rva or ft):
            return names
        n = offset(name_rva)
        names.append(d[n:d.index(b'\0', n)].decode('ascii', 'replace'))
        o += 20


def find_ocr(package):
    """The bundled engine folder of PACKAGE (executable, program folder or .app), or None."""
    exe = 'tesseract.exe' if sys.platform == 'win32' else 'tesseract'
    real = os.path.realpath(package)
    base = real if os.path.isdir(real) else os.path.dirname(real)
    for cand in (os.path.join(base, 'Contents', 'Frameworks', 'ocr'), os.path.join(base, '_internal', 'ocr'),
                 os.path.join(base, '..', 'Frameworks', 'ocr')):
        if os.path.isfile(os.path.join(cand, exe)):
            return os.path.normpath(cand), os.path.join(os.path.normpath(cand), exe)
    return None


def ocr_main(package):
    found = find_ocr(package)
    checks = [('OCR engine found in %s' % package, found is not None)]
    out = ''
    if found:
        folder, engine = found
        tessdata = os.path.join(folder, 'tessdata')
        checks.append(('engine is executable', os.access(engine, os.X_OK)))
        for rel in [os.path.join('tessdata', 'eng.traineddata'), os.path.join('tessdata', 'configs', 'tsv')] + \
                [os.path.join('licenses', n) for n in LICENCES]:
            checks.append(('%s present' % rel, os.path.isfile(os.path.join(folder, rel))))
        env = dict(os.environ, TESSDATA_PREFIX=tessdata)
        for args in (['--version'], ['--list-langs']):
            try:
                r = subprocess.run([engine] + args, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                   timeout=OCR_TIMEOUT)
                text = (r.stdout + r.stderr).decode('utf-8', errors='replace')
                rc = r.returncode
            except (OSError, subprocess.TimeoutExpired) as e:
                text, rc = str(e), None
            out += '$ tesseract %s\n%s\n' % (' '.join(args), text)
            lines = [ln.strip() for ln in text.splitlines()]
            checks.append(('tesseract %s exit status %s' % (args[0], rc), rc == 0))
            if args[0] == '--version':
                checks.append(('--version names Tesseract and Leptonica',
                               bool(lines) and lines[0].startswith('tesseract ') and
                               any(ln.startswith('leptonica-') for ln in lines)))
            else:
                checks.append(('--list-langs lists eng', 'eng' in lines))
        if sys.platform == 'win32':
            try:
                dlls = pe_imports(engine)
                crt = [n for n in dlls if n.lower().startswith(CRT_DLLS)]
                out += 'imports: %s\n' % ', '.join(dlls)
                checks.append(('no Visual C++ runtime DLL imported%s' % (' (%s)' % ', '.join(crt) if crt else ''),
                               not crt))
            except (OSError, ValueError, struct.error) as e:
                checks.append(('import table read (%s)' % e, False))
        size = 0
        for dirpath, _dirs, files in os.walk(folder, followlinks=True):
            size += sum(os.path.getsize(os.path.join(dirpath, f)) for f in files)
        print('smoke: OCR folder %s, %.1f MB' % (folder, size / 1e6))
    for name, ok in checks:
        print('smoke: %s %s' % ('PASS' if ok else 'FAIL', name))
    print(out, end='')
    return 0 if all(ok for _, ok in checks) else 1


def main(argv):
    if not argv:
        sys.exit(__doc__)
    if argv[0] == '--ocr':
        if len(argv) != 2:
            sys.exit(__doc__)
        return ocr_main(argv[1])
    exe = argv[0]
    seconds = float(argv[argv.index('--seconds') + 1]) if '--seconds' in argv else 8.0
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen')
    checks = []
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen([exe, '--no-autoconnect'], env=env, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL)
        end = time.time() + seconds
        while time.time() < end and proc.poll() is None:
            time.sleep(0.2)
        up = proc.poll() is None
        checks.append(('still running after %g s' % seconds, up))
        if up:
            if sys.platform == 'win32':
                proc.terminate()
            else:
                proc.send_signal(signal.SIGTERM)
            try:
                rc = proc.wait(timeout=GRACE)
                checks.append(('ended within %d s of the request' % GRACE, True))
                checks.append(('exit status %d accepted' % rc, rc in ((0, 1) if sys.platform == 'win32' else (0, -15, 143))))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                checks.append(('ended within %d s of the request' % GRACE, False))
        else:
            checks.append(('exit status of the early end: %d' % proc.returncode, False))
        log.seek(0)
        out = log.read().decode('utf-8', errors='replace')
    checks.append(('no traceback in the output', 'Traceback (most recent call last)' not in out))
    for name, ok in checks:
        print('smoke: %s %s' % ('PASS' if ok else 'FAIL', name))
    if not all(ok for _, ok in checks):
        print('--- program output ---')
        print(out)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
