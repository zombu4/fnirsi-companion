"""Removing the program's data: Settings > Remove program data (WIZARD_DESIGN 7.2 / 7.3, decision D15).

macOS has no uninstaller and the .deb / AppImage do not touch the folders in a home directory, so the program offers
the two questions of the Windows uninstaller itself (packaging/windows/fnirsi_companion.iss, CurUninstallStepChanged),
with the same rules:

1. "settings and cache": the config and cache folders, removed whole, but only the program's default ones
   (paths.config_dir(), paths.cache_dir(); a --config-dir folder is not one) and never one that holds a folder of
   question 2 (a backups folder chosen inside them, for example): that one is kept and reported.
2. "recordings, calibration sessions, reference profiles and backups": the folders of those kinds now in use and
   their defaults under paths.documents_dir(). These folders can be chosen by the user, so only the program's own
   entries are deleted, by the names the program gives them:
     backups       folders LC1020E-<UID> and 2C53T-<UID> (devices/lc1020e.py and c2c53t.py backup_dir)
     recordings    <P>_*.csv and <P>-trend_*.csv, P = LC1020E, 2C53T or FNIRSI (core/record.py)
     calibrations  folders LC1020E-<UID> (core/qcal_session.py)
     references    dmmcheck-*.json, own-*.json, none-*.json (core/refprofile.py)
   <UID> is one or more upper-case hexadecimal digits. A folder is removed afterwards only when it is empty; the
   folders that still hold other files are reported.
"""

from __future__ import annotations

import os
import shutil

from . import paths

UID_DIGITS = frozenset("0123456789ABCDEF")
USER_KINDS = ("backups", "recordings", "calibrations", "references")


def own_folders(settings) -> list:
    """Question 1: the config and cache folders in use (each once) that are the program's default ones."""
    defaults = {os.path.normcase(os.path.normpath(paths.config_dir())),
                os.path.normcase(os.path.normpath(paths.cache_dir()))}
    out = []
    for kind, folder in settings.data_folders():
        folder = os.path.normpath(folder)
        if kind in ("config", "cache") and os.path.normcase(folder) in defaults and folder not in out:
            out.append(folder)
    return out


def _inside(path: str, folder: str) -> bool:
    p, f = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(folder))
    return p == f or p.startswith(f.rstrip(os.sep) + os.sep)


def user_folders(settings) -> list:
    """Question 2: [(kind, folder)] of the folders in use and the default folders, each pair once."""
    base = paths.documents_dir()
    pairs = [(k, f) for k, f in settings.data_folders() if k in USER_KINDS]
    pairs += [("backups", os.path.join(base, "Backups")), ("recordings", os.path.join(base, "Recordings")),
              ("calibrations", os.path.join(base, "Calibrations")), ("references", os.path.join(base, "References"))]
    out = []
    for kind, folder in pairs:
        p = (kind, os.path.normpath(folder))
        if p not in out:
            out.append(p)
    return out


def _uid_dir(name: str, model: str) -> bool:
    uid = name[len(model) + 1:]
    return name.startswith(model + "-") and len(uid) > 0 and all(c in UID_DIGITS for c in uid)


def _recording_of(name: str, prefix: str) -> bool:
    return name.endswith(".csv") and (name.startswith(prefix + "_") or name.startswith(prefix + "-trend_"))


def is_own_entry(kind: str, name: str, is_dir: bool) -> bool:
    """Whether `name` in a folder of `kind` is an entry the program created (the .iss IsOwnEntry)."""
    if is_dir:
        return ((kind == "backups" and (_uid_dir(name, "LC1020E") or _uid_dir(name, "2C53T")))
                or (kind == "calibrations" and _uid_dir(name, "LC1020E")))
    if kind == "recordings":
        return any(_recording_of(name, p) for p in ("LC1020E", "2C53T", "FNIRSI"))
    if kind == "references":
        return name.endswith(".json") and name.startswith(("dmmcheck-", "own-", "none-"))
    return False


def existing(folders) -> list:
    """The folders of `folders` (paths, or (kind, path) pairs) that exist, each path once, in order."""
    out = []
    for f in folders:
        path = f[1] if isinstance(f, tuple) else f
        if os.path.isdir(path) and path not in out:
            out.append(path)
    return out


def remove_own(folders, user_pairs=()) -> tuple:
    """Question 1 answered yes: removes each folder whole, except one that holds a folder of `user_pairs`
    ((kind, folder) of question 2). Returns (paths that could not be removed, folders kept for that reason)."""
    failed, kept = [], []
    for folder in folders:
        if not os.path.isdir(folder):
            continue
        if any(_inside(u, folder) for _k, u in user_pairs):
            kept.append(folder)
            continue
        try:
            shutil.rmtree(folder)
        except OSError:
            failed.append(folder)
    return failed, kept


def clean_user(pairs, doc_base: str | None = None) -> tuple:
    """Question 2 answered yes: deletes the program's own entries of each (kind, folder), the names collected
    before anything is deleted; then removes each folder (and doc_base, the program's Documents folder) when it is
    empty. Returns (failed paths, folders kept because they still hold other files)."""
    failed = []
    for kind, folder in pairs:
        if not os.path.isdir(folder):
            continue
        try:
            entries = [(e.name, e.is_dir(follow_symlinks=False)) for e in os.scandir(folder)]
        except OSError:
            failed.append(folder)
            continue
        for name, is_dir in entries:
            if not is_own_entry(kind, name, is_dir):
                continue
            path = os.path.join(folder, name)
            try:
                if is_dir:
                    shutil.rmtree(path)
                else:
                    os.remove(path)
            except OSError:
                failed.append(path)
    for folder in existing(pairs) + ([doc_base] if doc_base else []):
        try:
            if os.path.isdir(folder) and not os.listdir(folder):
                os.rmdir(folder)
        except OSError:
            failed.append(folder)
    return failed, existing(pairs)
