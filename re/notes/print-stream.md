# SP 110/111/112 "DDST" print stream — as produced by the Windows driver

Source: `RXEG2GDI.inf` package `r74516xx` (driver 1.0.1.1, 2015-12-17).
Binaries were unpacked with `re/tools/szdd.py` and analysed statically in IDA.
Addresses are virtual addresses in the x64 images:

| Image | Base | Role |
| --- | --- | --- |
| `rxeg2io.dll` | `0x40a00000` | PDL back end: PJL, dot count, toner save, JBIG chunking |
| `rxeg2iime.dll` | `0x40200000` | Monotype imaging engine: JBIG encoder (`ImxJBIG*`), halftoning |
| `rxeg2iui.dll` | `0x180000000` | Driver UI: writes the private option block read by `rxeg2io` |

The PDL is advertised as `image/Meihua` in `rxeg2mf2asp112sucfg.xml`
(a Monotype UPD 2.0 device description).

## Stream layout

All PJL lines end in CR LF. `UEL` = `ESC % - 1 2 3 4 5 X`.

```
UEL @PJL                                         job start   (0x40a04270)
@PJL SET TIMESTAMP=YYYY/MM/DD HH:MM:SS                       localtime
@PJL SET FILENAME=<document name, max 80 chars>
@PJL SET COMPRESS=JBIG                                       (0x40a03e60)
@PJL SET USERNAME=<GetUserNameA>
@PJL SET COVER=OFF
@PJL SET HOLD=OFF
  for each page:                                 page start  (0x40a04550)
  [@PJL SET MANUALDUPLEX=FLIPSIDE]               first back side only
  @PJL SET PAGESTATUS=START
  @PJL SET COPIES=<n>                            (QTY=<n> path exists but is never enabled)
  @PJL SET MEDIASOURCE=<source>
  @PJL SET MEDIATYPE=<type>
  @PJL SET PAPER=<name>  | @PJL SET PAPER=CUSTOM
  @PJL SET PAPERWIDTH=<XD>                       pixels, = JBIG width
  @PJL SET PAPERLENGTH=<YD>                      pixels, = JBIG height
  @PJL SET RESOLUTION=600 | 1200
  [@PJL SET PURPOSE=MANUALDUPLEXEMPTYPAPER]      blank filler page (0x40a04e50)
    for each JBIG chunk:                         (0x40a03c60)
    @PJL SET IMAGELEN=<chunk bytes>
    <chunk bytes>
  @PJL SET DOTCOUNT=<black pixels on page>
  @PJL SET PAGESTATUS=END                        (0x40a04210)
@PJL EOJ                                         job end     (0x40a04440)
UEL CR LF
```

### Value tables

`MEDIATYPE` (driver name → PJL, table at `0x40a20ec0`, 9 entries, case-insensitive):

| Driver | PJL |
| --- | --- |
| Plain | `PAPER` |
| Transparency | `TRANSPARENCY` |
| Thick (UI "Heavy") | `CARDSTOCK` |
| Envelope | `ENVELOPE` |
| Thick1 | `THICK1` |
| Thick2 | `THICK2` |
| Thin | `THIN` |
| PlainAndRecycle (default) | `PLAINRECYCLE` |
| Recycle | `RECYCLE` |

Note: earlier open-source filters sent `PLAIN`, `RECYCLED` — neither string exists in the
Windows driver.

`MEDIASOURCE` (`dmDefaultSource` → PJL, table at `0x40a20f50`):

| dmDefaultSource | UI | PJL |
| --- | --- | --- |
| 257 | Tray 1 (default) | `TRAY1` |
| 258 | Bypass / manual feed | `MANUALFEED` |
| 263 | Auto select | `AUTO` |

`PAPER` (size in 1/1000 inch → PJL, table at `0x40a20f80`, 15 entries). A page
matches when both portrait-normalised dimensions are within 100 thousandths of an
inch; otherwise, or when the private flag `iscustompaper` is set, `PAPER=CUSTOM` is
sent.

| W × H (mil) | mm | PJL |
| --- | --- | --- |
| 8500 × 11000 | 215.9 × 279.4 | `LETTER` |
| 8268 × 11693 | 210 × 297 | `A4` |
| 5846 × 8268 | 148.5 × 210 | `A5` |
| 4134 × 5827 | 105 × 148 | `A6` |
| 7165 × 10118 | 182 × 257 | `JISB5` |
| 5039 × 7165 | 128 × 182 | `JIS B6` (with a space) |
| 5500 × 8500 | 139.7 × 215.9 | `INVOICE` |
| 7677 × 10630 | 195 × 270 | `16K` |
| 7757 × 10748 | 197 × 273 | `16K_197x273` |
| 7243 × 10237 | 184 × 260 | `16K_184x260` |
| 7248 × 10500 | 184.1 × 266.7 | `EXECUTIVE` |
| 8500 × 14000 | 215.9 × 355.6 | `LEGAL` |
| 8000 × 13000 | 203.2 × 330.2 | `8x13` |
| 8500 × 13000 | 215.9 × 330.2 | `8.5x13` |
| 8250 × 13000 | 209.5 × 330.2 | `8.25x13` |

Custom sizes accepted by the UI: 90–216 mm × 148–356 mm.

`PAPERWIDTH = (width_mil × dpi_x + 500) / 1000`,
`PAPERLENGTH = (height_mil × dpi_y + 500) / 1000` (integer division). The bitmap is
the full sheet; the device description gives hardware margins of 0.182 in on every
side.

## Raster and JBIG

* 1 bit per pixel, 1 = black. One bit-plane (`ImxJBIGEncoderInit` is called once
  for monochrome, four times only for colour devices).
