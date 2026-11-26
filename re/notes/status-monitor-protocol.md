# Ricoh SP 110 / 111 / 112 (SU, SF) — Smart Organizing Monitor protocol specification

Reverse-engineered from Ricoh **Smart Organizing Monitor v1.03**, `RXEG_STMON.exe`
(English x86 build, PE32 i386, SHA-256
`da1acb27ce134ee232ab5273b1386ed2b3fa463357ad99367caa7ad3ebdde3ad`). The other
x86 language builds of v1.03 share the same code and data layout; only the
resources differ. All analysis was static (disassembly in IDA Pro, no
execution). Ricoh's UI texts are not reproduced; strings are cited by resource
ID with a short description in our own words (§0).

The aim is a Linux/libusb re-implementation (PySide6 GUI). This document
describes **what the Windows utility sends and how it interprets the replies**.
It is not implementation code.

> **Correction (2026-11-26).** The SET framing in §0.1, §2.4 and §2.4.1
> (a 4-byte `[wIndex][len]` prefix, `wLength = n + 4`) is wrong, and sending
> it wedged a real SP 112SU until power-off. Decompiling Microsoft's
> `usbprint.sys` shows the whole IOCTL buffer is the data stage:
> `[bRequest][wValue BE][00 00][n LE][payload]`, `wLength = n + 7`, with
> `wIndex = (interface << 8) | alt` (0x0100 on SU/SF). The record index in
> the high byte of wValue is confirmed on hardware. See
> `set-framing-investigation.md` and `hardware-validation.md`.

## 0. Conventions

* **VA** = virtual address in `RXEG_STMON.exe` (image base `0x400000`).
  The EXE ships without debug symbols; names in parentheses are our own labels
  for the function at that address, e.g. `0x419df0 (flag_execute)`.
* **Confidence**: **C** = confirmed from code/data at the cited VA.
  **I** = inferred (reasoned from code plus external documentation, or from how a
  value is used, but not provable statically). **?** = cannot be determined
  statically. Facts that rest on tests with a real SP 112SU rather than on the
  EXE are marked *confirmed on hardware* and point to `hardware-validation.md`.
* "this+N" refers to byte offset N in the utility's single big state block
  (a ~90 KB struct passed to every dialog and thread); it is quoted only where it
  helps to follow the code.
* UI strings are cited by their ID in the EXE's string-table resource,
  followed where useful by a short description in our own words, e.g.
  `1758 (printer not detected)`. Ricoh's wording is not reproduced; short
  setting names (Paper Size, Toner Save, Off/On) are used as names.
* Multi-byte integers are little-endian unless stated otherwise.
* Helper scripts: `re/tools/stmon_tables.py` (dumps the model, status,
  request and flag tables from the EXE), `re/tools/dlgdump.py` (lists the
  controls of DIALOG resources that have already been extracted from the EXE;
  the templates have empty captions, so the labels come from the dialogs' init
  functions, Appendix A).

### 0.1 Executive summary

* The utility talks to the printer **only through USB vendor control requests**
  on endpoint 0, issued via `usbprint.sys`
  (`IOCTL_USBPRINT_VENDOR_GET_COMMAND` / `..._SET_COMMAND`). There is no
  bulk-pipe or PJL traffic except for **firmware update**, which is sent as a
  RAW spooler job (PJL header + image) through the print queue. **C**
* GET = `bmRequestType 0xC1`, SET = `0x41` (vendor, interface). **C** (values
  in code) / **I** (what `usbprint.sys` puts on the wire, see §2.4).
* 49 vendor-table entries (47 distinct request ids, §3.1), 9 requests issued
  directly from UI code (§3.3) and one status-text request (`0x09`, §4.1).
* Two wire-format details matter for a libusb port (§2.4):
  1. for table-driven requests the *record index* (log entry, speed-dial
     slot) ends up in the **high byte of wValue** (`wValue = index << 8`);
  2. for **SET** requests `usbprint.sys` forwards the utility's own header
     fields, so the data stage seen by the device is
     **`[wIndex lo, wIndex hi, len lo, len hi] + payload`** (4-byte prefix,
     `wLength = len + 4`). This is per Microsoft's documentation of the IOCTL;
     it must be confirmed with a USB capture or by read-back.
* Status = text reply to vendor request `0x09` (`CODE=nnnnnn`); 94 status
  records map codes to UI strings (§4).
* Facts from the ricoh-sp112-cups project's `docs/toner-status.md` re-checked
  and confirmed: request table `0x4353a0`, entry 5 = `0x95` / 8 bytes, band =
  u16 at offset 6 (read at `0x414664` in `parse_95_toner`), range formatter
  `0x40d900`; status request `0xC1/0x09`, wIndex `0x0100`, 1024 bytes (it comes
  from the separate table at `0x431674`, not from `0x4353a0`); status records
  at `0x431690` with string IDs at +128/+130. One refinement: band 0 is shown as
  empty (string 1116) whenever the device is connected; the "ambiguous" case is
  the gauge suppression rule of §5.1.

## 1. Architecture of the Windows utility (for orientation)

The program is a dialog app with five worker threads (created at
`0x401800 (WinMain)` and `0x405a80 StartAddress`):

| Thread | VA | Role |
|---|---|---|
| UI worker | `0x4051b0 (ui_worker_thread)` | Queues GET/SET "flags", parses results, updates controls, status text, pop-ups |
| I/O worker | `0x4022d0 (io_worker_thread)` | Executes flags against the device; polls status every 1 s; writes a heartbeat every 2 s |
| Reconnect | `0x4039a0 (reconnect_thread)` | Every 1 s: re-enumerates queues / re-opens the device when offline |
| Service timeout | `0x403a80 (service_mode_timeout_thread)` | Leaves service mode after 10 min without a keep-alive |
| Spawner | `0x405a80` (StartAddress) | Creates the UI worker, I/O worker and service-timeout threads (the reconnect thread is created by WinMain); runs the device-list refresh `0x406010` |

The UI and I/O threads communicate through files in `%APPDATA%` (CSIDL 26),
all prefixed with the sanitised queue name (`/ \ : * ? " < > |` → `_`):

* `<queue>SDCREG.ini`, section `[Flag]`: `SmonFlag` (1 = status polling on),
  `GetFlag`/`LastGetFlag`, `SetFlag`/`LastSetFlag` (flag numbers, §3.4),
  `USTATUS` (last 6-digit status code), `AutoSDCFlag` (1 = pop the window up on
  errors), `CurrentPrinterName`. Built at `0x411710 (setup_ipc_files)`. **C**
* `<queue>MonGet.bin`: concatenated GET replies, each block prefixed by a
  `u32` byte length (arrays of N records get one prefix of `N × size`).
  Written by `0x419440 (monget_append)` / `0x419c20`. **C**
* `<queue>MonSet.bin`: payloads for a SET, same `[u32 len][data]` framing,
  consumed in order by `0x419560 (monset_consume)`. **C**
* `<queue>SDCTimeStamp.ini` `[SDC Time Stamp] Time Stamp=<seconds of day>`,
  rewritten every 2 s by `0x412d10` (heartbeat, presumably for the language
  monitor). **C** (purpose **I**)

A Linux port does not need any of this; it only explains why the request
sequences in §3.4 look the way they do. The printer driver's language monitor
`rxeg2lmon.dll` also issues `IOCTL_USBPRINT_VENDOR_GET_COMMAND` and contains
the string `CODE=` (byte search). It was not analysed here.

## 2. Transport layer

### 2.1 Device discovery on Windows

1. `0x411bb0 (enum_ricoh_printers)`: `EnumPrintersW(PRINTER_ENUM_LOCAL, level 2)`;
   a queue is accepted if its **driver name** equals one of the nine model
   names below (`"RICOH SP 112 DDST"` etc.). Printer name, driver name and
   port name are stored. With several queues the default printer is
   preferred. The command line can also pass `port,driver,printer`
   (`0x401800`). **C**
2. `0x413090 (model_lookup_by_driver)` copies the model-table record (§2.2). **C**
3. `0x4135c0 (device_select_and_open)`: ports starting `LPT`, `COM`, `FIL`, `XPS`
   or empty are treated as "not connected". Only ports starting with `USB` are
   opened. It creates a transport object of kind 0 (`0x41a320 dev_create(.,0)`),
   sets transport kind 0 = usbprint (`0x41a460`, called at `0x413882`), the
   port name and the hardware-ID string with `&MI_01` (record +0x72). **C**
4. Open (`0x41a590 usbdev_open` → `0x41b990` → `0x41b590 usbprint_open_handles`):
   * `0x41aeb0 (usbprint_find_path_by_port)`: `SetupDiGetClassDevs` on
     **GUID_DEVINTERFACE_USBPRINT `{28d78fad-5a12-11d1-ae5b-0000f803a8c2}`**
     (`0x42dbf8`), for each interface reads
     `HKLM\SYSTEM\CurrentControlSet\Control\DeviceClasses\{GUID}\<path with \→#>\#\Device Parameters\Port Number`
     and formats `USB%03d`; the one matching the queue's port wins. Paths
     containing `#dot4#` are skipped. **C**
   * fallback `0x41b230 (usbprint_find_path_by_hwid)`: matches
     `SPDRP_HARDWAREID` against the model's `USB\VID_05CA&PID_04xx&MI_01`. **C**
   * `CreateFileA(path, GENERIC_READ|GENERIC_WRITE, FILE_SHARE_READ|WRITE, OPEN_EXISTING)`
     twice (a third open is skipped because the pipe index at obj+0x7C is −1).
     Only the first handle is used, for the IOCTLs; the read/write vtable slots
     (`0x41a6c0`, `0x41a6f0`) have no callers. **C**
5. **Identity check** (`0x4135c0` lines using `0x412f90`/`0x413010`): GET
   `0xC7` (6-byte engine-maintenance block, §10.3) — byte 3 must equal the model
   record's brand ID (1 = RICOH) and byte 4 the record's PnP index. On mismatch
   the utility shows string 1758 (printer not detected on the USB port) and
   sends nothing else. **C**

Dead code (never selected in v1.03): a `\\.\Usbscan%d\0` path
(`0x41b720`) that matches VID/PID with `IOCTL_GET_DEVICE_DESCRIPTOR`
(`0x80002018`) and would send requests with `IOCTL_SEND_USB_REQUEST`
(`0x80002024`, `IO_BLOCK_EX`), and a TCP/ICMP transport (`0x41a810`, `0x41ab20`).
The transport kind is set to 0 unconditionally (`0x413882`). **C**

### 2.2 Model table (`0x431068`, 9 × 172-byte records)

Record layout: `+0x00 char[40]` driver/queue model name, `+0x28 char[32]`
short name, `+0x48 u32` class index (0 printer, 1 SU, 2 SF), `+0x4C u32` brand
ID, `+0x50 u32` PnP index (must equal GET 0xC7 byte 4), `+0x54 char[30]`
hardware ID, `+0x72 char[30]` hardware ID with `&MI_01`, `+0x90..+0xA4` six
`u32` feature flags, `+0xA8 u32` class mask (1 / 2 / 0x10, used to select
status records). Feature flags (`0x40e100 config_tabs_for_model`, `0x413cf0`,
`0x4015d0`): `+0x94` System tab, `+0x98` Printer tab, `+0x9C` Copy tab,
`+0xA0` Fax tab + fax list prints, `+0xA4` Fax Log; `+0x90` (SF only = 1) is copied at
`0x413184` but never read (meaning **?**). **C**

| # | VA | Driver name | PID | Class | Brand | PnP idx | +0x90 | Sys | Printer | Copy | Fax | FaxLog | Mask |
|---:|---|---|---|---|---:|---:|---|---|---|---|---|---|---|
| 0 | 0x431068 | RICOH SP 110SF DDST | 0x0449 | 2 SF | 1 | 8 | 1 | 1 | 0 | 0 | 1 | 1 | 0x10 |
| 1 | 0x431114 | RICOH SP 111SF DDST | 0x0449 | 2 SF | 1 | 2 | 1 | 1 | 0 | 0 | 1 | 1 | 0x10 |
| 2 | 0x4311c0 | RICOH SP 112SF DDST | 0x0449 | 2 SF | 1 | 5 | 1 | 1 | 0 | 0 | 1 | 1 | 0x10 |
| 3 | 0x43126c | RICOH SP 110SU DDST | 0x0448 | 1 SU | 1 | 7 | 0 | 1 | 1 | 1 | 0 | 0 | 0x02 |
| 4 | 0x431318 | RICOH SP 111SU DDST | 0x0448 | 1 SU | 1 | 1 | 0 | 1 | 1 | 1 | 0 | 0 | 0x02 |
| 5 | 0x4313c4 | RICOH SP 112SU DDST | 0x0448 | 1 SU | 1 | 4 | 0 | 1 | 1 | 1 | 0 | 0 | 0x02 |
| 6 | 0x431470 | RICOH SP 110 DDST | 0x0447 | 0 printer | 1 | 6 | 0 | 1 | 1 | 0 | 0 | 0 | 0x01 |
| 7 | 0x43151c | RICOH SP 111 DDST | 0x0447 | 0 printer | 1 | 0 | 0 | 1 | 1 | 0 | 0 | 0 | 0x01 |
| 8 | 0x4315c8 | RICOH SP 112 DDST | 0x0447 | 0 printer | 1 | 3 | 0 | 1 | 1 | 0 | 0 | 0 | 0x01 |

