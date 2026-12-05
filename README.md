# FNIRSI Companion

A desktop program for the **FNIRSI 2C53T** (oscilloscope / multimeter / generator) and the **FNIRSI LC1020E** (LCR
meter) running the rewritten firmware:

- 2C53T firmware: <https://github.com/zombu4/fnirsi-2c53t-firmware-rewrite>
- LC1020E firmware: <https://github.com/zombu4/fnirsi-lc1020e-firmware-rewrite>

It talks to the meter over the meter's USB serial control channel. It is a native window (Qt for Python / PySide6): no
web server and no browser.

## Both meters, detected by themselves

The program looks at the USB devices, recognises each meter by its USB vendor / product ID and serial number, connects,
and shows the pages of the attached model. A second meter plugged in appears in the device list; unplugging and
re-plugging is followed without restarting the program. Ports are matched by VID:PID and serial number, never by port
name.

| Meter  | USB IDs (VID:PID)                                   |
|--------|------------------------------------------------------|
| 2C53T  | 2E3C:2C53 (application), 2E3C:5720 (update drive)    |
| LC1020E| 19F5:1020 (application), 19F5:5740 (update drive)    |

## Pages

The window has a sidebar with one item per page (Ctrl+1..9 switch them), a header with the meter's firmware,
bootloader, port and status chips, and a status line with the last message and the link counters.

- **Live**: the reading on a seven-segment display as the meter shows it (annunciators, quantity, the LC1020E's
  secondary reading), the meter's keys, the model's measurement controls (LC1020E: the LCR lists, HOLD and the screen;
  2C53T: the multimeter function, hold and relative), statistics (min, max, mean, standard deviation, count), a limit
  test, the recording and the last 10 minutes of the trend.
- **Trend**: the readings over time as a plot, with time window, auto or fixed scale and two cursors.
- **Log**: record to CSV, with triggers (every reading, interval, change, limit).
- **Meter**: model, firmware text, serial, bootloader, last update result, battery; firmware update from a file or from
  the GitHub releases of the firmware repositories; RESET and power off.
