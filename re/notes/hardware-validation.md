# Hardware validation log

Device: Ricoh SP 112SU, USB `05ca:0448`, interface 0 = scanner (vendor class,
no kernel driver), interface 1 = printer (`usblp`). Controller firmware
`2013/07/30 V1.01`, engine firmware `V1.11:03`, destination EU.
Host: Linux (Fedora-based), libusb 1.0.30, CUPS 2.4.19, Ghostscript 10.06.
Date: 2026-11-26.

## Confirmed on hardware

| Item | Result |
| --- | --- |
| Vendor GET without claiming any interface | Works; `usblp` stays bound, CUPS printing unaffected. Linux usbfs exempts vendor requests from the claim check. |
| GET wIndex | `wIndex = 1` (printer interface) accepted for every GET tried. |
| `0x09` status | `CODE=100001\r\n\x0c` (14 bytes). Printing showed `100013`, then back to `100001`. |
| `0x95` toner | `00 00 00 00 00 00 04 00` → band 4 = 31–40 %. |
| `0xC7` identity | `00 00 02 01 04 00`: destination 2 (EU), brand 1 (RICOH), PnP index 4 (SP 112SU). |
| `0x05` system info | Serial at +1, controller FW at +14, engine FW at +34 (as documented). |
| `0xC1` counters | Plausible values; u32[0] = u32[15] = total pages, incremented by 1 per printed page. |
| `0xA4`/`0xA5`/System/Printer/Copy settings GETs | All answer with the documented lengths and plausible values. |
| `0xD1`, `0xD2` GET (16 bytes) | Both return `01`. |
| Job log `0xA9` + `0xC3` | Record index must be in the **high byte** of wValue (`i << 8`); `wValue = i` returns record 0 for every index. Records carry the PJL `USERNAME`, `FILENAME`, `TIMESTAMP` of our stream. |
| Print stream | Our PJL + JBIG stream prints correctly (A4, 600 dpi, sent raw through the stock `usb://` queue). Printer job log shows *Completed*, page counter incremented. |
| Geometry | With raster placement at the imaging box, a 10 mm frame printed at 10.0 mm (±0.05 mm); outer frame at the 4.62 mm hardware margin is printed. |
| Fine text | 4 pt Helvetica legible. |
| Status polling while printing | GET every 2 s during a CUPS `usb://` job worked, no interference. |
| GET with wIndex `0x0100` | Works (what Windows' usbprint.sys sends: `interface << 8 \| alt`). |
| `0xD2` | `01` when Ready, `00` in Energy Saver Mode 2: an "engine awake" flag. |
| **Vendor SET, Windows framing** | `41 C2 0000 0100 0008 \| C2 00 00 00 00 01 00 01` (monitor attach) and the matching detach: accepted, printer kept answering (`ricoh-sp1xx write-test`, PASS). |
| `SET 0xA2 [00]` (List/Test print) | Accepted; status went `100014` (Printing report) → `100001` and a report page printed. |
| Settings writes (whole groups, vendor order) | `set paper_type=Plain` (Paper group A4, A5 rewritten unchanged), then `set low_humidity=on` and `=off` (`GET 0xD2`, then the System group A6, BC, AB, AC, AD, BD, BE, AF): all accepted, read back as written, panel and USB stayed responsive. A snapshot of all settings matched afterwards. |
| Manual duplex, 3 pages, long edge (`usb://` queue) | Page 1 printed; the tray then ran out of paper (`101015`). The user put the page-1 sheet back, turned over sideways (like a book page, same edge leading), and pressed Start: page 3 printed on its back. The printer then showed `102036` (Turn the paper over) and waited with no error light; the user took that for another paper shortage and loaded a fresh sheet, which got page 2 after Start. The blank pass for the odd last sheet then found an empty tray (`101019`, `E1`). Scans of the result at 600 dpi: the page-1/page-3 sheet shows each side through the other mirrored left-right at the same height (masked correlation 0.89, positions within 1–2 px of the prediction), i.e. **top at the same edge: book-style long-edge** with unrotated back pages when the same edge leads. The page-3 side, printed second, is lighter only where the "1" is on its reverse (second-pass transfer). Every side matches its decoded print-stream bitmap 1:1. |
| `ricohsp` backend | Runs as the job user (udev `uaccess`), claims only interface 1, sends the job and reports toner and status as CUPS markers/reasons. |
| Scanner (SANE `ricoh2`) | `ricoh2:libusb:BBB:DDD` (same USB device as the printer), `--mode Color\|Gray`, `--resolution 300\|600`. The PNM header announces more rows than are sent: 2550 × 3508 announced, 3504 rows received at 300 dpi; 5100 × 7016 announced, 7008 received at 600 dpi. scanimage's PNG writer then fails (truncated file, exit 1) and Qt rejects the PNM; the GUI's Scan tab reads the rows that arrived. Scan through the Scan tab: 300 dpi grey A4 in 6.6 s including saving, progress reported 0–100 %. |
| Start key on an idle SU | Starts a copy of whatever is on the scanner glass (normal panel behaviour, not driver related). |
| Android app (2026-11-27) | Samsung Galaxy Tab S9 FE, Android 16, printer on a USB-C dock, libusb through Android's USB permission (no USB reset). Status, counters and job log work; the app's test page printed and was logged Completed. Scans: grey 300 dpi and colour/grey 600 dpi; on Android every announced row arrives (3508 at 300 dpi, 7016 at 600 dpi). |
| Android Print menu (print service) | An image (300 dpi grey PNG of the test page) printed from Fossify Gallery through Android's print dialog with the app's process not running: the service was started by the system, its foreground notification allowed (`PROC_STATE_BFGS`), job sent in 2.4 s, printer job log *Completed*. 600 dpi scan of the sheet: content scale 0.951 across × 0.947 down (Fossify fits the image into the printable area: 0.957 expected), 20 ramp steps monotonic from 26 % to 96 % of paper white, 6 pt text sharp. Cancel from Android's print notification during a 100-page job (capture mode): stopped after page 19, stream ended with `PAGESTATUS=END`/`EOJ`, job *Canceled*. |
| Cancel with the printer out of paper (Print menu) | 100-page job, tray empty: `100003` → `100013` → `101015` (panel E1) after 25 s; the printer kept taking data until 2286 KB (page 9 of 100), then none. Cancel in Android's print notification: soft cancel at once, "stop now" exactly 10.0 s later, job *Canceled* 32 s after the tap (2 s write timeout + 20 s for the stream end, which the printer did not take). The cut job **stays on the printer**: still `101015` after 6 min (longer than every I/O-timeout choice). Stop: `100006` Cancelling job for 60 s, then `101019` (E1 again), job log "Processing", 0 pages. Start with the tray empty: `100003` → `100001` Ready, nothing printed. |
| Same, with the app keeping the cut stream open (fix) | Same stall (2286 KB, page 9) and forced stop; Android shows the job Canceled, the app shows "A cancelled job is still on the printer: press Stop on the printer" and retries the stream's end every ~3 s (printer takes no data). A second Print-menu job waits ("Waiting: a cancelled job is still on the printer"). Stop on the printer: the app's next retry got the rest of the stream through (`endStream` 0, ~3 s), the job log said *Cancelled* at once (no 60 s "Cancelling job"), and the waiting job started immediately and completed. The printer then shows `101019` (E1) for the empty tray. |
| Same through the CUPS backend (desktop, `build/ricohsp` run directly) | 15-page stream, tray empty: `101015`, writes stalled after 2,367,488 bytes. SIGTERM (as a CUPS cancel): the backend cut the filter-style stream on the stall, tried the end until its deadline and exited 26 s after the signal (under JobKillDelay); the cut file held the position (3118 bytes left in the open chunk, page and job open). The next job (an empty one) found it, the job log said *Processing*, and it waited with "press Stop on the printer". Stop: the end went through, the log said *Cancelled*, the cut file was removed and the empty job followed (`100006` Cancelling job, then `101019` for the empty tray). |

## Not working / open

| Item | Result |
| --- | --- |
| Odd-page duplex: blank pass | For an odd last page the driver sends a blank page marked `PURPOSE=MANUALDUPLEXEMPTYPAPER`; the firmware feeds the turned-over last sheet through again to keep the stack in order. An empty tray at that point gives `101019` (out of paper / misfeed), panel `E1`, and pressing Start ends the job. **Put every printed sheet back, including the last one.** Ricoh's own prompt (status monitor string 1651) only says to take out the printed paper, turn it over blank side up, put it back in the tray and press Start; it does not say which edge goes first. |
| Manual duplex end to end (run 2, CUPS `ricohsp://` queue, 2 blank sheets) | Page 1 printed, then `101015` (out of paper / misfeed) after 10 s; printing resumed 15 s later and page 3 printed; `102036` followed. CUPS showed "Out of paper / misfeed" with `media-empty-error`, then `com.ricoh-flip-stack-report`. After the stack was turned over and Start pressed: printing for 9 s, then `101019` and the printer cancelled the job with 2 pages counted (the first back sheet did not feed). The printer's job log said "Error" from the misfeed on although the job continued, and the backend took that as the end and left while the printer waited for the stack; fixed: the backend now waits until the printer is idle. Every run so far has had a feed error, which still needs explaining. User report: at `102036` there is no error light and `ricoh-monitor` popped up with the instructions; Start then continued the job (it did not start a copy). The turned sheets were not picked up ("happens often with more than one sheet"), and Start at that misfeed returned the printer to Ready instead of retrying. |
| **Long-edge back side, driver-made** | The run-2 page-1 sheet, turned over like a book page (same edge leading, blank side up), alone in the tray; page 2 of the same test printed as a one-sided job (`page-ranges=2`, i.e. exactly the unrotated back-side layout). Scans of both sides (600 dpi): the show-through of the "2" on the "1" side matches the left-right-mirrored page-2 bitmap (normalised correlation 0.58; unmirrored 0.40, top-bottom 0.38, 180° 0.42), and the mirrored text sits on the same lines as the front's, so **the top is at the same edge (book-style)**. Front/back registration from the same scan: 0.00 mm vertical, 0.43 mm horizontal. The CUPS job stayed active until the printer's job log said Completed (backend job following on hardware). |
| **1200 × 600 dpi** | `tests/data/hwtest1200.ps` via the CUPS queue (`Resolution=1200x600dpi`): stream A4 9922 × 7016, `RESOLUTION=1200`; printed and logged Completed (sheet fed skewed, 2.0°). Scan (600 dpi) fitted to the printed bitmap, compared with the 600 × 600 test page fitted the same way: aspect across/down 0.9938 vs 0.9949 (equal to 0.1 %), scale differences 0.2–0.3 % (sheet, skew). Ramp printed 10.1/20.1/28.7/38.7/51.2/59.5/69.4/79.3/91.5 % for 10…90 % input (within 1.5 points of linear; the same bitmap coverage as at 600 × 600 to ±0.002, so the dot-gain curves carry over). Line patches, 50 % coverage at 300 lpi: vertical 71.7 %, horizontal 73.0 % printed; 1/1200" lines at 600 lpi (only possible at 1200 dpi) 79.0 %, not merged to solid; single 1/1200" lines at 25 % coverage 25.0 %. Siemens star: wedges alternating across the page keep 50 % contrast down to r = 2.0 mm, those alternating down to r = 3.0 mm (printer + scanner; the scanner limits at ~0.35–0.5 mm periods). Independent re-measurement (frame lines, 30 mm square and circle, ramp patches located separately): aspect equal to the 600 × 600 print within 0.4 % at the page centre; across scale +0.28 % uniform (printer clock or a sheet shrunk by its earlier pass — fresh sheets in both modes would tell); a 0.62 % keystone from the skewed feed (0.31 % on the 600 × 600 print), not a mode effect. Ramp within 1.5 points of linear (about 2 after allowing for show-through from the back) vs 3.4 for 600 × 600; solid black denser (scanner 43.8 vs 54.5; mode or session not separable). |
| Not tried yet | Multi-byte setting writes (registration, timers), a complete multi-sheet back pass (this printer often fails to pick up two printed sheets at once), short-edge (tumble) back sides. |
| Vendor SET with a 4-byte prefix (wrong) | `SET 0x41/0xBD wIndex 1 wLength 5 data 00 00 01 00 01` timed out; every following control request timed out, the panel locked (two density LEDs lit). Power cycle recovered it; the setting was **not** applied. Cause: the firmware expects the full Windows frame (7-byte header + payload, see `set-framing-investigation.md`); the truncated frame left its control endpoint waiting. |

## Tone response

Measured by printing ramps and scanning them with the printer's own scanner
(SANE `ricoh2`, 600 dpi grey) — data in `tests/data/dotgain-sp112su-2026-11-26.json`
and `tests/data/calibration-sp112su-2026-11-26.json`.

* Ghostscript's `sGray` output (`cupsColorSpace 18`) darkens mid-tones
  (50 % → raster 108); the PPDs now use `W` (0), which passes values unchanged.
* Linear screens print far too dark (dot gain): 50 % → 61 %, 70 % → 83 %,
  90 % → solid. Ricoh's own Photo/Text screens contain a partial compensation
  (50 % ink → 42 % coverage).
* With the measured compensation (`src/dotgain.h`, first iteration) the
  corrected rows printed within +0…+6 points of linear (50 % → 50–52 %).
  The second iteration (current curves) refits all data to remove the
  remaining 70–90 % bias.
* **Installed driver, real CUPS chain** (`lp` of a PDF → pdftopdf →
  gstoraster with `W` raster → rastertoricohddst → stock `usb://` backend),
  11-step ramp, printed darkness in scanner units:

  | input % | 10 | 20 | 30 | 40 | 50 | 60 | 70 | 80 | 90 |
  |---|---|---|---|---|---|---|---|---|---|
  | before (sW raster, linear screen) | 9.7 | 23.8 | 39.3 | 56.6 | 69.2 | 80.6 | 91.5 | 98.4 | 102.6 |
  | now (W raster, curves v2) | 9.7 | 19.6 | 29.6 | 39.5 | 51.5 | 61.0 | 72.4 | 81.9 | 93.8 |

  Frame gap 5.38 / 5.34 mm (nominal 5.38). The inner frame measures
  188.8 × 277.1 mm (nominal 190 × 277): the 0.6 % horizontal shortfall
  appears identically in every scan and is probably the scanner's x scale.