* VID is always `0x05CA`. PIDs: `0x0447` printer only, `0x0448` SU
  (print + scan), `0x0449` SF (print + scan + fax + ADF). **C**
* The **PnP index** is the index into the PnP-name list of the service mode
  (`0x435100`: 0 SP 111, 1 SP 111SU, 2 SP 111SF, 3 SP 112, 4 SP 112SU,
  5 SP 112SF, 6 SP 110, 7 SP 110SU, 8 SP 110SF). Because SP 110/111/112 share a
  PID, **GET 0xC7 byte 4 is the way to tell the exact model** on Linux. **C**
* The utility always uses the `&MI_01` hardware ID for the fallback lookup, even
  for 0x0447 (which is not a composite device). Discovery normally succeeds by
  port number first. **C**
* Interface numbers are not stored in the EXE. The USB descriptors of the
  SP 112SU (0x0448) give scanner interface 0 and printer interface 1
  (`hardware-validation.md`). The SF (0x0449) is taken to use the same layout
  and the printer-only 0x0447 a single printer interface 0; the `&MI_01` IDs
  agree with this for SU/SF. *Confirmed on hardware* for 0x0448 (USB
  descriptors, `hardware-validation.md`), **I** for the others.

### 2.3 Windows API used per request

All device I/O goes through `0x41a480 (dev_vendor_request)(dev, bmRequestType,
bRequest, wValueArg, wIndex, wLength, buf)` →
`0x41a7c0` → `0x41bb50 (usb_vendor_ctrl_ioctl)`. Only `bmRequestType` 0xC1
and 0x41 are used; a 0xC1 call with a NULL buffer is refused (`0x41a493`). **C**

| Direction | IOCTL | Input buffer (built at `0x41bb50`) | Output buffer |
|---|---|---|---|
| GET (`bmRequestType` 0xC1) | `IOCTL_USBPRINT_VENDOR_GET_COMMAND` = `0x0022003C` | 3 bytes: `[bRequest][v_lo][v_hi]` where `v = bswap16(wValueArg)` | `wLength` bytes |
| SET (`bmRequestType` 0x41, test `(type & 0xF0) == 0x40`) | `IOCTL_USBPRINT_VENDOR_SET_COMMAND` = `0x00220038` | `7 + n` bytes: `[bRequest][v_lo][v_hi][wIndex lo][wIndex hi][n lo][n hi][payload n bytes]` | none |

* `0x41bd20 (usbprint_vendor_get_ioctl)` is a second GET-only builder used by
  the liveness ping (§11.2). **C**
* The SET header fields `wIndex`, `n` are copied little-endian with `memcpy`
  (`0x41bc69`, `0x41bc7e`). **C**
* DeviceIoControl is synchronous (no OVERLAPPED, no timeout set by the
  utility). The return value is `BytesReturned`; 0 = failure. **C**

### 2.4 What reaches the wire (raw USB equivalent)

Microsoft documents both IOCTLs as: input byte 0 = vendor request code, byte 1 =
**most significant** byte of the value, byte 2 = least significant byte; for
SET, "bytes 3, … any additional data to be sent as part of the command"; for
GET the output buffer receives the data (learn.microsoft.com, usbprint.h,
`IOCTL_USBPRINT_VENDOR_GET_COMMAND` / `IOCTL_USBPRINT_VENDOR_SET_COMMAND`).
The documentation does not say which `bmRequestType` or `wIndex` the driver
uses. Combining that with the code:

| Setup field | GET | SET | Basis |
|---|---|---|---|
| bmRequestType | 0xC1 (IN, vendor, interface) | 0x41 (OUT, vendor, interface) | Values passed by the code (`0x419b07`, `0x419a95`), also what the dead usbscan path would send. CUPS project verified 0xC1 on an SP 112. **C**/**I** |
| bRequest | table / call-site value | same | **C** |
| wValue | see rule below | see rule below | **C** + MS doc |
| wIndex | chosen by `usbprint.sys`; not passed by the app | chosen by `usbprint.sys` (the app's `wIndex` field goes into the data stage) | **?** — see below |
| wLength | output buffer size | `n + 4` | MS doc + code (**I**) |
| Data | reply, up to wLength | `[wIndex(=0) lo, hi][n lo, hi] + payload` | MS doc + code (**I**) |

**wValue rule.** `req_transfer_one` (`0x419820`) passes
`bswap16(W)` to the transport, where `W` is the table's wValue or, for record
arrays, the record index (`0x419998`–`0x4199a5`, `_byteswap_ushort` at the two
`dev_vendor_request` calls). The transport swaps again (`0x41bc01`), so the
IOCTL input holds `W` little-endian; `usbprint.sys` reads byte 1 as the MSB.
Result: **wire wValue = bswap16(W)**, i.e. record index `i` is sent as
`wValue = i << 8`. The dead usbscan path puts `bswap16(W)` directly into
`IO_BLOCK_EX.uOffset`, giving the same wire value, which suggests the designers
intended this. Direct calls (`0xEA` with value 1, status `0x09`) do **not**
pre-swap, so their wire wValue equals the literal value (0x0001 for 0xEA/1).
All table entries have `W = 0` except where an index is substituted. **C**
(code) + Microsoft documentation (byte order) → high confidence.

**SET data prefix.** Because `usbprint.sys` treats every input byte after
byte 2 as data, the device receives the utility's `wIndex` (always 0) and
length fields as a 4-byte prefix. Example: setting paper type Thick (7):
IOCTL input `A5 00 00 00 00 01 00 07` → on the wire `41 A5 0000 <wIndex> 0005`
with data `00 00 01 00 07`. Zero-length actions (0xBB, 0xC8, 0xE5) send
`00 00 00 00`. Since this firmware was tested by its authors only through this
path, the prefix is presumably what the device expects. **I — verify with a USB
capture of the Windows utility, or by SET + GET read-back on a harmless
setting (e.g. 0xBD Low Humidity) before trusting it.**

**wIndex and the interface question.** The utility never controls wIndex for
the path it actually uses. Its tables carry wIndex 0 (all vendor-table entries)
and 0x0100 (status-channel table, `0x431674`); those values are only meaningful
for the dead usbscan path. `0x0100` equals `(interface 1 << 8) | alt 0`,
the SU/SF printer interface in the format of the printer-class GET_DEVICE_ID
request. What `usbprint.sys` actually puts in wIndex (probably its interface
number) cannot be determined from this binary. Field data: the CUPS project
read 0x95 with wIndex 0 and 0x09 with wIndex 0x100 successfully on an SP 112
(interface 0), so the firmware appears to ignore wIndex, at least for GETs.
**Recommendation (I):** use `wIndex = printer interface number`
(0 on 0x0447, 1 on 0x0448/0x0449) and fall back to 0 / 0x0100 if a request
STALLs. Record the result per model.

**Linux note (I).** usbfs does not require claiming the interface for
vendor-type control requests (`check_ctrlrecip()` returns early for
`USB_TYPE_VENDOR`), so libusb can talk to EP0 while `usblp`/CUPS owns the
printer interface. Bulk transfers (firmware) would need the print path instead.
Use explicit timeouts: the Windows code has none; the CUPS project uses 2 s.

### 2.4.1 Wire-level summary (what a libusb port should send — reproduces Windows behaviour, **I** where §2.4 says so)

`IF` = printer interface number (0 on 0x0447, 1 on 0x0448/0x0449) — see the
wIndex discussion above.

| Operation | bmRequestType | bRequest | wValue | wIndex | Data / wLength |
|---|---|---|---|---|---|
| GET table entry | 0xC1 | entry | 0x0000 | IF | IN, wLength = entry length |
| GET record *i* (0xC3, 0xC4, 0xC5) | 0xC1 | entry | `i << 8` | IF | IN, entry length |
| GET direct with value *v* (0xEA) | 0xC1 | 0xEA | `v` | IF | IN, ≥ 1 byte (Windows asks for 1024) |
| Status text | 0xC1 | 0x09 | 0x0000 | IF (CUPS used 0x0100 on SP 112) | IN, 1024 |
| SET *n*-byte payload *P* | 0x41 | entry | 0x0000 | IF | OUT, `00 00` + `n` as u16 LE + *P* (wLength = n + 4) |
| SET record *i* (0xC5) | 0x41 | 0xC5 | `i << 8` | IF | OUT, `00 00 3D 00` + 61-byte record |
| SET action, no payload (0xBB, 0xC8, 0xE5) | 0x41 | entry | 0x0000 | IF | OUT, `00 00 00 00` |

A GET returns at most wLength bytes. The utility treats 0 bytes as failure;
otherwise it does not check the length, and short replies are effectively
zero-padded (the buffer is cleared before each request, `0x419ab4`). **C**

### 2.5 Bulk / PJL traffic

The only non-control traffic is the firmware update (§10.1): a RAW spooler job
via `OpenPrinter`/`StartDocPrinter("UPDATE FW", "RAW")`/`WritePrinter`
(`0x401c70`, `0x401f60`). No PJL status queries, no bulk reads. **C**

## 3. Request catalogue

### 3.1 Vendor request table (`0x4353a0`, 16-byte entries)

Entry layout: `u32 id`, `u32 access` (0 R, 1 W, 2 RW; a GET of a W-only or a SET
of an R-only entry is refused with error 8, `0x419f64`–`0x419f91`),
`u8 bRequest`, `u8 pad`, `u16 wValue`, `u16 wIndex`, `u16 wLength`. Terminated by
id 0xFF. Looked up by id (first match wins; ids 11 and 47 appear twice with
identical contents). wLength is the exact reply length for GETs (the reply
buffer is `wLength + 1` bytes) and the payload length `n` for SETs.
"Flag(s)" are the IPC numbers that select the entry alone, "Group(s)" are
multi-request groups (§3.4).

| # | Entry VA | id | Access | bRequest | wValue | wIndex | wLength | Flag(s) | Group(s) | Purpose | Confidence |
|---:|---|---:|---|---|---|---|---:|---|---|---|---|
| 0 | 0x4353a0 | 13 | R | 0xCF | 0x0000 | 0x0000 | 1 | 2 | 1 | Destination / region code (same enum as 0xC7[2]) (§5.3) | confirmed |
| 1 | 0x4353b0 | 12 | R | 0xCD | 0x0000 | 0x0000 | 1 | 70 | 1 | Toner-gauge-valid flag used on SF models (1 = hide gauge, show "**") | confirmed use / meaning inferred |
| 2 | 0x4353c0 | 23 | RW | 0xA4 | 0x0000 | 0x0000 | 1 | 3 | 1 | Default paper size code (§5.2) | confirmed |
| 3 | 0x4353d0 | 24 | RW | 0xA5 | 0x0000 | 0x0000 | 1 | 4 | 1 | Default paper type code (§5.2) | confirmed |
| 4 | 0x4353e0 | 47 | RW | 0xD3 | 0x0000 | 0x0000 | 1 | 59 | 1,51 | "Des Mode" 0/1; on plain/SU 0 = hide toner gauge ("**") | confirmed use / meaning inferred |
| 5 | 0x4353f0 | 2 | R | 0x95 | 0x0000 | 0x0000 | 8 | 5 | 1 | Toner level band, u16 LE @6 (§5.1) | confirmed |
| 6 | 0x435400 | 1 | R | 0xC1 | 0x0000 | 0x0000 | 64 | 6 | 1 | Counters, 16×u32 LE; Status page uses u32[15] (@60) as "Total" (§5.4) | confirmed |
| 7 | 0x435410 | 3 | R | 0xA9 | 0x0000 | 0x0000 | 1 | 11 | 8 | Print-log record count N (u8) | confirmed |
| 8 | 0x435420 | 4 | R | 0xC3 | 0x0000 | 0x0000 | 123 | 8 | 8 | Print-log record i (index i in wValue high byte, see §2.4), 123 bytes (§7.1) | confirmed |
| 9 | 0x435430 | 5 | R | 0xB7 | 0x0000 | 0x0000 | 1 | 12 | 8 | Fax-log record count M (u8) | confirmed |
| 10 | 0x435440 | 6 | R | 0xC4 | 0x0000 | 0x0000 | 71 | 8 | 8 | Fax-log record i (index in wValue high byte), 71 bytes (§7.2) | confirmed |
| 11 | 0x435450 | 11 | R | 0xCE | 0x0000 | 0x0000 | 13 | 17,40 | 14,40 | Speed-dial occupancy bitmap, 13 bytes = 100 bits, bit n = slot n (SF) | confirmed |
| 12 | 0x435460 | 25 | RW | 0xA6 | 0x0000 | 0x0000 | 5 | 20 | 19 | Custom paper size: unit u8, width u16, length u16 (§6.1) | confirmed |
| 13 | 0x435470 | 39 | RW | 0xBC | 0x0000 | 0x0000 | 4 | 21 | 19 | Registration: [0]=H+6, [1]=V+6, [2..3] not interpreted | confirmed |
| 14 | 0x435480 | 29 | RW | 0xAB | 0x0000 | 0x0000 | 1 | 22 | 19 | Energy Saver Mode 1, 0=Off 1=On | confirmed |
| 15 | 0x435490 | 30 | RW | 0xAC | 0x0000 | 0x0000 | 1 | 23 | 19 | Energy Saver Mode 2, 0=Off 1=On | confirmed |
| 16 | 0x4354a0 | 31 | RW | 0xAD | 0x0000 | 0x0000 | 1 | 24 | 19 | Energy Saver Mode 2 timer, minutes | confirmed |
| 17 | 0x4354b0 | 40 | RW | 0xBD | 0x0000 | 0x0000 | 1 | 25 | 19 | Low Humidity Mode, 0=Off 1=On | confirmed |
| 18 | 0x4354c0 | 41 | RW | 0xBE | 0x0000 | 0x0000 | 1 | 26 | 19 | Image Density Adjustment, 0..6 ↔ −3..+3 | confirmed |
| 19 | 0x4354d0 | 32 | RW | 0xAF | 0x0000 | 0x0000 | 1 | 27 | 19 | Fixed USB Port, 0=Off 1=On | confirmed |
| 20 | 0x4354e0 | 34 | RW | 0xB4 | 0x0000 | 0x0000 | 1 | 29 | 28 | Sub Paper Size, 0=Off 1=On | confirmed |
| 21 | 0x4354f0 | 35 | RW | 0xB5 | 0x0000 | 0x0000 | 1 | 30 | 28 | Auto Continue, 0=Off 1=0 s 2=10 s 3=30 s | confirmed |
| 22 | 0x435500 | 36 | RW | 0xB6 | 0x0000 | 0x0000 | 2 | 31 | 28 | I/O Time Out, u16 LE, 0=Off 1=15 s 2=60 s 3=300 s | confirmed |
| 23 | 0x435510 | 26 | RW | 0xA7 | 0x0000 | 0x0000 | 1 | 33 | 32 | Copy: hidden option, 3 values, UI strings absent (§6.3) | confirmed / meaning unknown |
| 24 | 0x435520 | 33 | RW | 0xB2 | 0x0000 | 0x0000 | 1 | 34 | 32 | Copy: Toner Save, 0=Off 1=On | confirmed |
| 25 | 0x435530 | 27 | RW | 0xA8 | 0x0000 | 0x0000 | 1 | 35 | 32 | Copy: Reduce/Enlarge preset code (§6.3) | confirmed |
| 26 | 0x435540 | 28 | RW | 0xBA | 0x0000 | 0x0000 | 2 | 36 | 32 | Copy: Zoom %, u16 LE 25..400 | confirmed |
| 27 | 0x435550 | 42 | RW | 0xBF | 0x0000 | 0x0000 | 21 | 41 | 40 | Fax Own Name, char[21] | confirmed |
| 28 | 0x435560 | 43 | RW | 0xC0 | 0x0000 | 0x0000 | 21 | 42 | 40 | Fax Own Fax Number, char[21] | confirmed |
| 29 | 0x435570 | 11 | R | 0xCE | 0x0000 | 0x0000 | 13 | 17,40 | 14,40 | Speed-dial occupancy bitmap, 13 bytes = 100 bits, bit n = slot n (SF) | confirmed |
| 30 | 0x435580 | 37 | RW | 0xB9 | 0x0000 | 0x0000 | 1 | 43 | 40 | Speed-dial count: read = number of slots to scan; write = number of records that follow | confirmed |
| 31 | 0x435590 | 38 | RW | 0xC5 | 0x0000 | 0x0000 | 61 | 40 | 40 | Speed-dial record, slot n in wValue high byte, 61 bytes (§6.4) | confirmed |
| 32 | 0x4355a0 | 45 | RW | 0xC7 | 0x0000 | 0x0000 | 6 | 54 | 51 | Engine maintenance (service): fuser SC detect, fuser temp, destination, brand, PnP model, S.Mode | confirmed |
| 33 | 0x4355b0 | 44 | RW | 0xC6 | 0x0000 | 0x0000 | 4 | 52 | 51 | Factory registration (service): [0]=H+40, [1]=V+40, [2..3] not interpreted | confirmed |
| 34 | 0x4355c0 | 46 | RW | 0xC9 | 0x0000 | 0x0000 | 8 | 55 | 51 | Controller maintenance (service): CCD/ADF zoom & registration | confirmed |
| 35 | 0x4355d0 | 0 | R | 0x05 | 0x0000 | 0x0000 | 127 | 53 | 51 | System info: serial, controller/engine FW version strings (§8) | confirmed |
| 36 | 0x4355e0 | 9 | R | 0xC1 | 0x0000 | 0x0000 | 64 | 56 | 51 | Counter information (service mode), same layout as id 1 (§10.4) | confirmed |
| 37 | 0x4355f0 | 10 | R | 0xCA | 0x0000 | 0x0000 | 16 | 57 | 51 | Error history: 8 SC-log bytes + 8 error-log bytes (§10.4) | confirmed |
| 38 | 0x435600 | 19 | W | 0xCA | 0x0000 | 0x0000 | 13 | 58 | 51 | Write serial number, 13 bytes (11 chars + NULs) — DANGEROUS | confirmed |
| 39 | 0x435610 | 47 | RW | 0xD3 | 0x0000 | 0x0000 | 1 | 59 | 1,51 | "Des Mode" 0/1; on plain/SU 0 = hide toner gauge ("**") | confirmed use / meaning inferred |
| 40 | 0x435620 | 14 | R | 0xED | 0x0000 | 0x0000 | 4 | 60 | 51 | AC power instability counter (label 1680), u32 LE (service mode) | confirmed |
| 41 | 0x435630 | 15 | W | 0xA2 | 0x0000 | 0x0000 | 1 | 62 | — | List or test print: 1 byte = list index (§9.1) | confirmed |
| 42 | 0x435640 | 16 | W | 0xBB | 0x0000 | 0x0000 | 0 | 63 | — | Print registration test sheet (no data) (§9.2) | confirmed |
| 43 | 0x435650 | 7 | R | 0xB8 | 0x0000 | 0x0000 | 127 | 65 | — | unknown — declared, never requested by v1.03 UI | — |
| 44 | 0x435660 | 8 | R | 0x06 | 0x0000 | 0x0000 | 2 | 66 | — | unknown — flag 66 exists but UI never queues it; reply ignored | — |
| 45 | 0x435670 | 17 | W | 0xC2 | 0x0000 | 0x0000 | 1 | 67 | — | Monitor attach flag: [1] at start-up / restore, [0] at exit (§9.3) | confirmed use / meaning inferred |
| 46 | 0x435680 | 18 | W | 0xC8 | 0x0000 | 0x0000 | 0 | 68 | — | Fuser SC reset (no data) — DANGEROUS | confirmed |
| 47 | 0x435690 | 21 | W | 0xCC | 0x0000 | 0x0000 | 1 | 69 | — | Factory default, 1 byte [0] — DANGEROUS | confirmed |
| 48 | 0x4356a0 | 22 | W | 0xE5 | 0x0000 | 0x0000 | 0 | 71 | — | Service-mode keep-alive (no data), sent ≤ every 5 s while editing | confirmed use / meaning inferred |
| 49 | 0x4356b0 | 255 | — | — | — | — | — | — | — | end marker | — |

Flag numbers that are also group numbers (8 for ids 4/6, 40 for ids 11/38)
always run the whole group, because groups are looked up first. "confirmed" =
**C**, "inferred" = **I**. The wValue/wIndex columns are the raw table values;
see §2.4 for what reaches the wire. **C**

### 3.2 Status-channel table (`0x431674`, 8-byte entries)

`u8 bRequest, u8 pad, u16 wValue, u16 wIndex, u16 wLength`, read by
`0x402220 (status_code_request)`, which is only ever called with index 1. **C**

| Idx | bRequest | wValue | wIndex | wLength | Use |
|---:|---|---|---|---:|---|
| 0 | 0x08 | 0 | 0x0100 | 6 | never requested by v1.03 (**?** meaning) |
| 1 | 0x09 | 0 | 0x0100 | 1024 | **status text** (`CODE=nnnnnn`), polled every 1 s (§4.1) |
| 2 | 0x0A | 0 | 0x0100 | 114 | never requested by v1.03 (**?** meaning) |

### 3.3 Requests issued directly from UI code (not in the table)

All use `bmRequestType` 0xC1/0x41 through `dev_vendor_request`; the wire wValue
is the literal value (no index swapping). GETs ask for wLength 1024 but only
the bytes listed are used. **C** unless noted.

| bRequest | Dir | wValue | Len | Call site(s) | Meaning / use |
|---|---|---|---|---|---|
| 0xA4 | GET | stale | stale (1) | `0x41a720 (usbdev_ping_A4)` via `0x41a370`, from `ui_worker_thread` | Liveness ping; 0 bytes returned ⇒ "offline" (§11.2) |
| 0xC7 | GET | 0 | 1024 (6 used) | `0x412f90`, `0x413010` (byte 3, byte 4); `0x40ad40` (byte 2); `0x40f482` (byte 3) | Model identity check at connect (brand, PnP index); destination for System tab |
| 0xCF | GET | 0 | 1024 (1 used) | `0x406f90` (Copy tab init) | Destination; byte 0 == 1 (NA) ⇒ inch ratio list |
| 0xD0 | SET | 0 | 1 | `0x40d35b` [1], `0x40d402`, `0x40bc13`, `0x40be8d`, `0x40bf5a`, `0x403b11` [0] | **Service mode enter [1] / leave [0]** — DANGEROUS (§10.2) |
| 0xD1 | GET | 0 | 1024 (1 used) | `0x40f415` | Service mode allowed? 1 = yes, 0 = busy |
| 0xD2 | GET | 0 | 1024 (1 used) | `0x40b9df (get_D2_ready_wait)` | Readiness check before engine-affecting writes; if byte 0 == 0 the app sleeps 1 s and proceeds anyway |
| 0xE6 | GET | 0 | 1024 (1 used) | `0x403c49 (get_E6_flag)` | SF only, polled 1/s on the System tab; byte 0 != 0 ⇒ firmware update allowed (this+90264, default 1) — **I** |
| 0xEA | GET | 0 | 1024 (1 used) | `0x403cbc` | SF only, polled 1/s on the User Tool tab; byte 0 != 0 ⇒ Fax Journal has entries |
| 0xEA | GET | 1 | 1024 (1 used) | `0x403d3c` | SF only; byte 0 != 0 ⇒ TX standby files exist |

### 3.4 Flag groups (`0x4356c0`, 12-byte `{u32 group, u32 flag, u32 request id}`)

The UI asks the I/O thread to run a *flag number*. `0x419df0 (flag_execute)`
first looks the number up as a **group** (column 1, index built by `0x419290`).
If found, it runs every member in table order. Otherwise it looks the number up
as a single **flag** (column 2, `0x4193a0`); triples with group 0 after
`0x4358ac` are reachable only this way. Member handling for GET (`dir = 1`) and
SET (`dir = 0`): **C**

* Entries whose access forbids the direction are skipped (R-only on SET,
  W-only on GET).
* **Count + array** (ids 3→4, 5→6, 37→38): the count request's first byte `N`
  is kept in memory, not stored; then the array request runs for
  `i = 0..N−1` with `wValue = i` (wire `i << 8`, §2.4).
* id 11 (0xCE, 13 bytes): kept in memory as a 100-bit bitmap.
* id 38 (speed dial): GET runs only for slots whose bitmap bit is set, among the
  first `N` (N from 0xB9); SET runs for every set bit of the "dirty" bitmap
  (§6.4).
* A failing member aborts the rest of the group (error 4).

| Group | Used by | Members in order (id → bRequest) |
|---:|---|---|
| 1 | Status tab (polled continuously) and Paper Size/Type dialog (SET) | 13→0xCF, 12→0xCD, 23→0xA4, 24→0xA5, 47→0xD3, 2→0x95, 1→0xC1 |
| 8 | Job Log tab, SF | 3→0xA9, 4→0xC3[N], 5→0xB7, 6→0xC4[M] |
| 11 (single flag) | Job Log tab, plain/SU | 3→0xA9, then 4→0xC3[N] |
| 14 | User Tool tab, SF (polled) | 11→0xCE |
| 19 | System tab | 25→0xA6, 39→0xBC, 29→0xAB, 30→0xAC, 31→0xAD, 40→0xBD, 41→0xBE, 32→0xAF |
| 28 | Printer tab | 34→0xB4, 35→0xB5, 36→0xB6 |
| 32 | Copy tab | 26→0xA7, 33→0xB2, 27→0xA8, 28→0xBA |
| 40 | Fax tab | 42→0xBF, 43→0xC0, 11→0xCE, 37→0xB9, 38→0xC5[...] |
| 51 | Service mode (DANGEROUS) | 45→0xC7, 44→0xC6, 46→0xC9, 0→0x05, 9→0xC1, 10→0xCA(R), 19→0xCA(W), 47→0xD3, 14→0xED |
| 53 (single) | Firmware-update dialog | 0→0x05 |
| 62 / 63 / 64 / 67 / 68 / 69 / 71 (single) | actions | 0xA2 / 0xBB / *(firmware via spooler)* / 0xC2 / 0xC8 / 0xCC / 0xE5 |

Flag numbers 2–6, 12, 17, 20–27, 29–31, 33–36, 41–43, 52–60, 65, 66, 70 select
single requests (see the Flag column in §3.1) but are never queued by the
v1.03 UI. Flag 64 is intercepted by the I/O thread before the table lookup
(firmware update, `0x4023df`). **C**

**Group 1 SET** (Paper Size / Type dialog, flag 1) writes only 0xA4 and 0xA5.
The third writable member (0xD3) finds `MonSet.bin` exhausted and the group
aborts, so 0xD3 is never written from this dialog
(`monset_build_for_flag` case 1 at `0x4028c8` writes two blocks). **C**

## 4. Status

### 4.1 Status poll

* Request: GET `bRequest 0x09`, wValue 0, wLength 1024 (table `0x431674`[1],
  wIndex 0x0100 in the table, see §2.4). Issued by `io_worker_thread` at
  `0x402540` every > 1000 ms while `SmonFlag` = 1 and the device is not marked
  offline. **C**
* Reply: ASCII text. The utility takes **bytes 5..10 (6 characters)** as the
  code (`strncpy(v21, v5 + 5, 6)` at `0x402566`) and does not check the prefix.
  Hardware shows the reply starts with `CODE=` (CUPS project: `CODE=100011`).
  Nothing else in the 1024-byte reply is used. **C** (offset) / **I** (prefix)
* Failure (0 bytes returned): the code is set to `100007`
  (string 1606, printer off / no communication) and the device is marked offline
  (this+90236 = 1); the reconnect thread then retries the open every 1 s. **C**
* The code is written to `USTATUS`. When it changes, `0x404710
  (status_show_text)` looks it up, `0x403260` sets the tray icon and
  `0x40ee50` repaints the printer picture. **C**
* **Alert rule** (`ui_worker_thread`, `0x405543`): if the third character
  (index 2) of the code is not `'0'` (i.e. codes `101xxx`, `102xxx`, `104xxx`) and differs from the
  previous one, and `AutoSDCFlag` = 1 (default), the main window is restored
  and brought to the foreground. For `102035` the toner gauge is replaced by
  `**`. **C**

### 4.2 Status records (`0x431690`, 144 bytes, terminated by an empty code)

Layout: `+0 char[128]` code (6 ASCII digits); `+128 u16` title string ID;
`+130 u16` detail string ID (0 = none); `+132 u16` model mask (AND-ed with
the model class mask 1/2/0x10; first matching record wins); `+134 u16` main
printer bitmap; `+136..+141 3×u16` overlay bitmaps (cover/tray highlight, 0 =
none); `+142 u16` tray icon group (`3036`–`3040`). Displayed text =
`title + "\n\n" + detail` in status text control 801 (`0x404710`). Lookup and painting:
`0x404710`, `0x403260`, `0x40ee50`. A code with no matching record keeps the
previous text and picture. **C** In the table below the title and detail are
given as string IDs with a short description of each message in our own words.

Tray icon colours (from the 16×16 32-bpp images of GROUP_ICON 3036–3040):
3036 yellow "!" (attention), 3037 green (normal), 3038 red (offline),
3039 grey (busy), 3040 yellow (warming). **C** (pixels) / naming **I**.
The *Category* column is this document's grouping for the Linux GUI, derived
from the codes, icons and the UI rules in §4.3. **I**

| # | VA | Code | Title (ID: meaning) | Detail (ID: meaning) | Models | Main bmp / overlay | Tray icon | Category |
|---:|---|---|---|---|---|---|---|---|
| 0 | 0x431690 | 100001 | 1601: ready | — | all | 3026 | 3037 green (normal) | idle |
| 1 | 0x431720 | 100003 | 1604: warming up | — | all | 3033 | 3040 yellow (warming) | busy |
| 2 | 0x4317b0 | 100006 | 1605: cancelling a job | — | all | 3023 | 3037 green (normal) | busy |
| 3 | 0x431840 | 100007 | 1606: printer off / no communication | 1607: check power switch, cord and USB cable | all | 3034 | 3038 red (offline) | offline (host-synthesised) |
| 4 | 0x4318d0 | 100010 | 1630: in Energy Saver Mode 1 | — | all | 3027 | 3037 green (normal) | idle |
| 5 | 0x431960 | 100011 | 1631: in Energy Saver Mode 2 | — | all | 3028 | 3037 green (normal) | idle |
| 6 | 0x4319f0 | 100013 | 1632: printing a PC job | — | all | 3025 | 3039 grey (busy) | busy |
| 7 | 0x431a80 | 100014 | 1633: printing a report | — | all | 3025 | 3039 grey (busy) | busy |
| 8 | 0x431b10 | 100015 | 1634: printing a fax | — | SF | 3023 | 3039 grey (busy) | busy |
| 9 | 0x431ba0 | 100017 | 1636: sending a fax | — | SF | 3023 | 3037 green (normal) | busy |
| 10 | 0x431c30 | 100018 | 1637: scanning | — | SF | 3023 | 3037 green (normal) | busy |
| 11 | 0x431cc0 | 100019 | 1638: dialling | — | SF | 3023 | 3037 green (normal) | busy |
| 12 | 0x431d50 | 100021 | 1639: line on hook | — | SF | 3023 | 3037 green (normal) | busy |
| 13 | 0x431de0 | 100022 | 1640: a telephone is in use | — | SF | 3023 | 3037 green (normal) | busy |
| 14 | 0x431e70 | 100023 | 1641: receiving a fax | — | SF | 3023 | 3037 green (normal) | busy |
| 15 | 0x431f00 | 100026 | 1643: initialising | — | all | 3023 | 3038 red (offline) | busy |
| 16 | 0x431f90 | 100028 | 1637: scanning | — | SU,SF | 3023 | 3037 green (normal) | busy |
| 17 | 0x432020 | 100029 | 1635: copying | — | SU,SF | 3023 | 3039 grey (busy) | busy |
| 18 | 0x4320b0 | 100031 | 1678: redial pending | — | SF | 3023 | 3037 green (normal) | busy |
| 19 | 0x432140 | 100035 | 1601: ready | — | all | 3026 | 3037 green (normal) | idle |
| 20 | 0x4321d0 | 100040 | 1654: downloading controller firmware | — | all | 3023 | 3037 green (normal) | busy |
| 21 | 0x432260 | 100041 | 1655: flashing controller firmware | — | all | 3023 | 3037 green (normal) | busy |
| 22 | 0x4322f0 | 100042 | 1656: controller firmware updated; power-cycle | — | all | 3021 | 3037 green (normal) | FW update done (power-cycle) |
| 23 | 0x432380 | 100043 | 1657: controller firmware update failed; retry | — | all | 3034 | 3036 yellow (attention) | error (FW update failed) |
| 24 | 0x432410 | 100044 | 1658: downloading engine firmware | — | all | 3023 | 3037 green (normal) | busy |
| 25 | 0x4324a0 | 100045 | 1659: flashing engine firmware | — | all | 3023 | 3037 green (normal) | busy |
| 26 | 0x432530 | 100046 | 1660: engine firmware updated; power-cycle | — | all | 3021 | 3037 green (normal) | FW update done (power-cycle) |
| 27 | 0x4325c0 | 100047 | 1661: engine firmware update failed; retry | — | all | 3034 | 3036 yellow (attention) | error (FW update failed) |
| 28 | 0x432650 | 101012 | 1613: paper size mismatch | 1614: asks for Job Reset to cancel or Start to continue | plain | 3021 | 3036 yellow (attention) | error (user action) |
| 29 | 0x4326e0 | 101012 | 1613: paper size mismatch | 1615: asks for Stop to cancel or Start to continue | SU | 3021 | 3036 yellow (attention) | error (user action) |
| 30 | 0x432770 | 101012 | 1613: paper size mismatch | 1615: asks for Stop to cancel or Start to continue | SF | 3021 | 3036 yellow (attention) | error (user action) |
| 31 | 0x432800 | 101013 | 1662: wrong paper size loaded | 1663: load the right size, then press Start | SF | 3021 | 3036 yellow (attention) | error (user action) |
| 32 | 0x432890 | 101015 | 1610: no paper or misfeed | 1612: load paper or clear the jam, then press Start | plain | 3024/3013 | 3036 yellow (attention) | error (user action) |
| 33 | 0x432920 | 101015 | 1610: no paper or misfeed | 1612: load paper or clear the jam, then press Start | SU | 3024/3011 | 3036 yellow (attention) | error (user action) |
| 34 | 0x4329b0 | 101015 | 1610: no paper or misfeed | 1612: load paper or clear the jam, then press Start | SF | 3024/3012 | 3036 yellow (attention) | error (user action) |
| 35 | 0x432a40 | 101016 | 1645: paper type mismatch | 1614: asks for Job Reset to cancel or Start to continue | plain | 3021 | 3036 yellow (attention) | error (user action) |
| 36 | 0x432ad0 | 101016 | 1645: paper type mismatch | 1615: asks for Stop to cancel or Start to continue | SU | 3021 | 3036 yellow (attention) | error (user action) |
| 37 | 0x432b60 | 101016 | 1645: paper type mismatch | 1615: asks for Stop to cancel or Start to continue | SF | 3021 | 3036 yellow (attention) | error (user action) |
| 38 | 0x432bf0 | 101018 | 1648: ADF misfeed | 1676: open the marked cover, remove the paper | SF | 3020/3012 | 3036 yellow (attention) | error (user action) |
| 39 | 0x432c80 | 101019 | 1610: no paper or misfeed | 1612: load paper or clear the jam, then press Start | plain | 3024/3013 | 3036 yellow (attention) | error (user action) |
| 40 | 0x432d10 | 101019 | 1610: no paper or misfeed | 1612: load paper or clear the jam, then press Start | SU | 3024/3011 | 3036 yellow (attention) | error (user action) |
| 41 | 0x432da0 | 101019 | 1610: no paper or misfeed | 1612: load paper or clear the jam, then press Start | SF | 3024/3012 | 3036 yellow (attention) | error (user action) |
| 42 | 0x432e30 | 101020 | 1648: ADF misfeed | 1676: open the marked cover, remove the paper | SF | 3020/3012 | 3036 yellow (attention) | error (user action) |
| 43 | 0x432ec0 | 102003 | 1616: cover open | 1617: close the marked cover | plain | 3022/3013 | 3036 yellow (attention) | error (user action) |
| 44 | 0x432f50 | 102003 | 1616: cover open | 1617: close the marked cover | SU | 3022/3011 | 3036 yellow (attention) | error (user action) |
| 45 | 0x432fe0 | 102003 | 1616: cover open | 1617: close the marked cover | SF | 3022/3012 | 3036 yellow (attention) | error (user action) |
| 46 | 0x433070 | 102012 | 1618: toner nearly empty | 1619: get a new cartridge ready | all | 3030 | 3037 green (normal) | warning |
| 47 | 0x433100 | 102016 | 1620: toner empty | 1621: replace the cartridge behind the marked cover | plain | 3031/3013 | 3036 yellow (attention) | error (user action) |
| 48 | 0x433190 | 102016 | 1620: toner empty | 1621: replace the cartridge behind the marked cover | SU | 3031/3011 | 3036 yellow (attention) | error (user action) |
| 49 | 0x433220 | 102016 | 1620: toner empty | 1621: replace the cartridge behind the marked cover | SF | 3031/3012 | 3036 yellow (attention) | error (user action) |
| 50 | 0x4332b0 | 102035 | 1622: cartridge not detected | 1623: cartridge missing or badly seated | all | 3034 | 3036 yellow (attention) | error (user action) |
| 51 | 0x433340 | 102036 | 1738: manual duplex: first side done | 1651: turn the sheets over, reload, press Start | plain | 3019/3021 | 3036 yellow (attention) | error (user action) |
| 52 | 0x4333d0 | 102036 | 1738: manual duplex: first side done | 1651: turn the sheets over, reload, press Start | SU | 3017/3021 | 3036 yellow (attention) | error (user action) |
| 53 | 0x433460 | 102036 | 1738: manual duplex: first side done | 1651: turn the sheets over, reload, press Start | SF | 3018/3021 | 3036 yellow (attention) | error (user action) |
| 54 | 0x4334f0 | 102037 | 1620: toner empty | 1621: replace the cartridge behind the marked cover | plain | 3032/3013 | 3036 yellow (attention) | error (user action) |
| 55 | 0x433580 | 102037 | 1620: toner empty | 1621: replace the cartridge behind the marked cover | SU | 3032/3011 | 3036 yellow (attention) | error (user action) |
| 56 | 0x433610 | 102037 | 1620: toner empty | 1621: replace the cartridge behind the marked cover | SF | 3032/3012 | 3036 yellow (attention) | error (user action) |
| 57 | 0x4336a0 | 102038 | 1759: front cover reported closed (must be opened) | 1760: open the marked cover | plain | 3022/3043 | 3036 yellow (attention) | error (user action) |
| 58 | 0x433730 | 102038 | 1759: front cover reported closed (must be opened) | 1760: open the marked cover | SU | 3022/3041 | 3036 yellow (attention) | error (user action) |
| 59 | 0x4337c0 | 102038 | 1759: front cover reported closed (must be opened) | 1760: open the marked cover | SF | 3022/3042 | 3036 yellow (attention) | error (user action) |
| 60 | 0x433850 | 102039 | 1265: fax cannot be printed | 1266: paper size must be changed | SF | 3034 | 3036 yellow (attention) | error (user action) |
| 61 | 0x4338e0 | 102040 | 1267: report cannot be printed | 1266: paper size must be changed | all | 3034 | 3036 yellow (attention) | error (user action) |
| 62 | 0x433970 | 102041 | 1268: fax connection failed | — | SF | 3034 | 3036 yellow (attention) | error (user action) |
| 63 | 0x433a00 | 102042 | 1269: dialling failed | — | SF | 3034 | 3036 yellow (attention) | error (user action) |
| 64 | 0x433a90 | 102043 | 1270: fax send error | — | SF | 3034 | 3036 yellow (attention) | error (user action) |
| 65 | 0x433b20 | 102044 | 1271: fax receive error | — | SF | 3034 | 3036 yellow (attention) | error (user action) |
| 66 | 0x433bb0 | 102045 | 1272: out of memory | — | SF | 3034 | 3036 yellow (attention) | error (user action) |
| 67 | 0x433c40 | 102046 | 1273: out of memory while receiving | — | SF | 3034 | 3036 yellow (attention) | error (user action) |
| 68 | 0x433cd0 | 102048 | 1275: printing cancelled | 1276: I/O timeout | SF | 3034 | 3036 yellow (attention) | error (user action) |
| 69 | 0x433d60 | 102052 | 1282: scanner disconnected | — | SF | 3034 | 3036 yellow (attention) | error (user action) |
| 70 | 0x433df0 | 102084 | 1674: engine overheated | 1675: wait for it to cool down | all | 3023 | 3036 yellow (attention) | busy/transient (wait) |
| 71 | 0x433e80 | 104028 | 1653: out of memory; PC job cancelled | — | all | 3034 | 3036 yellow (attention) | error (user action) |
| 72 | 0x433f10 | 104029 | 1652: memory full; Stop cancels, Start continues | — | SU,SF | 3034 | 3036 yellow (attention) | error (user action) |
| 73 | 0x433fa0 | 104030 | 1739: SC202 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 74 | 0x434030 | 104031 | 1740: SC203 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 75 | 0x4340c0 | 104032 | 1741: SC204 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 76 | 0x434150 | 104033 | 1742: SC220 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 77 | 0x4341e0 | 104034 | 1743: SC491 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 78 | 0x434270 | 104035 | 1744: SC500 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 79 | 0x434300 | 104036 | 1745: SC541 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 80 | 0x434390 | 104037 | 1746: SC542 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 81 | 0x434420 | 104038 | 1747: SC543 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 82 | 0x4344b0 | 104039 | 1748: SC544 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 83 | 0x434540 | 104040 | 1749: SC545 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 84 | 0x4345d0 | 104041 | 1750: SC559 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 85 | 0x434660 | 104042 | 1751: SC688 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 86 | 0x4346f0 | 104043 | 1752: SC669 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 87 | 0x434780 | 104044 | 1753: SC101 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 88 | 0x434810 | 104045 | 1754: SC650 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 89 | 0x4348a0 | 104046 | 1755: SC871 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 90 | 0x434930 | 104047 | 1756: SC828 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 91 | 0x4349c0 | 104048 | 1757: SC670 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 92 | 0x434a50 | 104049 | 1771: SC587 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |
| 93 | 0x434ae0 | 104050 | 1772: SC560 | 1625: fault; power-cycle, call service if it persists | all | 3029 | 3036 yellow (attention) | service call (SC) |

Code `101021` appears in the "idle enough for firmware update" list
(`0x403800`) but has no record (**?**). Code `100007` is produced by the
host, not the printer.

### 4.3 UI gating driven by the status code (`0x404a40`, `0x403800`)

**C**, useful for mirroring the GUI behaviour. While a firmware update is
running (this+23932 = 1), the Print (504), Change (510), Printer Configuration
(513) and Select Device (517) buttons are disabled regardless of the code.
`100035` has the same title string (1601, ready) as `100001` but blocks list
printing; its exact meaning is **?**.

| Control | Disabled while code is … |
|---|---|
| User Tool Print button (504) | 100014, 100015, 100018, 100029, 100035, 102084, 102016, any 104xxx except 104028/104029, 100040–100047; also when the selected list needs data that is absent (speed dial bitmap empty / 0xEA = 0) |
| Change button (510), Printer Configuration button (513) | 100029, 100013, 100007, 100015, 100014, 100040–100047 |
| System tab custom-size / registration edits | 100029, 100007, 100013 |
| Paper Size / Type dialog OK (308/506) | 100029, 100007, 100013, 100040–100047 |
| Firmware-update button (304/505) and the firmware dialog's OK (311/506) | allowed only when code ∈ {100001, 100010, 100011, 101019, 101021, 102003, 102012, 102016, 102035, 102037, 104xxx except 104028/104029/104046/104047/104048} **and** the 0xE6 flag is set (SF) |
| Service-mode entry | refused for 100040–100047 and 100007, and if GET 0xD1 ≠ 1 |

## 5. Status-page data (group 1)

### 5.1 Toner (0x95, 8 bytes) — `0x414620 (parse_95_toner)`, `0x40d900`, gauge `0x40d5d0`

* `band = (s16) reply[6..7]` (LE); bytes 0–5 unused. **C**
* Text (control 602): `band 0` → string 1116 (empty), or `**` if not
  connected; `band 1` → string 1115 (almost empty); `2..10` → `11-20%` …
  `91-100%` (built by the range formatter, not taken from the string table);
  other values → no text change. Gauge bar width = `10 × band` pixels with
  icons 3008 (empty), 3009 (almost empty), 3010 (normal). **C**
* The toner is shown only if the paper-size reply (0xA4) was non-zero. It is
  shown as `**` when status = 102035, and depending on the model class:
  plain/SU: when **0xD3** (Des Mode) = 0; SF (or status 100007): when
  **0xCD** = 1. **C** (meaning of 0xCD/0xD3 **I**)

### 5.2 Default paper size / type (0xA4 / 0xA5, 1 byte each) — `0x414080`, `0x414440`; write `0x414230`, `0x414550`

| 0xA4 value(s) read | String ID, size | Value written |
|---|---|---|
| 12, 14 | 1500 Letter, 8.5 × 11 in | 12 |
| 2, 6 | 1501 A4, 210 × 297 mm | 2 |
| 3, 7, 34 | 1502 B5 JIS, 182 × 257 mm | 3 |
| 4, 8 | 1503 A5, 148 × 210 mm | 4 |
| 11 | 1504 Legal, 8.5 × 14 in | 11 |
| 21 | 1505 Executive, 7.25 × 10.5 in | 21 |
| 32 | 1514 A6, 105 × 148 mm | 32 |
| 19, 20 | 1518 B6 JIS, 128 × 182 mm | 19 |
| 46, 47 | 1519 5.5 × 8.5 in | 46 |
| 42 | 1506 8 × 13 in | 42 |
| 43 | 1507 8.5 × 13 in | 43 |
| 40 | 1515 8.25 × 13 in | 40 |
| 51 | 1525 16K, 197 × 273 mm | 51 |
| 17 | 1526 16K, 195 × 270 mm | 17 |
| 52 | 1527 16K, 184 × 260 mm | 52 |
| 31 | 1164 custom size (dimensions in 0xA6, §6.1) | 31 |
| 0 / other | (display unchanged) | — |

The pairs (e.g. 2/6, 4/8) presumably encode orientation (**I**); the utility
always writes the first value. **C**

| 0xA5 value read | String ID, type | Written |
|---|---|---|
| 0 | 1541 Plain | 0 |
| 7 | 1542 Thick | 7 |
| 10 | 1543 *(string absent from all builds)* | 10 |
| 12 | 1544 Recycled | 12 (also for 1545) |
| 20 | 1540 Thin | 20 |
| other | 1541 Plain | — |

Dialog 308 offers 16 sizes (`0x435130`) and Thin/Plain/Thick/Recycled
(`0x4351fc`). OK → flag 1 → `SET 0xA4 [size]`, `SET 0xA5 [type]`. **C**

### 5.3 Destination (0xCF, 1 byte) and 0xCD, 0xD3 (1 byte)

* 0xCF = destination/region (same value as 0xC7 byte 2, both stored at
  this+23964): 0 Japan, 1 North America, 2 Europe, 3 Asia, 4 China, 5 Taiwan,
  6 Korea, 7 other (order of combo 1416 / `0x4350dc`). Effects: NA (1) ⇒
  inch-based copy ratio list; EU (2) ⇒ Energy Saver Mode 2 combo forced On and
  hidden, timer range 1–30 min (else 1–240). **C** (value mapping via the service-mode combo order)
* 0xCD: SF toner-gauge suppress flag (1 = show `**`). **C** use / **I** meaning.
* 0xD3 "Des Mode" (service-mode combo 1418: 0/1); on plain/SU 0 = show `**`.
  **C** use / **I** meaning.

### 5.4 Counter (0xC1, 64 bytes)

Status page "Total" (604) = `u32` at offset **60** (`0x414870`). The full layout
is the same as the service-mode counter block (§10.4). **C**

## 6. Settings (Printer Configuration dialog 303)

Tabs per model (§9). Opening a tab GETs its group (page table `0x435280`,
`0x40e470 tab_activate`). **OK** and **Apply** queue the tab's group as a SET
(`0x4068f0` cases 506/507; OK closes the dialog once the SET has been queued, `0x402b3c`).
The write sends **every** writable member of the group, not only changed ones,
using the values last read plus the UI edits. After any GET completes,
`0x403310` picks the next GET from the chain table (`0x434c00` non-SF,
`0x434d60` SF) based on the visible dialog/tab; a completed SET does not
trigger a re-read, so values are refreshed only when a tab is activated again.
There is no separate commit/lock step for user settings. Before
writing the System tab with changed registration/humidity/density, the utility
calls GET 0xD2 (§3.3). **C**

### 6.1 System tab (group 19) — parse `0x415110`…`0x415900`, build `0x415350`…`0x415970`, validation `0x409ce0`

| Setting | Req | Payload | Encoding / range | Control |
|---|---|---|---|---|
| Custom paper size | 0xA6 | 5 bytes | `[0] unit` 0 mm / 1 inch; `[1..2] u16 width`, `[3..4] u16 length`: mm as integer, or inch × 100 (8.50" = 850). UI ranges: mm W 90–216, L 148–356; inch W 3.54–8.50, L 5.83–14.02. Unit switch converts `round(mm × 100 / 25.4)` and `(254 × h + 500) / 1000` | 1404, 900, 901 |
| Registration | 0xBC | 4 bytes | `[0] = H + 6`, `[1] = V + 6`, H, V ∈ −6..+6 (raw 0..12); bytes 2–3 are not filled by the reader and are sent back as stored (presumably 0, **I**) | 909, 910 |
| Energy Saver Mode 1 | 0xAB | 1 | 0 Off, 1 On | 1405 |
| Energy Saver Mode 2 | 0xAC | 1 | 0 Off, 1 On (EU: forced On, hidden) | 1406 |
| ES2 timer | 0xAD | 1 | minutes, 1–240 (EU 1–30) | 902 |
| Low Humidity Mode | 0xBD | 1 | 0 Off, 1 On | 1413 |
| Image Density Adjustment | 0xBE | 1 | 0..6 ↔ −3..+3 | 1414 |
| Fixed USB Port | 0xAF | 1 | 0 Off, 1 On | 1407 |

Group 19 SET order: 0xA6, 0xBC, 0xAB, 0xAC, 0xAD, 0xBD, 0xBE, 0xAF. **C**

### 6.2 Printer tab (group 28) — `0x415c60`, `0x415d40`, `0x415e50`; builders `0x415cd0`, `0x415dc0`, `0x415ed0`

| Setting | Req | Payload | Values | Control |
|---|---|---|---|---|
| Sub Paper Size | 0xB4 | 1 | 0 Off, 1 On | 1408 |
| Auto Continue | 0xB5 | 1 | 0 Off, 1 0 s, 2 10 s, 3 30 s | 1409 |
| I/O Time Out | 0xB6 | 2 (u16 LE) | 0 Off, 1 15 s, 2 60 s, 3 300 s (indices, not seconds) | 1410 |

### 6.3 Copy tab (group 32, SU only) — `0x415f80`, `0x416080`, `0x416160`, `0x416500`

| Setting | Req | Payload | Values | Control |
|---|---|---|---|---|
| (hidden) | 0xA7 | 1 | 0, 1, 2 → combo items with string IDs 1209, 1207, 1208, which are **absent** from every language build; label 617 and combo 1411 are hidden at runtime. Written back unchanged. Possibly copy density or original type (**?**) | 1411 |
| Toner Save | 0xB2 | 1 | 0 Off, 1 On | 1412 |
| Reduce / Enlarge | 0xA8 | 1 | preset code, see below | 1413 |
| Zoom | 0xBA | 2 (u16 LE) | 25–400 %, used when 0xA8 = 12 | 903 |

0xA8 preset codes (one device enum; the list shown depends on destination,
`0x416160`, lists `0x43503c` metric / `0x435060` inch):

| Code | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 | 11 | 12 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Ratio | 200% | 155% HLT→LG | 141% A5→A4 | 129% HLT→LT | 122% A5→B5 JIS | 100% | 93% | 82% B5 JIS→A5 | 78% LG→LT | 71% A4→A5 | 65% LT→HLT | 50% | Zoom (0xBA) |
| Metric list | ✓ | | ✓ | | ✓ | ✓ | ✓ | ✓ | | ✓ | | ✓ | ✓ |
| Inch list (NA) | ✓ | ✓ | | ✓ | | ✓ | ✓ | | ✓ | | ✓ | ✓ | ✓ |

The code-to-ratio mapping is consistent across both lists. Unlisted codes
leave the combo unchanged. **C**

### 6.4 Fax tab (group 40, SF only) — `0x416610`, `0x416700`, `0x414d90`; builders `0x416650`, `0x416740`, `0x414ee0`, `0x407650`

| Item | Req | Payload |
|---|---|---|
| Own Name | 0xBF | `char[21]` (≤ 20 chars + NUL), ANSI code page |
| Own Fax Number | 0xC0 | `char[21]` |
| Slot bitmap | 0xCE (R) | 13 bytes, bit n (byte n/8, bit n%8, LSB first) = slot n in use, n = 0..99 |
| Count | 0xB9 | GET: `N` = number of slots to scan; SET: number of records that follow |
| Speed dial record | 0xC5, slot n in wValue high byte | 61 bytes: `[0] u8 slot number`, `[1..20] char[20] destination`, `[21..60] char[40] fax number` |

Read sequence (GET flag 40): 0xBF, 0xC0, 0xCE, 0xB9 → N, then 0xC5 for each
set bit `n < N`. A record is accepted when `record[0] == n`. Edits (Apply 507,
Delete 508 and Delete All 509, both behind a yes/no confirmation, strings
1302–1304) change a local copy only. After every edit, `0x407650` compares
each slot with the baseline copy read from the device and rebuilds a **dirty
bitmap** (same 13-byte buffer as the 0xCE bitmap) plus a count D. The dialog's OK/Apply
(`0x4075d0`) queues SET flag 40 and makes the current table the new baseline.
SET flag 40 sends: 0xBF, 0xC0, `0xB9 [D]`, and `0xC5` for every dirty slot in
ascending order. A **deleted** slot is sent as a record with empty
destination and number. UI rules: slot 00–99, destination ≤ 20 chars,
number ≤ 40 chars. **C**

## 7. Job logs (Job Log tab)

GET group 8 (SF) or flag 11 (plain/SU) (`0x40e470`). Count ≤ 20 print records
fit in the UI buffer (`memset 0x9EC` = 20 × 127 at `0x414940`). **C**

### 7.1 Print log record (0xC3, 123 bytes) — `0x414ba0`, display `0x401000`

| Offset | Size | Field | Column |
|---:|---:|---|---|
| 0 | 20 | `char[20]` user name | 1128 User Name |
| 20 | 80 | `char[80]` file (document) name; rows with an empty name are skipped | 1129 File Name |
| 100 | 2 | `s16` pages | 1130 Page(s) |
| 102 | 20 | `char[20]` start date/time, shown verbatim | 1131 Start Date |
| 122 | 1 | `u8` status: 0 1132 Completed, 1 1133 Cancelled, 2 1134 Error, 3 1135 Processing | 1126 Status |

Rows are listed in device order (index 0 first). **C**

### 7.2 Fax log record (0xC4, 71 bytes, SF) — `0x414940`, display `0x4011e0`

| Offset | Size | Field | Column |
|---:|---:|---|---|
| 0 | 2 | `s16` job number | 1137 Job No. |
| 2 | 20 | `char[20]` date; empty ⇒ row skipped | 1138 Date |
| 22 | 1 | `u8` type: 0 1142 TX, 1 1143 RX, 2 1313 PC FAX | 1139 Type |
| 23 | 5 | `char[5]` time (e.g. `hh:mm`, not NUL-terminated on the wire) | 1140 Time |
| 28 | 40 | `char[40]` destination | 1141 Destination |
| 68 | 2 | `s16` pages | 1130 Page(s) |
| 70 | 1 | `u8` result: 0 1145 NG, 1 1144 OK | 1126 Status |

Shown newest first (index M−1 down to 0), only when M (0xB7) > 0. **C**

## 8. System information (0x05, 127 bytes) — `0x416980 (parse_05_sysinfo)`

Requested by flag 53 when the firmware-update dialog (311) opens, and as
part of group 51. **C**

| Offset | Size | Field |
|---:|---:|---|
| 0 | 1 | not used |
| 1 | 13 | serial number, ASCII, NUL-padded (11 significant characters; the service-mode editor requires exactly 11) |
| 14 | 20 | printer **controller** FW version string |
| 34 | 20 | printing **engine** FW version string |
| 54 | 73 | not used |

Firmware-update dialog list 807: label 1185 (vendor) + **hard-coded `RICOH`**
(not read from the device), label 1186 (model) + the model-table short name,
label 1187 + controller FW, label 1188 + engine FW. Service mode shows label
1696 (firmware version) + controller FW. **C**

## 9. Actions and model applicability

### 9.1 List and test prints — User Tool tab, `0x413eb0`, `0x414cc0`

`SET 0xA2 [index]` (flag 62), 1 byte. Refused while status = 100014. **C**

| Index | Item | Models | Extra precondition (SF) |
|---:|---|---|---|
| 0 | 1151 test page | all | — |
| 1 | 1152 configuration page | all | — |
| 2 | 1153 fax speed-dial list | SF | speed-dial bitmap (0xCE) non-empty |
| 3 | 1154 fax journal | SF | GET 0xEA wValue 0 → byte 0 ≠ 0 |
| 4 | 1155 list of faxes waiting to be sent | SF | GET 0xEA wValue 1 → byte 0 ≠ 0 |

### 9.2 Registration test sheet

System tab button 512 → flag 63 → `SET 0xBB`, no payload (on the wire: data
`00 00 00 00`, §2.4). **C**

### 9.3 Monitor attach flag (0xC2)

At start-up (`0x40f580` sets LastSetFlag 67, this+23940 = 1) and on tray
"restore" (`0x4100a0`): `SET 0xC2 [1]`. On exit (`0x40f580`, Close button id 1 or WM_CLOSE, unless
a firmware update is in progress, this+23932): `SET 0xC2 [0]`. It probably tells the printer
that a PC status monitor is present (**I**). A Linux monitor can mirror this,
but nothing in the utility shows what the printer does with it.

### 9.4 Feature matrix (from model-table flags, §2.2)

| Feature | Plain (0447) | SU (0448) | SF (0449) | Source |
|---|---|---|---|---|
| Status tab (toner, paper, total counter, status) | ✓ | ✓ | ✓ | |
| Job Log: print log | ✓ | ✓ | ✓ | `0x4015d0` |
| Job Log: fax log | — | — | ✓ | flag +0xA4 |
| User Tool: Test / Configuration page | ✓ | ✓ | ✓ | |
| User Tool: fax lists | — | — | ✓ | flag +0xA0 |
| Config: System tab | ✓ | ✓ | ✓ | flag +0x94 |
| Config: Printer tab | ✓ | ✓ | **—** | flag +0x98 |
| Config: Copy tab | — | ✓ | **—** | flag +0x9C |
| Config: Fax tab | — | — | ✓ | flag +0xA0 |
| Paper Size/Type dialog | ✓ | ✓ | ✓ | |
| SF-only polls (0xCE, 0xEA, 0xE6) | — | — | ✓ | class index 2 |
| Service mode CCD fields (918–921) | disabled | ✓ | ✓ | `0x40ae20` |
| Service mode ADF fields (922–924) | disabled | disabled | ✓ | `0x40ae20` |
| Counter rows (§10.4) | subset | more | all | `0x417870` |

The table data says the utility does **not** offer the Printer or Copy tab
on SF models, even though the hardware copies. This is what v1.03 does; whether
the SF firmware answers 0xB4–0xB6/0xA7–0xBA is **?**. **C**

## 10. Dangerous areas — do NOT expose by default

> Everything in this section can brick the device, invalidate its identity,
> erase user data or defeat safety interlocks. A Linux GUI should hide these
> behind an explicit "expert/service" build flag. Document only.

### 10.1 Firmware update — `0x409480 (fw_update_dlgproc)`, `0x401c70`/`0x401f60`, I/O thread `0x4023df`

1. The user picks a `*.dwn` file. The first bytes must be `Mei2`:
   `Mei2CTL` + 2-char target (`AS` plain, `A3` SU, `A4` SF, checked against
   the class index) = **controller** firmware; `Mei2ENG` = **engine** firmware.
   Otherwise the utility shows string 2016 (bad file format). **C**
2. Requires the "idle" status set of §4.3 and (SF) the 0xE6 flag. **C**
3. The file is copied to `MonSet.bin`, SetFlag = 64. The I/O thread opens the
   **Windows print queue** and sends one RAW job named `UPDATE FW`:
   `"\x1B%-12345X@PJL\r\n@PJL SET JOB=UPDATEFW\r\n@PJL SET IMAGELEN=<file size>\r\n"`
   followed by the **entire file** unchanged (no UEL trailer). **C**
4. Progress and result arrive only through the status code: 100040/100041
   (controller downloading/updating), 100042 complete, 100043 failure;
   100044–100047 likewise for the engine. Afterwards the user must power-cycle.
   **C**

On Linux this would be a raw job to the printer's bulk OUT endpoint (CUPS raw
queue or `/dev/usb/lp*`). Nothing beyond the 7-byte (`Mei2ENG`) or 9-byte
(`Mei2CTLxx`) magic is validated by the utility; the image format is **?**.

### 10.2 Service mode — entry `0x40f120`, dialog `0x40d300`/`0x40ba50`, timeout `0x403a80`

* **Hidden entry**: in the About dialog (309), right-button **double-click**
  (`WM_RBUTTONDBLCLK`) inside picture 402 while holding **Ctrl+Shift**. **C**
* Preconditions: status not 100040–100047/100007, then `GET 0xD1` byte 0 must be
  1 (0 ⇒ refused with a device-busy message that is hard-coded in the EXE, not
  in the string table). Then `GET 0xC7`. **C**
* **Lock**: on dialog init `SET 0xD0 [1]` (enter); on Cancel/close/OK/Factory
  Default `SET 0xD0 [0]` (leave). While open the utility sends `SET 0xE5` (no
  data) at most every 5 s whenever a field is edited (`0x40ba10`), and slows its
  liveness ping to 5 s. The keep-alive also resets the inactivity timer
  (this+90256): after **10 minutes** (`0x927C0` ms) without one, the timeout
  thread sends `SET 0xD0 [0]`, shows string 1861 (service-mode timeout) and
  closes the dialog. **C**
* Data: GET group 51 on open; **OK** validates the serial (exactly 11
  chars), calls `GET 0xD2`, queues SET group 51 (0xC7, 0xC6, 0xC9, 0xCA serial
  write, 0xD3) and immediately sends `SET 0xD0 [0]`. The SET group runs
  asynchronously on the I/O thread, so the leave command is probably sent
  before the writes. The order on the wire cannot be proven statically (**?**).
  Apply (507) only re-validates and sends nothing (`0x40ba50` case 507). **C**

### 10.3 Service-mode data blocks

**0xC7 Engine maintenance (6 bytes, RW)** — `0x4172c0` / `0x4175e0`

| Byte | Field | Encoding |
|---:|---|---|
| 0 | Fuser SC Detect | 0 Off, 1 On |
| 1 | Fuser Temperature | integer 0..40 (UI) |
| 2 | Destination | 0 Japan, 1 North America, 2 Europe, 3 Asia, 4 China, 5 Taiwan, 6 Korea, 7 other |
| 3 | Brand ID | 1 = RICOH (only value offered) |
| 4 | **PnP Name** (model identity) | 0..8 per §2.2; changing it changes how hosts identify the device |
| 5 | S. Mode | integer 0..255 |

**0xC6 Factory registration (4 bytes, RW)**: `[0] = H + 40`, `[1] = V + 40`
(H, V ∈ −40..+40); bytes 2–3 not interpreted (sent back as stored). **C**

**0xC9 Controller maintenance (8 bytes, RW)** — `0x416dc0` / `0x417060`

| Byte | Field | Display = f(raw) | Raw = g(display) | UI range |
|---:|---|---|---|---|
| 0 | CCD Main Zoom % | `(raw − 95) × 0.4 + 98.0` | `95 − (980 − round(10·x)) / 4` | 98.0–102.0 |
| 1 | CCD Sub Zoom % | same | same | 98.0–102.0 |
| 2 | CCD Main Regist mm | `(raw − 90) × 0.5 − 5.0` | `2·(x + 5) + 90` | −5.0–5.0 |
| 3 | CCD Sub Regist mm | same | same | −5.0–5.0 |
| 4 | ADF Sub Zoom % | zoom formula | | 98.0–102.0 |
| 5 | ADF Main Regist mm | regist formula | | −5.0–5.0 |
| 6 | ADF Sub Regist mm | regist formula | | −5.0–5.0 |
| 7 | unused | | | |

(raw 100 ≙ 100.0 % / 0.0 mm.) **C**

**0xCA SET (13 bytes, W-only) = serial number write**: `char[13]` from edit
912 (11 chars + NULs). **C** — **never expose.**

**0xD3 Des Mode (1 byte, RW)**: 0/1 (see §5.3).

### 10.4 Service-mode read-only blocks

**0xC1 Counter information (64 bytes, 16 × u32 LE)** — `0x417870`. The same
bRequest is group 1's "counter" request.

| u32 # | Offset | Label | Shown for |
|---:|---:|---|---|
| 0 | 0 | 1720 Print Total | all |
| 1 | 4 | 1721 Scan Total | SU, SF |
| 2 | 8 | 1722 Full Color (scan) | SU, SF |
| 3 | 12 | 1723 Black (scan) | SU, SF |
| 4 | 16 | 1724 ADF Scan | SF |
| 5 | 20 | 1874 ADF Jam | SF |
| 6 | 24 | 1725 Printer | all |
| 7 | 28 | 1726 Copier | SU, SF |
| 8 | 32 | 1727 Scanner | SU, SF |
| 9 | 36 | 1722 Full Color (scanner) | SU, SF |
| 10 | 40 | 1723 Black (scanner) | SU, SF |
| 11 | 44 | 1728 Fax | SF |
| 12 | 48 | 1729 Transmission | SF |
| 13 | 52 | 1730 Reception | SF |
| 14 | 56 | 1731 Jam Total | all |
| 15 | 60 | (Status page "Total") | all (§5.4) |

**0xCA GET Error history (16 bytes)** — `0x418770`. Bytes 0–7 (SC log, label 1732):
`0x49` SC101, `0x4A` SC871, `0x4B` SC650, `0x4C` SC202, `0x4D` SC203, `0x4E` SC204,
`0x4F` SC220, `0x50` SC268, `0x51` SC491, `0x52` SC500, `0x53` SC541, `0x54`
SC542, `0x55` SC543, `0x56` SC544, `0x57` SC545, `0x58` SC551, `0x59` SC553,
`0x5A` SC554, `0x5B` SC556, `0x5C` SC559, `0x5D` SC587, `0x5E` SC669, `0x5F` SC670,
`0x60` SC688, `0x61` SC828, `0x62` SC560; other values are not listed. Bytes
8–15 (error log, label 1733): `0x06` → error code 6; `0x0D, 0x22, 0x2D, 0x2E,
0x37, 0x3A, 0x40–0x46, 0x75` → error code 3; `0x3B, 0x3C` → error code 5;
others ignored.
**C**

**0xED (4 bytes)**: u32 LE count of AC power instability events, label 1680.
**C**

### 10.5 Destructive commands

| Command | Request | Trigger | Notes |
|---|---|---|---|
| **Fuser SC reset** | `SET 0xC8`, no payload (flag 68) | Service mode button 514, after `GET 0xD2` | clears a fuser service-call lock (**I** from label) |
| **Factory default** | `SET 0xCC [0x00]` (flag 69) | Service mode button 516, after `GET 0xD2`; then leaves service mode | resets settings (**I** from label) |
| Serial write | `SET 0xCA` 13 bytes | Service mode OK | |
| Identity change | `SET 0xC7` byte 4 (PnP), byte 3 (brand), byte 2 (destination) | Service mode OK | after a change, the utility's own identity check (§2.1) may reject the device |
| Firmware update | spooler RAW job (§10.1) | System tab → 505 | |
| **Counter reset** | — | — | **None exists in v1.03**: no request writes 0xC1/0xED; counters are read-only here. **C** (no writer in `monset_build_for_flag`) |

## 11. Polling cadence and timeouts

### 11.1 Loops

Both worker loops wait up to 100 ms on the stop event and then sleep 50 ms, so a
queued flag is picked up within ~150 ms and its result within another ~150 ms.
**C** (`0x4022d0`, `0x4051b0`)

| What | Interval | Condition | VA |
|---|---|---|---|
| Status text (0x09) | 1 s | `SmonFlag` = 1, device online | `0x402540` |
| Status-tab data (group 1) | continuous: re-queued as soon as the previous result is parsed (≈ 0.3–0.5 s) | main window, Status tab | chain table `0x434c00`/`0x434d60` |
| Speed-dial bitmap (group 14) | continuous | SF, User Tool tab | chain table `0x434d60` |
| Job logs | once per tab activation | Job Log tab | |
| Config tab group | once per tab activation (no re-read after a SET) | config dialog | `0x40e470` |
| 0xEA wValue 0 and 1 | 1 s | SF, main window, User Tool tab | `0x402690`, `0x4026a4` |
| 0xE6 | 1 s | SF, config dialog, System tab | `0x4026e8` |
| Speed-dial bitmap re-check (local, no USB) | 0.5 s | SF, User Tool tab | `0x402622` |
| Liveness ping (GET 0xA4) | 0.5 s (config dialog or not on User Tool tab); 1 s (User Tool tab); 2.5 s (User Tool tab and status 100011); 5 s (service mode) | device open | `0x405353` |
| Reconnect attempt | 1 s | offline | `0x4039a0` |
| Heartbeat file | 2 s | always | `0x412d10` |
| Service-mode keep-alive 0xE5 | ≤ 1 per 5 s, only on edits | service mode | `0x40ba10` |
| Service-mode timeout | 10 min of inactivity (reset by each 0xE5) | service mode | `0x403a80` |

### 11.2 Liveness ping

`0x41a720`: `GET bRequest 0xA4` reusing the wValue/wLength of the previous request
(normally 1 byte). 0 bytes returned ⇒ offline (status 100007, controls
disabled, `reconnect_thread` reopens). On Linux, use `GET 0xA4, wLength 1`. **C**

### 11.3 Timeouts

No USB timeouts are set; the utility relies on usbprint defaults. A Linux
implementation should use ~2 s per control transfer and treat a timeout like
the 0-byte case (status 100007). **I**

## 12. Open questions / to verify on hardware

1. **SET data framing** (§2.4): does the device expect the 4-byte
   `[wIndex][len]` prefix (as usbprint sends it) or the raw payload? Test with
   0xBD (Low Humidity) and read back; or capture the Windows utility with
   USBPcap. Highest priority.
2. **wValue for indexed records**: confirm the record index is in the high byte
   (0xC3/0xC4/0xC5 with wValue `i << 8`). If index 1 returns the same data as
   index 0, try `wValue = i`.
3. **wIndex** used by usbprint on SU/SF (printer interface 1): try the interface
   number first, then 0x0000/0x0100; note which the firmware accepts.
4. bmRequestType that usbprint uses (0xC1/0x41 assumed); recipient = device
   (0xC0/0x40) might also be accepted.
5. Meaning of 0xCD, 0xD3 ("Des Mode"), 0xC2, 0xE5, 0xE6, 0xD1, 0xD2 beyond how the
   UI uses them; unused requests 0x06, 0xB8, 0x08, 0x0A; hidden copy option 0xA7;
   paper type 10 (string 1543); model flag +0x90.
6. Whether SF firmware supports the Printer/Copy settings the utility hides.
7. Concurrency with an active print job: the printer may refuse or delay control
   requests while a job is streaming (the CUPS project saw this). The utility
   does not handle it specially.
8. Status-reply prefix: the utility only uses bytes 5..10; check for other
   `KEY=value` lines in the 1024-byte reply.

---

## Appendix A — Dialogs: control IDs, string IDs and bitmaps

This appendix maps each dialog's control IDs to their meaning, with string-table
IDs and bitmap IDs as numbers. Layout (control classes, positions, sizes,
fonts) and Ricoh's captions are left out. **C** throughout.

* The DIALOG templates carry **empty captions**. Every label is set at runtime
  from the string table by `LoadStringA`/`SetDlgItemTextA` in the functions
  listed for each dialog below (its init function, or its dlgproc where no init
  is listed); the string IDs here come from those calls.
  `re/tools/dlgdump.py` lists the controls of DIALOG resources that have
  already been extracted from your own copy of `RXEG_STMON.exe` (e.g. with
  7-Zip). Because the captions are empty it gives IDs and layout only, not
  the labels.
* Tab pages 300–302 sit in tab control 400 of the main window; pages 304–307
  in tab control 401 of dialog 303 (page table `0x435280`).
* Spin scrollbars 980–998 step the adjacent edit.
* Statics 404–409 are bitmap paint targets (the code also paints a 417, which is in none of these templates). "Hidden" means hidden in
  the template; the code shows or paints the control when needed.

**101 — main window.** Title not set from the string table (tray tooltip set
separately).

| ID | Meaning |
|---:|---|
| 409 | printer picture (hidden): model bitmap 3014/3015/3016/3045 plus the status record's main and overlay bitmaps (§4.2), painted by `0x40ee50` |
| 411, 412 | frames, no function |
| 413 | printer (queue) name, set with `SetDlgItemTextW` |
| 801 | status text: title + blank line + detail of the status record (+128/+130, §4.2) |
| 400 | tab control: 1108 Status (page 300), 1122 Job Log (301), 1147 User Tool (302) |
| 500 | About button, 1100 → dialog 309 |
| 502 | Help button, 1102 |
| 1 | Close button, 1103 (sends `SET 0xC2 [0]`, §9.3) |
| 517 | Select Device button, 1808 → dialog 313 |

**300 — Status tab** (dlgproc `0x40e080`, init `0x40d470`).

| ID | Meaning |
|---:|---|
| 750 / 751 / 752 | section frames: paper 1110, toner 1114, counter 1119 |
| 600 / 627 | paper-size label 1111 / value text (0xA4 → 1500–1527 or 1164, §5.2) |
| 601 / 628 | paper-type label 1112 / value text (0xA5 → 1540–1544, §5.2) |
| 602 | toner text (0x95 band → range text, 1115, 1116 or `**`, §5.1) |
| 404, 405 | toner gauge bitmaps (hidden, painted, §5.1) |
| 603 / 604 | total-counter label 1120 / value (0xC1 u32 @60, §5.4) |
| 510 | Change button, 1233 → dialog 308 |

**301 — Job Log tab** (dlgproc `0x4017a0`, init `0x4015d0`).

| ID | Meaning |
|---:|---|
| 605 | log selector label 1123 |
| 1402 | log selector: 1124 print log, 1125 fax log (SF only) |
| 808 | print-log list, columns 1128, 1129, 1130, 1131, 1126 (§7.1) |
| 809 | fax-log list (hidden; SF), columns 1137, 1138, 1139, 1140, 1141, 1130, 1126 (§7.2) |

**302 — User Tool tab** (dlgproc `0x414030`, init `0x413cf0`).

| ID | Meaning |
|---:|---|
| 753 / 606 | list/test frame 1149 / label 1150 |
| 1403 | list/test combo: 1151, 1152, 1153, 1154, 1155 (last three SF only) = `SET 0xA2` index 0–4 (§9.1) |
| 504 | Print button, 1156 → `SET 0xA2` |
| 513 | Printer Configuration button, 1157 → dialog 303 |

**303 — Printer Configuration**, title 1157 (dlgproc `0x4068f0`).

| ID | Meaning |
|---:|---|
| 401 | tab control: 1162 System (304), 1192 Printer (305), 1204 Copy (306), 1215 Fax (307), per model (§9.4) |
| 506 / 511 / 507 / 502 | OK 1104, Cancel 1105, Apply 1106, Help 1102 (OK/Apply queue the tab's SET group, §6) |

**304 — System tab** (dlgproc `0x40acd0`, init `0x408a40`).

| ID | Meaning |
|---:|---|
| 754 | custom-size frame 1164 |
| 607 / 1404 | unit label 1165 / unit combo 1166 mm, 1167 inch (0xA6 byte 0) |
| 608 / 900 / 980 | width range label 1168 (mm) or 1170 (inch) / width edit / spin |
| 609 / 901 / 981 | length range label 1169 (mm) or 1171 (inch) / length edit / spin |
| 757 | registration frame 1235 |
| 512 | test-sheet button 1236 → `SET 0xBB` (§9.2) |
| 629 / 909 / 985 | horizontal label 1237 (−6..6) / edit (0xBC byte 0) / spin |
| 630 / 910 / 986 | vertical label 1238 (−6..6) / edit (0xBC byte 1) / spin |
| 610 / 1405 | Energy Saver Mode 1 label 1174 / Off/On combo (0xAB) |
| 611 / 1406 | Energy Saver Mode 2 label 1175 / Off/On combo (0xAC); both hidden when destination = EU (§5.3) |
| 612 / 902 / 982 | ES2 timer label 1257 (1–240 min), or 1176 (1–30 min) when destination = EU / minutes edit (0xAD) / spin |
| 631 / 1413 | Low Humidity Mode label 1239 / Off/On combo (0xBD) |
| 632 / 1414 | Image Density label 1240 / combo −3..+3 (0xBE) |
| 613 / 1407 | Fixed USB Port label 1180 / Off/On combo (0xAF) |
| 505 | firmware-update button 1182 → dialog 311 |
| 406 | marker bitmap 3003 (hidden; painted unless destination = EU) |

**305 — Printer tab** (dlgproc `0x4089f0`, init `0x408790`).

| ID | Meaning |
|---:|---|
| 614 / 1408 | Sub Paper Size label 1194 / combo 1160 Off, 1159 On (0xB4) |
| 615 / 1409 | Auto Continue label 1197 / combo 1160 Off, 1326 0 s, 1327 10 s, 1328 30 s (0xB5) |
| 616 / 1410 | I/O Time Out label 1198 / combo 1199 Off, 1200 15 s, 1201 60 s, 1202 300 s (0xB6) |

**306 — Copy tab** (dlgproc `0x4072a0`, init `0x406da0`).

| ID | Meaning |
|---:|---|
| 617 / 1411 | label / combo for 0xA7 (visible in the template, hidden at runtime by the init code), items 1209, 1207, 1208 absent from every build (§6.3) |
| 618 / 1412 | Toner Save label 1211 / Off/On combo (0xB2) |
| 619 / 1413 | Reduce/Enlarge label 1213 / ratio combo, metric or inch list by destination (0xA8, §6.3) |
| 620 / 903 / 983 | zoom label 1241 (25–400 %) / zoom edit (0xBA) / spin |
| 408 | marker bitmap 3003 (hidden) |

**307 — Fax tab** (dlgproc `0x408430`, init `0x407860`).

| ID | Meaning |
|---:|---|
| 755 | fax-information frame 1230 |
| 621 / 904 | own-name label 1231 / edit, ≤ 20 chars (0xBF) |
| 622 / 905 | own-number label 1232 / edit, ≤ 20 chars (0xC0) |
| 756 | speed-dial frame 1216 |
| 623 / 906 / 984 | slot label 1217 (00–99) / slot edit, 2 digits / spin |
| 624 / 907 | destination label 1218 / edit, ≤ 20 chars |
| 625 / 908 | fax-number label 1219 / edit, ≤ 40 chars |
| 507 | button 1220: stores the edited speed-dial row in the local copy (§6.4) |
| 626 / 803 | list label 1224 / speed-dial list, columns 1225 slot, 1226 destination, 1227 fax number |
| 508 / 509 | Delete 1221 / Delete All 1222, both after a yes/no confirmation (§6.4) |
| 407 | marker bitmap 3002 (hidden) |

**308 — Paper Size / Type**, title 1234 (init `0x40ddf0`).

| ID | Meaning |
|---:|---|
| 600 / 1400 | size label 1111 / size combo: 1500, 1501, 1502, 1503, 1504, 1505, 1514, 1518, 1519, 1506, 1507, 1515, 1525, 1526, 1527, 1164 (list `0x435130`, §5.2) |
| 601 / 1401 | type label 1112 / type combo: 1540, 1541, 1542, 1544 (list `0x4351fc`) |
| 506 / 511 | OK 1104 (→ flag 1, `SET 0xA4`, `SET 0xA5`) / Cancel 1105 |

**309 — About**, title 1100 (dlgproc `0x40f120`).

| ID | Meaning |
|---:|---|
| 804 | listbox: printer name, program version, copyright lines |
| 506 | OK 1104 |
| 402 | hidden picture; Ctrl+Shift + right double-click here opens service mode (§10.2) |
| 403 | hidden icon |

**310 — Service Mode**, title 1681 (dlgproc `0x40d300`, init `0x40ae20`) — DANGEROUS.

| ID | Meaning |
|---:|---|
| 758 | engine-maintenance frame 1691 |
| 633 / 1415 | Fuser SC Detect label 1682 / combo 2039 Off, 2040 On (0xC7 byte 0) |
| 634 / 911 / 987 | fuser-temperature label 1683 / edit 0..40 (0xC7 byte 1) / spin |
| 635 / 912 | serial label 1684 / edit, exactly 11 chars (0xCA write, §10.3) |
| 636 / 1416 | destination label 1685 / combo, values 0–7 = 2036, 1706, 1707, 2037, 1708, 1709, 2038, 1711 (0xC7 byte 2; order of §5.3) |
| 637 / 1433 | brand label 1686 / combo with the single item 1713 (0xC7 byte 3 = 1) |
| 638 / 1417 | PnP-name label 1687 / combo, values 0–8 = 1864–1872 (0xC7 byte 4; same order as the PnP index of §2.2) |
| 652 / 1418 | Des Mode label 1863 / combo 0/1 (0xD3) |
| 639 / 914 / 998 | S. Mode label 1688 / edit 0..255 (0xC7 byte 5) / spin |
| 759 | factory-registration frame 1692 |
| 640 / 915 / 988 | horizontal label 1689 / edit −40..40 (0xC6 byte 0) / spin |
| 641 / 916 / 989 | vertical label 1690 / edit −40..40 (0xC6 byte 1) / spin |
| 775 | controller-maintenance frame 1712 |
| 642–648 / 918–924 / 990–996 | labels 1697–1703 / edits / spins for 0xC9 bytes 0–6 in order: CCD main zoom, CCD sub zoom, CCD main regist, CCD sub regist, ADF sub zoom, ADF main regist, ADF sub regist (§10.3; enabling per model §9.4) |
| 514 | Fuser SC Reset button 1695 → `SET 0xC8` (§10.5) |
| 516 | Factory Default button 1734 → `SET 0xCC` (§10.5) |
| 760 / 805 | counter frame 1693 / counter list (§10.4) plus the controller firmware version (label 1696, §8) |
| 761 / 806 | error-history frame 1694 / list: SC log 1732, error log 1733, AC power count 1680 (§10.4) |
| 506 / 511 / 507 | OK, Cancel, Apply with this dialog's own strings 1763, 1764, 1765 |

**311 — firmware update**, title 1183 (dlgproc `0x409480`) — DANGEROUS.

| ID | Meaning |
|---:|---|
| 650 | system-information label 1184 |
| 807 | info list: 1185 vendor, 1186 model, 1187 controller FW, 1188 engine FW (§8) |
| 651 | confirmation label 1736 (asks whether to update the controller firmware) |
| 506 / 511 | OK 1104 (opens the file dialog for `*.dwn`, §10.1) / Cancel 1105 |

**313 — Select Device**, title 1770 (dlgproc `0x406840`).

| ID | Meaning |
|---:|---|
| 655 / 811 | device-list label 1810 / list of the matching `RICOH SP 11x DDST` queues (§2.1) |
| 506 / 511 | OK 1104 / Cancel 1105 |

## Appendix B — Tables quick reference

| Table | VA | Entry | Dumper |
|---|---|---|---|
| Model records | 0x431068 | 172 B × 9 | `stmon_tables.py … models` |
| Status-channel requests | 0x431674 | 8 B × 3 | `… statusreq` |
| Status records | 0x431690 | 144 B × 94 (+ empty terminator) | `… status` |
| Vendor requests | 0x4353a0 | 16 B × 49 + end | `… reqs` |
| Flag/group triples | 0x4356c0 | 12 B | `… flags` |
| Refresh chain (non-SF / SF) | 0x434c00 / 0x434d60 | `{done flag, dialog, tab, next flag}` × 16 B, −1 ends | — |
| Tab pages (main / config) | 0x435280 | `{dlg id, string id, index, dlgproc, GET flag, tab id}` × 24 B | — |
| Paper size / type combo lists | 0x435130 / 0x4351fc | `{mask, string id, item data}` × 12 B | — |
| Copy ratio lists (metric / inch) | 0x43503c / 0x435060 | 9 string IDs | — |
| Combo string lists | 0x43509c Off/On, 0x4350a4 I/O timeout, 0x4350b4 auto continue, 0x4350c4 mm/inch, 0x4350d4 Off/On (service), 0x4350dc destinations, 0x435100 PnP names, 0x435340 list/test items | u32 string IDs | — |
| Job-log column IDs / widths | 0x431008/0x43101c (print), 0x431030/0x43104c (fax) | u32 | — |