- **Screen**: capture the meter's screen and save it as PNG.
- **Diagnostics**: the model's diagnostic commands, the table of all meter keys and the event list.
- **Settings**: folders, CSV format, connection, release check, theme (system, dark, light).
- 2C53T pages: Oscilloscope, Generator, Files, Meter settings.
- LC1020E pages: Compare, Calibrate (the calibration wizard, [below](#calibration-wizard-lc1020e)), Meter settings
  (settings, calibration, calibration area (advanced), backup and restore).

## Install

Download the file for your system from the [Releases](https://github.com/zombu4/fnirsi-companion/releases) page and
check it against `SHA256SUMS`. Every package carries the OCR engine (Tesseract with its English model) that reads a
photographed reference certificate for the calibration wizard; nothing else needs to be installed for it.

### macOS

Open `FNIRSI-Companion-<version>-macos-arm64.dmg` (Apple silicon) or `...-macos-x86_64.dmg` (Intel) and drag
"FNIRSI Companion" onto Applications. If the disk image says it is not signed, `First start - READ ME.txt` on it
lists the steps macOS asks for the first time.

### Windows

Run `FNIRSI-Companion-<version>-windows-x64.exe`. It installs for all users and asks Windows for administrator rights;
`/CURRENTUSER` on the command line installs for the current user only.

### Linux

- **.deb** (Debian, Ubuntu): `sudo apt install ./FNIRSI-Companion-<version>-linux-amd64.deb`. The package depends on
  `libxcb-cursor0` and installs the udev rule below; plug the meter in again after the first install.
- **AppImage**: `chmod +x FNIRSI-Companion-<version>-linux-x86_64.AppImage` and run it. It carries `libxcb-cursor0`. An
  AppImage cannot install the udev rule: copy it yourself (below).

#### udev rule

Without the rule a normal user may not open the meter's serial port ("permission denied"). The rule
`packaging/linux/60-fnirsi.rules` gives the logged-in user access (`TAG+="uaccess"`) and keeps ModemManager from probing
the meters (`ENV{ID_MM_DEVICE_IGNORE}="1"`) for the four VID:PIDs in the table above:

```sh
sudo cp packaging/linux/60-fnirsi.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=tty --action=add
```

Then unplug and re-plug the meter. (The AppImage also carries the file under `usr/share/doc/fnirsi-companion/`.)

### Uninstall

- **Windows**: Settings > Apps, or "Uninstall FNIRSI Companion" in the Start menu. Everything the installer put into
  the program folder is removed. Then two questions, both answered **No** unless you click Yes:
  1. "Also remove the program's settings and cache?" (the folders `FNIRSI Companion` in `%APPDATA%` and
     `%LOCALAPPDATA%`). A folder that holds one of your data folders (a backups folder chosen inside it, for
     example) is kept, and the last message names it.
  2. "Also remove your recordings, calibration sessions, reference profiles and the backups of your meters'
     calibration?" The backups are the only copy of each meter's calibration, serial and options outside the meter.
     Only the files and folders the program created are removed (meter backup folders `LC1020E-<id>` and
     `2C53T-<id>`, calibration session folders `LC1020E-<id>`, recordings `LC1020E_*.csv`, `2C53T_*.csv`,
     `FNIRSI_*.csv` and their `-trend_*.csv` files, reference profiles `dmmcheck-*.json`, `own-*.json`,
     `none-*.json`); anything else you keep in those folders stays, and the last message lists the folders that were
     kept.

  A silent uninstall (`unins000.exe /VERYSILENT`) removes the program and keeps all your data.
- **macOS**: quit the program, use **Settings > Remove program data** if you want your data gone (the same two
  questions), then move FNIRSI Companion from Applications to the Trash.
- **Linux**: `sudo apt remove fnirsi-companion` removes everything the .deb installed (the program in
  `/opt/fnirsi-companion` with its OCR engine, the menu entry, the udev rule). The AppImage is one file: delete it.
  Your own folders in your home directory are touched by neither; **Settings > Remove program data** removes them.

## Calibration wizard (LC1020E)

The **Calibrate** page of the LC1020E walks you through a calibration of the meter's gain with known resistors. This
section is the guide to it, step by step.

### 1. What it does

It makes the LC1020E's readings from 100 ohm to 100 kohm more exact at its six test frequencies (60 Hz, 100 Hz,
120 Hz, 1 kHz, 10 kHz, 100 kHz) and takes about 30 minutes from "Start" to "Finish". The meter reads your known
resistors, the program works out a gain correction for each range it can correct and writes it into the meter's own
calibration area. The factory calibration is never changed: the write adds a new record, the previous record stays as
the copy to roll back to, and the calibration can be undone (step 11). Ranges below about 100 ohm and above 100 kohm
keep the factory correction. The calibration is done at one test level; readings at the other levels get the same
correction and keep their own small level difference.

### 2. What you need

- The LC1020E with the rewritten firmware. The first page ("Meter check") checks everything by itself and shows each
  check green or red with the reason: the firmware answers in the expected protocol and calls itself LC1020E; it has
  its own calibration area, takes setting changes directly, has 60 Hz as its sixth frequency and its own short / open
  sweep; the meter is on the measure screen, HOLD is off, no calibration is running and it is not switching off; the
  frequency list is 100, 120, 1000, 10000, 100000, 60 Hz in this order; the meter's current settings can be put back at
  the end; the calibration area belongs to this meter, holds no newer format and has no transfer left open; the
  backups folder can be written. Next is possible only when every check is green. On this page you also choose the
  test level (preset to the level the meter is at).
- The USB cable.
- References, one of:
  - a **DMMCheck Plus** with its calibration certificate (its 100 ohm, 1 kohm, 10 kohm and 100 kohm resistors), or
  - **your own resistors** near 100 ohm, 1 kohm, 10 kohm and 100 kohm and a multimeter whose accuracy you can look up
    in its manual.
- The short bar, or the meter's clips clipped together.

### 3. Before you start

- Meter on the measure screen, HOLD off.
- Use the same leads for the whole session: the corrections are worked out for the readings with these leads.
- A quiet table. Do not touch the leads or the part while the meter reads.
- Typing or scanning a new certificate does not have to count against the 30 minutes: "Prepare references" on the
  first page of the wizard does it before the session starts.

### 4. Entering the certificate (DMMCheck Plus)

- **Typing it**: a table with the serial number, calibration date, temperature and the four resistor values (the
  capacitors and inductors can be entered too; this calibration does not use them). Tick "matches my sheet" for each
  value. Save is possible only when every needed value is ticked. A resistor value more than 2 parts in 1000 away from
  its nominal value is shown red and cannot be ticked until you type it again.
- **Scanning it**: take the photo straight from above in good light and save it as JPEG or PNG (a phone's HEIC photo:
  save it as JPEG first). Choose the photo, drag the four handles onto the four corners of the table and press
  "Read". Each row shows what was read next to the matching strip of your photo: correct what is wrong and tick each
  value. When the reading fails, the same table opens with whatever was read filled in and nothing ticked.
- **Saving it**: the profile is saved in `Documents/FNIRSI Companion/References`. Next time choose it from the list;
  the wizard shows its values once more and asks "Is this still your sheet?".

### 5. Your own resistors

For each resistor you enter, from your multimeter and its manual: the reading; the stated resistance accuracy on that
range as "plus or minus (a parts of the reading + n counts)" and the size of one count; and the reading with the
multimeter's leads clipped together after its relative / zero function (enter 0 for a 4-wire reading). Zero the
multimeter's leads first and read each resistor right before the session, at the same room temperature (the
resistors' temperature coefficient is not known to the program and not included).

What the wizard does with it: it writes a correction only where it can improve the meter. For each frequency and range
it compares the meter's error before with how well your resistor is known; a correction is written only when the error
is clearly larger than that uncertainty (at least twice the expected uncertainty after the correction, both with a
coverage factor of 2) and never where the result could end worse than before. Everything else keeps the factory
correction, and the result page says why in words, for example "Your 1 kOhm reference is known to 5e-4 of its value;
the meter's error at 1 kHz is smaller than that: left unchanged".

### 6. The run

The page names the part to connect next and where (for the DMMCheck Plus, for example, "posts either side of 100R").
Connect it and press **Continue**. While the meter reads, the page shows the part, the frequency, the range, a progress
bar, the time so far and the time still expected. After the resistors come the short (leads clipped together or the
short bar), the open (nothing connected, leads apart) and the short again.

At each resistor the wizard first checks at 1 kHz that the meter reads the value of the profile within 1 part in 50.
If not it asks, for example, "The meter reads 9.98 kOhm, the profile says 1.0000 kOhm: is the right part connected?";
after three misses the run stops. "Start" stays disabled while the expected time is over 30 minutes, and the page names
the parts to leave out.

**Cancel** works at every moment except while the meter is being put back. The wizard stops at its next request to
the meter and then puts the meter back the way it found it (frequency, level, bias, speed, range, and the calibration
area unlocked); that part cannot be cancelled. Nothing is written to the meter before the "Write" page, so after a
cancel the meter's calibration is as it was. If a step of putting the meter back fails, the page names it and offers
"Restore again"; nothing can be written until that succeeds.

### 7. The result page

A table per reference and frequency: "before" (what the meter read against the reference value), "expected after"
and the status "corrected" or "keeps the factory correction". One line per frequency says whether it will be corrected
or why not. Ranges that keep the factory correction are explained in words, for example: "The 100 kOhm range at
10 kHz and 100 kHz keeps the factory correction: at those two frequencies references above 10 kOhm are not used
(their stray capacitance makes them no longer pure resistances)". The level note says at which level the calibration
was done. "Details" holds the full fit report. Next is possible when at least one frequency will be corrected;
otherwise the page says why and offers "Finish without writing".

### 8. Writing

The page says what will be written (the corrected frequencies) and which other parts of the meter's current record the
new record does not carry over. Then, each step with its result line:

1. a backup of both copies of the meter's settings;
2. the confirmation: type `OK` (Confirm works only while the field holds exactly `OK`; without it nothing is sent);
3. a backup of the meter's own calibration area (both slots, an `.ocal` file), then the write;
4. the read-back: the new record is the active one, holds the frequencies written, no part of it was rejected, it reads
   back byte for byte as sent, and both settings copies are unchanged.

If the read-back finds a difference, the wizard stops on this page, lists the differences and offers "Undo this write"
(and, if a settings copy changed, "Restore the settings copies from" the backup of step 1). "Undo this write" is offered
only in the session that sent the write and only while the meter still uses that record; otherwise roll back from
Meter settings > Backup. If the write itself ends in an error, the wizard never sends it again: it asks the meter what
happened. A record was stored: the read-back runs. Nothing was stored: the page says "nothing was committed", and a new
write needs a new `OK`. A transfer was left open, the meter cannot say, or the read-back could not be finished: the
wizard stops, shows what the meter reports and offers "Check the calibration area again" and the backups; Write stays
off. Cancel is not possible during steps 3 and 4. A session finished later ("Finish the interrupted calibration") does
not compare the settings copies again: they may have changed since (a short or open taken in between).

### 9. Short and open again

After a new gain record the meter wants its short and open calibration taken again (the record card on Meter settings
shows it until then). The leads are still shorted from the run, so the short comes first, then the open. Before each,
the lead check reads the leads three times, 2 s apart: the short needs less than 1 ohm all three times, the open more
than 100 kohm. Otherwise nothing is started and the page says, for example, "The leads read 5e7 ohm, not a short: clip
the leads together and press Check again". Each kind then makes its own settings backup and runs the meter's own
sweep; afterwards the factory table in both settings copies is compared with that backup. A change stops the wizard
with "Restore copy A / B from" the backup file. If the meter's answer to the sweep is lost (cable, timeout), the meter
may still be measuring: wait until it shows its measure screen, then press "Check the factory table"; only after that
comparison can the sweep be started again. When both are done the meter must no longer ask for a retake. You can
cancel between the short and the open; a running sweep runs to its end. If you leave the wizard here, the first page
offers "Finish the interrupted calibration" next time.

### 10. The after-check table

Each reference is read again at each frequency (60 Hz to 100 kHz): five readings at least 2 s apart, and their median.
The table shows before, after, the spread (lowest to highest of the five) and whether the meter applied the new
correction. A reading worse than before by more than its own spread is marked for you to look at; nothing is changed
by itself. The last page ("Finish") sums up what was written, which ranges keep the factory correction, the before /
after table, the backups made and the session folder ("Show files"), and saves the summary as `summary.txt`.

### 11. Undo

Meter settings > Backup: roll back the meter's own calibration area (typed `OK`; the previous record becomes the
active one), or restore an `.ocal` backup file. Whether the short and open have to be taken again after an undo is
not yet established; the record card on Meter settings says when the meter asks for it.

### 12. Messages and what to do

| Message about | What to do |
|---|---|
| wrong firmware, protocol or capability (Meter check) | install the rewritten LC1020E firmware with its own calibration area (Meter page, firmware update); only reads were sent |
| wrong screen, HOLD on, calibration running, settings that cannot be put back | put the meter on the measure screen, HOLD off, let a running calibration end, then check again; during a run the wizard stops and puts the meter back |
| backup failed | make the backups folder (Settings) writable, free some space; nothing was changed |
| "is the right part connected?" | connect the part the page names, at the place it names, and press Continue |
| lock lost, keep-alive missed, unexpected lock state | the run stopped and the meter was put back: check the USB cable and start again |
| another meter on the link | reconnect the meter you started with; the run stopped and the meter was put back |
| run data refused | the run's data are not complete: nothing is written; run again |
| putting the meter back failed | press "Restore again"; nothing is written until it succeeds |
| the write ended in an error | follow the page: a stored record gets its read-back, "nothing was committed" needs a new `OK`, an open transfer stops the wizard (keep the backups) |
| after-check could not put the settings back | the failed steps are named (also in the summary): press "Restore again", or set them on the meter by hand |
| the end of the short / open sweep is not known | wait for the meter's measure screen, then "Check the factory table" |
| no frequency would be corrected | "Finish without writing"; check the references and their values |
| the correction fails the program's value checks | nothing is written; run again, and check the references |
| "not confirmed, nothing was sent" | type exactly `OK` |
| read-back difference | "Undo this write"; restore the settings copies if offered |
| lead check: not a short / not open | clip the leads together, or separate them with nothing connected, and press Check again |
| factory table changed | "Restore copy A / B from" the file named |
| the meter still asks for a retake | take the short and open again |
| meter switch refused | wait until the running step has ended |

### 13. Where the files are, and what the uninstaller asks

- Each session: `Documents/FNIRSI Companion/Calibrations/LC1020E-<meter id>/<date-time>/`, with `session.json` (the
  steps, for finishing an interrupted session), `raw.jsonl` (every reading), `run.json`, `fit-report.txt` and
  `fit-report.json`, `body.bin` (what was written), `write.json`, `retake.json`, `check.json` and `summary.txt`; a
  health check writes `health.json` and `health-report.txt` instead. "Show files" on the last page opens the folder.
- The backups: `LC1020E-<meter id>` in the backups folder (Settings; by default `Documents/FNIRSI Companion/Backups`).
- The reference profiles: `Documents/FNIRSI Companion/References`.
- Removing the program: [Uninstall](#uninstall). On Windows the uninstaller asks about your data (answer No to keep
  it); on macOS and Linux **Settings > Remove program data** asks the same two questions. The backups are the only copy
  of your meter's calibration, serial and options outside the meter: keep them unless you are sure.

### 14. The health check without references

The third choice of the references page runs the same readings with any stable resistors whose values you do not
know. It shows whether the meter's neighbouring gain steps agree with each other (against their nominal factor of 2
per step), how much the readings of each range scatter, and the leads' residual impedance (short) and admittance
(open). It cannot correct
the meter, because no known value was used, so it never writes anything: no write, no short / open retake and no
after-check follow it.