* `ImxJBIGImageBegin(enc, {XD, YD}, 128)` → BIH written at `0x4038cd90`:

  | Field | Value |
  | --- | --- |
  | DL, D, P, fill | 0, 0, 1, 0 |
  | XD, YD | page size in pixels (big endian) |
  | L0 | **128** (always) |
  | MX, MY | 0, 0 |
  | Order | `0x03` (ILEAVE \| SMID) |
  | Options | `0x48` (LRLTWO \| TPBON); `0x40` if `IMX_JBIGFLAG_DISABLE_TPBON` |

  jbigkit equivalent: `jbg_enc_options(&s, JBG_ILEAVE|JBG_SMID, JBG_LRLTWO|JBG_TPBON, 128, 0, 0)`.
  jbigkit's default L0 is `YD/35` capped at 128, so short pages (A6 at 600 dpi) differ
  unless L0 is forced.
* Output chunking (`0x40a03bc0`): the first buffer holds 65556 bytes (64 KiB plus the
  20-byte BIH), every later buffer 65536 bytes. Each non-empty buffer is preceded by its
  own `IMAGELEN`.

## Dot count

`0x40a02ea0`: for each scan line, every byte (last byte masked to the image width,
table `0x40a21470`) is added through a 256-entry popcount table (`0x40a21070`) to a
per-page counter. The count is taken **after** toner-save masking. The printer uses it
for its toner estimate — earlier filters hard-coded 10 or 1132782.

## Toner save

Private option `tonersave` (DEVMODE offset 0x4c8). When set, each byte of the 1-bit
line is ANDed with `mask[line & 31][byte_index & 3]` (`0x40a20e40`, 32 × 4 bytes);
the line counter restarts at 0 on each page. Pattern (hex per row):

```
rows 0-2, 8-10, 16-18, 24-26 : 0f 0f 0f 0f
rows 3, 11, 19, 27           : 1f 1f 1f 1f
row  4, 20                   : f1 f0 f1 f0
row 12, 28                   : f0 f1 f0 f1
rows 5-6, 13-14, 21-22, 29-30: f0 f0 f0 f0
rows 7, 15, 23, 31           : f1 f1 f1 f1
```

Toner save is therefore a host-side effect; no PJL command is sent.

## Blank pages

Private option `ignoreblankpage` (0x4c4). When set, page headers are buffered and a
page whose dot count is 0 is not emitted. The vendor implementation still leaks
part of the header; a clean reimplementation simply drops the page.

## Manual duplex

* Private option `manualduplex` (0x5d4) sets capability bit `0x200` (`0x40a03680`),
  which makes the Monotype engine reorder pages.
* The UI's `duplexManualFrontReverse`, `duplexManualBackReverse` and
  `duplexBackRotate` all resolve to 0 for this model (no `ManualDuplex` element in the
  device XML; `rxeg2iui.dll` `0x180017fd0`, `0x180018010`, `0x180018050`). Order is
  therefore: all front sides (1, 3, 5, …) in order, then the back sides (2, 4, 6, …)
  in order, without rotation.
* Before the first back side the driver emits `@PJL SET MANUALDUPLEX=FLIPSIDE`.
  The printer stops with status 102036 and the status monitor shows its manual-duplex
  instruction (string resource 1651): take out the printed sheets, put them back in
  the tray turned over with the blank side up, then press Start. This is a firmware
  feature; the host does not wait.
* If the document has an odd number of pages, the last sheet's back side is a blank
  page carrying `@PJL SET PURPOSE=MANUALDUPLEXEMPTYPAPER` (all-white JBIG image,
  `DOTCOUNT=0`).

## Tone curve (brightness / contrast)

`0x40a05550(lut, contrast, brightness)` builds the RGB→grey LUT (weights 74/155/27 of
256). For grey input `i` in 1..254, with `c` = contrast and `b` = brightness in
−50..50:

```
kb = ((b + 50) / 100 * 2 - 1);  kb = kb / (1.001 - |kb|)
g  = kb >= 0 ? 1 / (kb + 1) : 1 - kb             # gamma
kc = ((c + 50) / 100 * 2 - 1);  kc = kc / (1.001 - |kc|)
x  = pow(i / 255, g) * 2 - 1
y  = kc > 0 ? (kc + 1) * x / (|x| * kc + 1)
            : x / ((1 - |x|) * |kc| + 1)
out = (int)((y + 1) * 255 * 0.5 + 0.5)
```

0 and 255 map to themselves. A second table is built with `brightness − 25`
(floored at −50). Positive brightness lightens.

## Halftoning

Three threshold screens are loaded from the `HALFTONES` resources of `rxeg2io.dll`
(`0x40a03110`), chosen by resolution:

| Resource | Size | Character |
| --- | --- | --- |
| `PHOTO.600X600.HFT` | 128 × 128 | 45° clustered dot (~106 lpi) |
| `TEXT.600X600.HFT` | 75 × 75 | fine clustered dither |
| `OFF.600X600.HFT` | 5 planes, 128 × 128 | plane 4 = line screen |
| `*.1200X600.HFT` | 192 × 96, 128 × 64, 240 × 120 | same screens for 1200 × 600 |

Format (`re/tools/hft.py`): `"tHsG"`, u32 plane count, then per plane
`{u16 plane, u16 1, u32 offset, u32 size}`; at `offset`: u16 width, u16 height,
u16, u16, then `width × height` threshold bytes (1–255). A pixel is black when
`255 − grey ≥ threshold`.

The UI's `ditheringtext/graphic/photo` options select which screen applies per GDI
object class.

## Private DEVMODE block

The full option table of `rxeg2io.dll` (`0x40a20000`, 64-byte entries:
type, member name, offset, size, keyword) is reproduced by
`python3 -I re/tools/dump_io_options.py`.
