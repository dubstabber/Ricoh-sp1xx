# ricoh-sp1xx — Linux driver and utility for Ricoh SP 110/111/112 printers

An open-source CUPS driver and status utility for the Ricoh SP 110, SP 111
and SP 112 series (plain, SU and SF models, "DDST" GDI printers). It is a
clean re-implementation of Ricoh's Windows driver and its *Smart Organizing
Monitor*, based on static analysis of Ricoh's official Windows driver and
utility (notes in [`re/notes/`](re/notes)).

<p align="center">
  <a href="screenshots/ss-linux.png"><img src="screenshots/ss-linux.png" height="480" alt="ricoh-monitor on Linux: the Status tab showing a Ricoh SP 112SU through a print server, ready, with toner, paper, counter and CUPS queue"></a>
  &nbsp;
  <a href="screenshots/ss-android.png"><img src="screenshots/ss-android.png" height="480" alt="The Android app: printer status through a print server, and the Print section with paper size, quality, halftone, scanned text, paper type, copies and toner save"></a>
</p>
<p align="center"><em><code>ricoh-monitor</code> on Linux (left) and the Android app (right)</em></p>

## What you get

| Component | What it does |
| --- | --- |
| `rastertoricohddst` (CUPS filter) | Converts pages to the printer's PJL + JBIG stream, byte-compatible with the Windows driver |
| `ricohsp` (CUPS backend) | Sends jobs over USB and reports toner level and printer errors to CUPS |
| PPDs for 9 models | SP 110/111/112, SU and SF variants; all Windows paper sizes the printer can feed |
| `ricoh-sp1xx` (CLI) | Status, toner, counters, job log, printer settings and test pages, with `--json` output |
| `ricoh-monitor` (GUI) | Replacement for Smart Organizing Monitor (PySide6), with a Print tab for PDFs, photos and text files and a Scan tab for the SU/SF flatbed |
| Android app (`android/`) | Print and scan from a phone or tablet over USB OTG, plus status |
| `ricoh-sp1xx-encode` (`ddst-encode`) | Encodes PBM/PGM/PPM pages into a print stream (the monitor's Print tab, testing, printing without CUPS) |
| `ricoh-sp1xx-server` | Live printer status and settings for the Android app, on a print server (`server-setup.sh`) |
| `tests/hw/calibration.py` | Print-and-scan tone calibration using the printer's own scanner |

### Improvements over earlier Linux drivers

Earlier drivers (Gurich, the `pstoricohddst-gdi` shell filter, the macOS
port) guessed parts of the protocol. Comparing against the Windows driver
showed several differences, now fixed:

* **Media type and source names** — the printer expects `MEDIATYPE=PAPER`
  for plain paper, `RECYCLE` (not `RECYCLED`) and `MEDIASOURCE=MANUALFEED`
  (not `BYPASS`).
* **Real dot count** — the printer uses `DOTCOUNT` for its toner estimate;
  older filters sent a constant. Now it is the exact black-pixel count.
* **JBIG parameters** — stripe height fixed at 128 lines like Windows
  (jbigkit's default differs on short pages such as A6), vendor chunking
  (first chunk 65556 bytes, then 65536).
* **Exact sheet geometry** — page sizes in pixels are computed the way the
  Windows driver does (e.g. A4 at 600 dpi is 4961 × 7016), and the CUPS
  raster (which covers only the imageable area) is placed at its true
  position on the sheet (verified to ±0.05 mm on paper).
* **Correct grey values** — the PPDs request untransformed grey rasters;
  Ghostscript's sGray output darkened mid-tones by about 20 levels.

New features ported from the Windows driver:

* **Two-sided printing with the printer's own prompt.** The printer has a
  firmware-assisted manual duplex mode: the driver prints all front sides,
  sends `MANUALDUPLEX=FLIPSIDE`, and the printer waits (status "Turn the
  paper over"; no error light, so `ricoh-monitor` comes to the front) until
  you put the stack back and press **Start**. Long- and short-edge binding,
  odd page counts and multiple copies are handled. When it waits:
  take out *all* printed sheets in the order they came out, including the
  last one (for an odd page
  count the printer feeds it once more and leaves its back blank; a missing
  sheet ends the job with a paper error, `E1`), remove any other paper,
  turn the stack over like a page of a book so the blank sides face up and
  put it in the tray with the edge that came out first going in first.
  Flatten curled sheets and push the stack all the way in: if the printer
  fails to pick up a sheet in the back pass, pressing Start cancels the job
  (Windows behaves the same). To recover, put the stack back the same way
  and print just the back sides as a one-sided job:
  `lp -o page-set=even file.pdf` (long-edge binding; for an odd page count
  CUPS adds a blank last page, which keeps the stack in step).
  Back sides are laid out like Ricoh's Windows driver does (not rotated for
  long-edge binding), so keeping the same leading edge gives book-style
  pages; this was checked on paper.
* **Toner saver** — the vendor's 4×4 toner-save mask (about 54 % toner).
* **Brightness and contrast** — the vendor tone curve, bit-exact.
* **Measured tone correction** — laser dot gain made a linear 50 % grey
  print about 61 % dark. Compensation curves measured on an SP 112SU with
  its own scanner bring the printed ramp to within a few percent of linear
  (better than Ricoh's built-in screen curves). `RicohToneCorrection=False`
  turns it off.
* **Halftone choice** — photo (clustered dot), text (fine screen), graphics
  (line screen), error diffusion or pure black and white. Screens are
  generated; you can optionally import Ricoh's own screens from your copy
  of the Windows driver (`ricoh-sp1xx-import-halftones`).
* **Skip blank pages**, **hardware copies** (sent once, printed *n* times)
  and correctly collated copies.
* **Status in CUPS** (with the `ricohsp` backend): toner level, cover open,
  out of paper, toner empty, cartridge missing, flip-the-stack prompt…
  The backend follows each job in the printer's own job log until it is
  printed, so a CUPS job stays active while the printer waits for the stack
  to be turned over and reports whether the printer completed, cancelled or
  failed it. A job cancelled on the printer (Stop) ends as cancelled in CUPS
  too, and the printer's verdict stays as the job's message
  (job-printer-state-message, which IPP clients such as the Android app
  read).
* **Cancel while the printer is stuck** (out of paper, misfeed): the
  backend stops within CUPS's kill delay and keeps the cut stream's
  position in `/var/cache/cups/ricohsp-SERIAL.cut`; the printer still holds
  the job (E1). The next job sends the rest of it first, as soon as the
  printer takes data: it shows "press Stop on the printer", and after Stop
  the printer cancels the old job and the new one follows. If the printer
  ended the job itself (Stop then Start, a power cycle), nothing is sent.

## Installing

Build dependencies:

```sh
# Fedora
sudo dnf install gcc make cups-devel jbigkit-devel libusb1-devel gettext
# Debian, Ubuntu
sudo apt install build-essential libcups2-dev libjbig-dev libusb-1.0-0-dev gettext
# Arch Linux
sudo pacman -S --needed base-devel cups libusb jbigkit
sudo systemctl enable --now cups.service
# Alpine, postmarketOS
doas apk add build-base cups cups-dev libusb-dev pkgconf gettext python3
doas adduser root lpadmin
doas rc-update add cupsd default && doas rc-service cupsd start
```

Alpine does not package jbigkit: `install.sh` downloads its source
(checksum-verified) and builds it in. CUPS there lets only the `lpadmin`
group change printers, and root is not in it, hence the `adduser` line.
On Arch, `base-devel` already brings `gettext` and `pkgconf`.

The utility (`ricoh-monitor`) needs PySide6, with its Qt PDF module
(QtPdf) for printing PDFs, and pycups:

```sh
# Fedora (QtPdf: qt6-qtpdf, a dependency)
sudo dnf install python3-pyside6 python3-cups
# Debian 13, Ubuntu 24.10 and newer, LMDE 7 (PySide6 is split into modules)
sudo apt install python3-pyside6.qtwidgets python3-pyside6.qtpdf python3-cups
# Arch Linux (pyside6's QtPdf needs qt6-webengine, an optional dependency)
sudo pacman -S --needed pyside6 qt6-webengine python-pycups
# Alpine, postmarketOS (QtPdf: qt6-qtwebengine, a dependency; not on armv7)
doas apk add py3-pyside6 py3-pycups
```

Debian 12, Ubuntu 24.04 and Linux Mint 22 (based on Ubuntu 24.04) do not
package PySide6: install it with pip, with the X11 libraries the Qt in
pip's PySide6 needs (without `libxcb-cursor0`, ricoh-monitor stops at
start with "xcb-cursor0 or libxcb-cursor0 is needed to load the Qt xcb
platform plugin"):

```sh
sudo apt install python3-pip python3-cups libxcb-cursor0 libxcb-icccm4 \
  libxcb-image0 libxcb-keysyms1 libxcb-render-util0 libxkbcommon-x11-0
pip install --user --break-system-packages PySide6
```

`--break-system-packages` lets pip install into your home folder
(`~/.local`) next to the system's Python, which these releases otherwise
refuse. Do not use a virtual environment: `ricoh-monitor` runs the
system's `python3`, and started from the menu it does not see one.

Elsewhere, with pip: `pip install PySide6`, the whole of it
(PySide6-Essentials alone has no QtPdf), and on X11 the distribution's
xcb-util-cursor. Without QtPdf the Print tab still prints photos and text
files, and says which package to install for PDFs.

```sh
./install.sh            # build, install, migrate existing Ricoh queues
./install.sh --keep-usb # same, but keep the stock usb:// backend
```

`install.sh` installs the filter, backend, PPDs (`/usr/share/ppd/ricoh-sp1xx`),
the CLI, the GUI and a udev rule that lets the logged-in user query the
printer. Existing Ricoh SP 1xx queues keep their names; they are switched to
the new PPD and, unless `--keep-usb` is given, to the `ricohsp://` backend.
Queues that print through a [print server](#print-server) (`ricohnet://`)
get the new PPD of their model too and keep their URI.

To add a printer by hand:

```sh
lpinfo -v | grep ricohsp
sudo lpadmin -p Ricoh_SP_112SU -E -v 'ricohsp://RICOH/SP%20112SU?serial=…' \
     -P /usr/share/ppd/ricoh-sp1xx/Ricoh-SP_112SU.ppd
```

Optional — use Ricoh's original halftone screens (from the unpacked Windows
driver, e.g. `r74516xx/DISK1`), then enable *Use imported Ricoh screens*:

```sh
sudo ricoh-sp1xx-import-halftones path/to/DISK1
```

## Printing options

| Option | Values |
| --- | --- |
| `PageSize` | A4, Letter, Legal, A5, A6, B5, B6, Executive, Statement, 16K ×3, 8×13, 8.5×13, 8.25×13, Quarto, Letter Plus, Postcard, Kai 16/32, envelopes, custom 90–216 × 148–356 mm |
| `MediaType` | PlainAndRecycle (default), Plain, Recycle, Thin, Thick1, Thick (heavy), Envelope, Transparency |
| `InputSlot` | Tray1, Manual (bypass), Auto |
| `Resolution` | 600dpi, 1200x600dpi (1200 dpi across the page, 600 down; same tone, sharper edges across; test page `tests/data/hwtest1200.ps`) |
| `Duplex` / `sides` | None, DuplexNoTumble, DuplexTumble (printer-assisted manual duplex) |
| `Collate` / `collate`, `sheet-collate` | True (default: whole sets), False (each page *n* times, sent once and copied by the printer) |
| `RicohTonerSave` | False, True |
| `RicohBrightness`, `RicohContrast` | −50 … 50 in steps of 10 |
| `RicohHalftone` | Photo, Text, Graphics, Diffusion, Threshold |
| `RicohScanText` | Off (default), Darker, Bold, Bolder (scanned pages, see below) |
| `RicohToneCorrection` | True (measured dot-gain compensation, default), False |
| `RicohSkipBlankPages` | False, True (one-sided jobs) |
| `RicohVendorScreens` | False, True (needs imported screens) |

Example: `lp -d Ricoh_SP_112SU -o sides=two-sided-long-edge -o RicohTonerSave=True file.pdf`

**Scanned text** (`RicohScanText`) is for scanned documents, PDFs whose
pages are pictures (a scanned invoice, a letter photographed with a
phone), which print faint and thin: grey or faded text becomes solid
black and the paper and its grain white. Bold and Bolder also make the
strokes 1 or 2 printer dots (0.04 or 0.08 mm) thicker on each side.
Fills, white text on dark boxes and photos are kept. It works on whole
pages and applies to every page of the job, not only to the scanned ones.
For barcodes and QR codes use Darker: Bold and Bolder can close their
narrow gaps. In `ricoh-monitor` it is one of the print defaults of each
queue (*Print Defaults* tab), like the other options here, and a printer
setting of its [Print tab](#print-tab).

Example: `lp -o RicohScanText=Bold file.pdf`

## Status utility

```sh
ricoh-sp1xx status        # status, toner, tray paper, page counter
ricoh-sp1xx watch         # follow status changes (e.g. the flip-the-stack prompt)
ricoh-sp1xx info          # model, serial, firmware versions
ricoh-sp1xx counters      # print/copy/scan/jam counters
ricoh-sp1xx joblog        # the printer's own job log
ricoh-sp1xx get           # all printer settings (energy saver, I/O timeout, ...)
ricoh-sp1xx --json status # machine-readable, used by the GUI
ricoh-monitor             # graphical utility
```

Everything above is verified on an SP 112SU
([`re/notes/hardware-validation.md`](re/notes/hardware-validation.md)).
Reading never claims a USB interface, so it does not disturb printing or
scanning. Settings are changed with `ricoh-sp1xx set NAME=VALUE` (or the
GUI's *Printer Configuration*) and test/configuration pages printed with
`ricoh-sp1xx report test|config`:

```sh
ricoh-sp1xx set energy_saver_2_timer=5 io_timeout="60 sec"
ricoh-sp1xx report config
```

Writes use the exact control-request framing of Ricoh's Windows stack
(decoded from Microsoft's `usbprint.sys`); a different framing can lock the
printer's USB interface until it is switched off, which is how this was
found ([`re/notes/set-framing-investigation.md`](re/notes/set-framing-investigation.md)).
Service mode, firmware update, factory reset and serial/identity writes are
deliberately not implemented. `RICOH_DISABLE_WRITES=1` makes the tool and GUI
read-only.

### Print tab

`ricoh-monitor`'s **Print** tab prints PDFs, photos (several at once, one
per page) and plain-text files on the printer selected at the top, with
the Android app's print panel and its settings. Pick them with *Choose
file…*, drop them on the tab, or start `ricoh-monitor FILE...` (the
desktop entry passes files on too). It renders every page itself at the
printer's resolution, PDFs with Qt's PDF module (pdfium, as Android does),
and pipes them into `ricoh-sp1xx-encode`, which applies the same pipeline
as the CUPS filter (tone correction, Scanned text, halftone, toner save,
JBIG, copies); the finished stream goes to the printer's CUPS queue as a
raw job, so it shows in the Status tab's jobs, where it can be cancelled.
*Cancel* stops while the pages are prepared, and cancels the job in CUPS
after that.

* PDF: pages (`1-3, 5, 8-`), scale (Auto: 100 % when the page is the
  paper's size, else fitted; Fit to printable area; Actual size),
  orientation (Auto turns landscape pages; Portrait; Landscape), bold text,
  last page first.
* Photos: fit to page, fill the page (crop) or actual size from the file's
  own resolution (photos without one are fitted), orientation, margins.
* Text (`.txt`, `.csv`, logs, text dropped from another application):
  font, size, margins, the file name and page numbers at the top, pages,
  last page first.
* Printer settings, for every format: paper size, 600 or 1200 × 600 dpi,
  halftone, Scanned text, paper type, copies (up to 99), toner save.

The settings are remembered per format; the pages and *Last page first*
start afresh with each document. The preview shows the first page to
print on its sheet, with notes when a setting does not work out (a wrong
page range, which also disables *Print*; photos without a resolution, or
cut at actual size). **Scanned text** ([`RicohScanText`](#printing-options))
is previewed as it prints: the page goes through the encoder at 600 dpi.
**Bold text** (Off, Slightly bolder, Bold, Extra bold) rewrites the PDF as
the Android app does, so that its text is drawn filled and outlined in its
own colour, 0.02, 0.035 or 0.055 em wider, without changing the layout;
text that is part of a scan or drawn as shapes cannot be made bold (the
note then points to Scanned text). Password-protected PDFs ask for their
password, which is kept only while the document is open.

**Click the preview** to inspect the sheet in a larger window. Zoom with
the mouse wheel, a pinch or the **−** and **+** buttons. Drag to move
around. Double-click to zoom in at the pointer or return to the whole
sheet. Use the arrows above the sheet or **Page Up** and **Page Down** to
review the selected pages in print order at the same zoom. **0** fits the
page to the window and **Esc** returns to the Print tab. An unlocked PDF
stays open throughout.

A print server's printer (added with *Print server…*) prints the same
way: the job goes into the local queue made for it, and the `ricohnet`
backend sends the finished stream to the server. The tab asks the server
whether its scanner is in use (when *Print* is pressed, and again right
before the job goes to CUPS) and does not print then, nor to a printer
this app is scanning on; the Scan tab in turn does not scan a printer the
Print tab is printing on (a scan resets the printer). A printer without a
CUPS queue cannot be printed to: the tab says to run `install.sh` or to
connect a print server (or that CUPS cannot be asked: no pycups, or
`cupsd` not running).

`make install` installs the encoder (`build/ddst-encode`) as
`ricoh-sp1xx-encode`; the tab uses `$RICOH_SP1XX_ENCODE` if set, then
`build/ddst-encode` in a source checkout. It also prints without CUPS or
a GUI, for example from Ghostscript's pages, and with `-G` it writes each
page's grey after the Scanned text step as PGM instead of a print stream
(`-P WxH` box-filters it down to that size: the tab's preview):

```sh
gs -q -sDEVICE=pgmraw -r600 -o - doc.pdf | ricoh-sp1xx-encode -T doc.pdf > job.prn
lp -d Ricoh_SP_112SU -o raw job.prn
ricoh-sp1xx-encode -G -S Bold -P 480x679 < page.ppm > preview.pgm
```

## Tone calibration (optional)

The built-in curves were measured on one SP 112SU. To measure your own
printer with its scanner (SU/SF models):

```sh
python3 tests/hw/calibration.py make cal.prn --uncorrected
lp -d YOUR_QUEUE -o raw cal.prn
scanimage --mode Gray --resolution 600 --format=pnm > cal.pnm
python3 tests/hw/calibration.py measure --uncorrected cal.pnm cal.json
python3 tools/make-dotgain.py cal.json > src/dotgain.h && make
```

Without `--uncorrected` the page shows the current correction, which is a
quick way to check it.

## Scanner

The SP 111SU/112SU scanner is driven by SANE's stock `ricoh2` backend
(`scanimage -L`), so no scanner driver is needed. `ricoh-monitor` has a
**Scan** tab on top of it: it picks the selected printer's scanner, scans
in colour or grey at 300 or 600 dpi with a progress bar and cancel, shows a
preview and saves each page as PNG, JPEG, TIFF or PDF with the resolution
recorded in the file (`scan-001.png`, `scan-002.png`, … in the chosen
folder; *Save As…* writes the last scan elsewhere). Device status polling
pauses while the scanner runs.

`ricoh2` announces a few more lines than it sends (3508 for 3504 at
300 dpi, 8 at 600 dpi), so `scanimage --format=png` fails with a truncated
file; the Scan tab reads scanimage's PNM output instead. The first read
`ricoh2` hands out is not image data either: it gives out its read buffer
before filling it (61200 bytes of leftover memory, nearly all zero: a black
band of 24 lines at 300 dpi grey, 12 at 600 dpi), the image follows, and the
image's last lines no longer fit the announced size. The Scan tab (also for
`net:…:ricoh2:…` scanners through saned) and the Android app drop that band
and fill the lines it pushed out with white, so a scan has the announced
size (2550 × 3508 at 300 dpi) and starts at the top of the glass; the
bottom 2.4 mm or less of the glass is lost.

## Print server

With the printer on an always-on Linux machine (a small board, an old
laptop, or a PinePhone on a USB-C dock running postmarketOS), other
computers and phones on the local network can print and scan through it.
[PRINT-SERVER.md](PRINT-SERVER.md) is a step-by-step guide, from the
packages to connecting each device and troubleshooting; in short:

```sh
./install.sh         # the driver, as on any machine
./server-setup.sh    # share the printers and the scanner
```

On postmarketOS or Alpine, first run `doas apk add build-base cups cups-dev
libusb-dev pkgconf gettext python3 sane-saned sane-backend-ricoh2 sane-udev sane-utils` and
`doas adduser root lpadmin`: CUPS there lets only the `lpadmin` group change
printers, and root is not in it. jbigkit is not packaged there, so
`install.sh` downloads its source (checksum-verified) and builds it in.

`server-setup.sh` marks the Ricoh queues as shared and lets CUPS listen on
its local networks only (`cupsctl --share-printers`). Avahi announces the
printers. saned serves the scanner to the detected local networks
(`--allow 192.168.1.0/24` picks them yourself). Shared queues abort a
failed job rather than stopping (`printer-error-policy=abort-job`), since
nobody on another device could resume them. The script also opens 631/tcp
(IPP), 5353/udp (mDNS), 6566/tcp and 10000–10100/tcp (saned): on Wi-Fi and
Ethernet only with `/etc/nftables.d` (postmarketOS), as a firewalld service
of its own (`ricoh-sp1xx`, default zone) on Fedora. `--no-scan` shares the
printers only (also after an earlier run that shared the scanner), and
`--undo` stops sharing.

It also sets up `ricoh-sp1xx-server` (port 6631/tcp, opened the same way;
`--no-status` leaves it out), which gives the Android app the printer's
live status, information, counters, job log and settings at any time, not
only while the backend prints. It runs as the system user `ricoh-sp1xx`
(allowed to open the printer by a udev rule that SANE's own rule overrides
when installed, the user being in group `scanner` then), answers the same
networks as saned, and reads the printer through `ricoh-sp1xx --json`, one
command at a time and with short caches. It sends nothing to the USB device
while a scan runs (it sees from `/sys` which interface the backend or
`ricoh2` holds) and reads the status at most every 10 s while printing.
Changing settings and printing the printer's test or configuration page
need a PIN: set it with `./server-setup.sh --pin` (stored as a PBKDF2
hash in `/etc/ricoh-sp1xx/server.conf`); without one the service is
read-only. Five wrong PINs lock that client out for 5 minutes; a change is
refused while the printer prints or scans, and is never repeated. The PIN
travels as plain HTTP on the local network, like everything else here.
`--undo` removes the service and keeps its configuration and PIN.

On the clients:

* **Linux:** install the driver there too (`./install.sh`), then press
  *Print server…* in `ricoh-monitor`, enter the server's address and
  *Connect* (*Remove* takes the printer away again). It adds the printer
  "Ricoh SP 112SU on SERVER (print server)" to this computer's CUPS with
  the driver's PPD, so every application (PDF readers, Firefox, text
  editors, …) prints to it with all the Ricoh options: this computer
  renders the job, and the driver's `ricohnet` backend sends the finished
  stream to the server's queue, whose backend passes it to the printer as
  it is and follows the job; cancelling it here cancels it there. The
  monitor shows that printer like one on USB: live status, job log,
  information, counters and settings from `ricoh-sp1xx-server` (changes
  and the printer's own pages ask for the server's PIN, which it can
  remember), or the local queue's state on a server without the service.
  Its Scan tab lists the server's scanner (it gives `scanimage` the
  server in `SANE_NET_HOSTS`) and does not start a scan there while the
  server prints; its [Print tab](#print-tab) prints there too, and not
  while the server's scanner is in use. Without the GUI, add the printer
  with the PPD of the server's model (`lpinfo -m | grep ricoh-sp1xx`; no
  `sudo` for members of CUPS's admin group, `wheel` on Fedora; an IPv6
  address goes in brackets):

  ```sh
  sudo lpadmin -p Ricoh_SP_112SU_on_SERVER -E \
       -v ricohnet://SERVER:631/printers/QUEUE \
       -m lsb/usr/ricoh-sp1xx/Ricoh-SP_112SU.ppd -o printer-is-shared=false
  ```

  The other printer you will see in print dialogs, named like
  "… @ SERVER", is the server's queue found by itself (driverless IPP).
  Its jobs reach the server as PDF and are rendered there with the server
  queue's defaults, without the Ricoh options (set those on the server:
  `lpadmin -p QUEUE -o RicohTonerSave=True`); only the "(print server)"
  printer has the driver's options.
* **Finished print streams** (from `ddst-encode`, or rendered by another
  machine's driver): `lp -h SERVER -d QUEUE -o raw job.prn`. The server's
  backend sends them, makes the copies and follows the job like any other.
* **Scanning:** add the server to `/etc/sane.d/net.conf`, or use
  `SANE_NET_HOSTS=SERVER scanimage -L`.

A phone as the server has to stay awake: sxmo suspends when idle, and a
suspended phone is off the network. Either create
`~/.cache/sxmo/sxmo.nosuspend` or add a check for the printer to a copy of
sxmo's `sxmo_hook_block_suspend.sh` in `~/.config/sxmo/hooks/`. Reserve the
server's address in the router's DHCP settings so clients can keep using
it. Ethernet on the dock is more dependable than Wi-Fi with power saving.

## Android app

`android/` is an Android app for printing and scanning with the printer
plugged straight into a phone or tablet (USB OTG cable or adapter, or a
USB-C dock), without a computer, or through a print server on the local
network (see [Print server](#print-server)). It needs Android 10 or newer,
with USB host support for the printer on USB. It runs the same C code as the desktop driver: the print pipeline
(tone correction, halftoning, JBIG stream, copies) and the `ricoh-sp1xx`
commands, opened through Android's USB permission system with libusb.

* **Print** PDFs, photos and plain-text files shared or opened to "SP 1xx
  Printer", or picked with Choose file: paper size, 600 or 1200 × 600 dpi,
  halftone, scanned text, paper type, copies, toner save; a built-in test
  page; Cancel after the current page or Stop now (the job is still ended
  cleanly for the printer). *Scanned text*, in the printer settings for
  every format (Off, Darker, Darker and bold, Darker and extra bold),
  makes scanned pages print darker and bolder, as
  [`RicohScanText`](#printing-options) does; while it is on, the preview
  is made the way the page prints, so it shows the result ("Preview
  without Scanned text" when that cannot be done). Each format has its own
  settings, remembered per format, and a preview of the first page to
  print.
  * **Tap the preview** to see it full screen. Pinch or use **−** and
    **+** to zoom, then drag to move around. Double-tap a detail to zoom
    in or double-tap again to fit the sheet. The arrows step through the
    selected pages in print order. **Close** or **Back** returns to the
    same document and settings, including an already unlocked PDF.
  * PDF: pages (e.g. `1-3, 5, 8-`), scale (Auto: 100 % when the page is the
    paper's size, else fitted; Fit to printable area; Actual size),
    orientation (Auto turns landscape pages; Portrait; Landscape), last page
    first, and bold text (Off, Slightly bolder, Bold, Extra bold): the app
    rewrites the PDF so that its text is drawn filled and outlined in its
    own colour, 0.02, 0.035 or 0.055 em wider, without changing the layout.
    Lines, pictures, invisible text (OCR layers), translucent text
    (watermarks) and text in Type 3 fonts stay as they are, as does text
    wherever an outline could change something else on the page (clipping
    text, text mixed with drawing operators); text that is part of a scan
    or drawn as shapes cannot be made bold (for scans there is Scanned
    text). The bold copy is made once per level, also for
    password-protected PDFs.
  * Password-protected PDFs: the app asks for the password (the user or the
    owner password). On Android 15 and newer, Android's own renderer opens
    them; on older versions (and for files Android refuses) the app decrypts
    a copy itself (the Standard security handler, revisions 2-6: RC4,
    AES-128 and AES-256; up to 96 MB). Neither needs Google Play or its
    system updates. The decrypted copy stays in the app's private cache while
    the document is open and is deleted when the next one opens or the app
    restarts; the password is never stored. A PDF whose only protection is
    an owner password (no password to open it) opens without asking. Files
    encrypted for certificate holders are not supported.
  * Photos: fit to page, fill the page (crop) or actual size from the
    file's own resolution (PNG pHYs, JPEG JFIF or EXIF; photos without one
    are fitted), orientation, margins.
  * Text (`.txt`, `.csv`, `.md`, logs, text shared by an app): font
    (monospace, sans serif, serif), size, margins, a header with the file
    name and page numbers, pages, last page first. UTF-8, UTF-16 (with a
    BOM) or Windows-1252; tabs every 8 columns; a form feed starts a new
    page; up to 5 MB.
* **Scan** in grey or colour at 300 or 600 dpi to PNG (8-bit grey with the
  resolution), JPEG or PDF in `Pictures/` or `Documents/SP 1xx Printer`, and
  share the result. The scanner protocol is that of SANE's `ricoh2` backend,
  without its USB reset.
* **Android's Print menu**: the printer appears as "Ricoh SP 112SU" (USB)
  in the Print dialog of any app that can print (browsers, photo and office
  apps...), also when the app itself is closed. Paper size and copies are
  chosen in that dialog; resolution, halftone, scanned text, paper type
  and toner save come from the app's own print settings (Android's dialog
  has no resolution control).
  Cancel there stops after the current page, or at once if the page does
  not end within 10 s (printer out of paper). If the printer had stopped
  taking data, the rest of the job stays on it (E1) and the app's
  notification says so: press Stop on the printer, and the app sends the
  job's end so the printer cancels it at once; new print jobs wait until
  then. (E1 stays while the tray is empty: load paper, or press Start.) Android asks once "Use SP 1xx
  Printer?". The app must have been allowed to use the printer (open it once
  after plugging the printer in). Jobs wait for a running scan or app job.
* **Print server**: tap *Print server…* once and enter the server's
  address (e.g. `192.168.88.7`); the app finds the shared Ricoh queue on
  it. While no printer is plugged in, jobs go there: the app renders them
  as for USB, with all its settings, and sends the finished printer stream
  as a raw IPP job, then follows the job on the server (Cancel cancels it
  there). With the server's live status service (ricoh-sp1xx-server, set
  up by server-setup.sh) the screen shows the printer itself, as over
  USB: its status, toner, tray paper, page counter, information, counters
  and job log, at any time; CUPS adds the queue's state (paused, jobs on the
  server). Without the service only what CUPS knows is shown (between jobs,
  what the backend saw during the last one). Android's Print menu lists the
  server too, as "Ricoh SP 112SU (print server)". **Scan** works there
  too, through the server's saned (SANE's network protocol), with the same
  modes, formats and sizes as over USB; the app drops `ricoh2`'s black
  first chunk and fills the lines it loses with white (at most the bottom
  2.4 mm of the glass). It refuses to start while the server is printing:
  `ricoh2` resets the printer's USB device at the start of a scan.
* **Status**: toner, tray paper, counters, firmware, the printer's job log.
* **Printer settings…**: every setting of the printer (paper size and type,
  energy saver, I/O timeout, registration, density, copy settings…),
  grouped as in Ricoh's utility, with their ranges; *Save* sends only the
  changed ones, once. Also the printer's own test and configuration pages.
  Over USB as is; through the print server it needs the server's PIN (asked
  once, optionally remembered on the device).
* Jobs and scans keep running in the background (a foreground service with
  a notification while they run).

Build (downloads libusb and jbigkit, checks their SHA-256):

```sh
cd android
./build.sh            # needs the Android SDK/NDK in ~/Android/Sdk and JDK 17/21
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

To publish an APK, build a release: debug builds have test hooks and are
signed with your machine's debug key. Create a signing key once (keep it
private and backed up: updates need the same key; the name you give in
`-dname` is visible to everyone who gets the APK):

```sh
keytool -genkeypair -keystore ~/sp1xx-release.jks -alias sp1xx \
        -keyalg RSA -keysize 4096 -validity 10000 -dname "CN=your-handle"
cat > android/keystore.properties <<'EOT'   # git-ignored
storeFile=/home/you/sp1xx-release.jks
storePassword=...
keyAlias=sp1xx
keyPassword=...
EOT
cd android && ./build.sh assembleRelease  # app/build/outputs/apk/release/app-release.apk
```

Linux binaries: `make install` strips them, and builds record source paths
relative to the project, so no local directory names end up in them.

Verified on a Samsung Galaxy Tab S9 FE (Android 16) through a USB-C dock:
status, printing (the printer's job log shows the job Completed), grey and
colour scans at 300 and 600 dpi, and the Print menu (a PDF through the
system print dialog, decoded page by page, and an image printed on paper
from Fossify Gallery with the app not running, checked by scanning it), and
the per-format settings (previews of each setting, and text pages captured
and decoded at 600 dpi). Not there yet:
two-sided printing from the app.

## Development

```sh
make            # build into build/
make test       # encoder, stream, PPD and CUPS-chain tests (no printer needed)
python3 tests/ddst_decode.py stream.prn --pbm-dir pages/   # inspect a stream
RICOH_SP1XX_TOOL=build/ricoh-sp1xx PYTHONPATH=gui python3 -m ricoh_monitor
```

The monitor run from the source tree prints with `build/ddst-encode`.

Layout:

```
src/        filter, backend, CLI and shared C code
ppd/        PPD generator (ppd/out/ after make)
gui/        ricoh_monitor PySide6 application
tests/      test suite and stream decoder
tools/      ricoh-sp1xx-import-halftones
re/notes/   protocol documentation from the reverse engineering
re/tools/   helpers used for the analysis (SZDD, PE, HFT readers)
udev/       device access rule
```

The reverse-engineering notes cite the addresses in the Windows binaries for
every finding so they can be checked. No Ricoh code is included in the
driver. A few small tables hold the same values as Ricoh's driver because
the printer needs them (PJL keywords, paper sizes, the toner-save
pattern); vendor halftone screens are only used if you import them from
your own copy.

## Licence

GPL-3.0-or-later.