## Run from source

Python 3.11 or later.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt      # Windows: .venv\Scripts\python
.venv/bin/python -m fnirsi_companion
```

`--no-autoconnect` starts the program without opening any serial port. On Linux Qt's xcb plug-in needs the system
package `libxcb-cursor0`.

The photo scan of a reference certificate needs Tesseract. Run from source, the program uses the one named by the
environment variable `FNIRSI_TESSERACT`, else a `tesseract` found on `PATH` (Debian / Ubuntu:
`sudo apt install tesseract-ocr tesseract-ocr-eng`; macOS with Homebrew: `brew install tesseract`). Without it the
values are typed in.

## Tests

No meter and no display are needed:

```sh
QT_QPA_PLATFORM=offscreen .venv/bin/python -m unittest discover -s tests -v
```

The test that runs the OCR engine is skipped when no Tesseract is found. GitHub Actions (`.github/workflows/build.yml`)
runs the tests on macOS, Windows and Linux on every push and pull request (with Tesseract installed on macOS and
Linux). A tag `vA.B.C` also builds the packages, starts each one and the OCR engine inside it
(`.github/scripts/smoke.py`), checks that the Windows uninstaller removes the program folder and keeps user data, and
attaches the packages to the release.

## Build the packages yourself

```sh
python -m pip install -r requirements.txt pyinstaller==6.22.3
python packaging/make_icons.py build/icons
python packaging/third_party.py build/THIRD_PARTY_LICENSES.txt
sh packaging/ocr/build_tesseract.sh ocr        # Windows: pwsh -File packaging\ocr\build_tesseract.ps1 ocr
OCR_DIR=$PWD/ocr APP_ICON=$PWD/build/icons/fnirsi-companion.icns pyinstaller --noconfirm packaging/companion.spec   # .ico on Windows
```

`build_tesseract.sh` / `.ps1` download the pinned sources of zlib, libpng, Leptonica and Tesseract and the English
model of tessdata_fast, check each against its SHA-256 and build a Tesseract that links only the system's C / C++
runtime (CMake 3.22 or later and a C / C++ compiler needed; on Windows Visual Studio 2022 or later with the C++ tools). The
package build stops without `OCR_DIR`.

Then `packaging/make_dmg.sh` (macOS), `packaging/windows/fnirsi_companion.iss` with Inno Setup (Windows),
`packaging/linux/build_appimage.sh` or `build_deb.sh` (Linux); the commands are in the workflow.

## Licence

The program is under the non-commercial licence in [LICENSE](LICENSE). Third-party software bundled with the builds
(Python, PySide6 / Qt under the LGPLv3, pyqtgraph, numpy, pyserial, certifi; the OCR engine Tesseract and its
English model under the Apache License 2.0, with Leptonica, libpng and zlib built into it) keeps its own licences;
their texts, and where the Qt and PySide6 sources are, are in `THIRD_PARTY_LICENSES.txt` inside each package. The
engine's licence files are also next to it, in the folder `ocr/licenses` of the program.
