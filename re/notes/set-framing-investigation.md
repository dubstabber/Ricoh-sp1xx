# Vendor SET framing: investigation, hang analysis and test plan

Device under test: Ricoh SP 112SU, USB `05ca:0448`. Interface 0 is the scanner
(vendor class), interface 1 is the printer (`usblp`). The results apply to the
whole SP 110/111/112 plain/SU/SF family.

Date: 2026-11-26. Everything here comes from static analysis, decompilation of
Microsoft's driver binaries, and prior art. **Nothing was sent to the printer
while this note was written.**

Labels follow `status-monitor-protocol.md`:
* **C**: confirmed from code at the cited address.
* **I**: inferred.
* **?**: speculative.

Frames are written as `bmRequestType bRequest wValue wIndex wLength | data bytes`.
The setup fields are shown as numbers, the data stage as raw bytes in wire order.

---

## 0. Summary

1. **Windows `usbprint.sys` does not strip anything.** For
   `IOCTL_USBPRINT_VENDOR_SET_COMMAND` (0x220038) it puts the entire IOCTL
   input buffer, from byte 0, into the OUT data stage, with
   `wLength = InputBufferLength`. It builds wIndex itself from the selected
   interface: `(bInterfaceNumber << 8) | bAlternateSetting`. **C**, checked in
   builds 10.0.10240, 10.0.19041 and 10.0.26100.
2. Ricoh's utility passes a 7-byte header plus the payload. So every SET the
   firmware has ever received from Windows looks like this:
   * setup: `41 <req> <wValue> 0100 <n+7>`
   * data: `<req> <wValue MSB> <wValue LSB> 00 00 <n lo> <n hi> <payload>`

   Low Humidity ON is `41 BD 0000 0100 0008 | BD 00 00 00 00 01 00 01`.
3. The "4-byte prefix" model in `status-monitor-protocol.md` §0.1, §2.4 and
   §2.4.1 is **wrong**. The frame we tested, `41 BD 0000 0001 0005 | 00 00 01 00 01`,
   is the Windows frame with its first three data bytes cut off. The firmware
   had never seen a frame like that.
4. **Most likely cause of the hang:** the data stage was truncated. The
   firmware expected 8 bytes, or parsed a 7-byte inner header, and got 5. Its
   EP0 handler then never completed the status stage and stayed stuck until
   power-off. This explains the timeout (not a STALL), the dead EP0 afterwards,
   the frozen panel, and why the setting was not applied. **I**
5. **Next step.** Best: capture the real Windows traffic, which needs no
   hand-built bytes. Otherwise, send exactly one Windows-identical SET:
   * monitor attach `41 C2 0000 0100 0008 | C2 00 00 00 00 01 00 01`;
   * then the detach (the same frame with a final `00`);
   * then GET-only liveness checks.

   Low Humidity comes last (§3).

---

## 1. Wire format of a vendor SET

This is a SET of an `n`-byte payload `P` for vendor-table request `R` with table
wValue `W`. `W` is 0 for every setting; for record arrays it is the record
index `i`.

| Field | Value | Basis |
|---|---|---|
| bmRequestType | `0x41` (OUT, vendor, interface) | usbprint builds `URB_FUNCTION_VENDOR_INTERFACE` (0x0018) with `TransferFlags = 0` **C** |
| bRequest | `R` | `= in[0]` **C** |
| wValue | `bswap16(W)`: `0x0000` for settings and actions, `i << 8` for record `i` (0xC5) | `= (in[1] << 8) \| in[2]` **C** |
| wIndex | `(printer bInterfaceNumber << 8) \| bAlternateSetting`: **`0x0100`** on 0x0448/0x0449, `0x0000` on 0x0447 | usbprint takes it from its selected interface, never from the app buffer **C** |
| wLength | **`n + 7`** | `= InputBufferLength` **C** |
| Data | **`[R][wValue MSB][wValue LSB][00 00][n lo][n hi][P0 … Pn-1]`** | `TransferBuffer = SystemBuffer` (no offset) **C** |

Data bytes 1–2 are the wire wValue, big-endian. Bytes 3–4 hold the utility's
table wIndex, which is always 0, little-endian. Bytes 5–6 hold `n`,
little-endian.

### 1.1 Concrete frames

| Operation | Frame |
|---|---|
| Monitor attach `0xC2 [01]` (sent at every utility start) | `41 C2 0000 0100 0008 \| C2 00 00 00 00 01 00 01` |
| Monitor detach `0xC2 [00]` (sent at exit) | `41 C2 0000 0100 0008 \| C2 00 00 00 00 01 00 00` |
| Test page `0xA2 [00]` / configuration page `0xA2 [01]` | `41 A2 0000 0100 0008 \| A2 00 00 00 00 01 00 0x` |
| Paper type Thick `0xA5 [07]` | `41 A5 0000 0100 0008 \| A5 00 00 00 00 01 00 07` |
| Low Humidity ON `0xBD [01]` | `41 BD 0000 0100 0008 \| BD 00 00 00 00 01 00 01` |
| Custom size `0xA6` (5 bytes) | `41 A6 0000 0100 000C \| A6 00 00 00 00 05 00 uu wl wh ll lh` |
| Registration `0xBC` (4 bytes) | `41 BC 0000 0100 000B \| BC 00 00 00 00 04 00 hh vv b2 b3` |
| I/O Time Out `0xB6` / Zoom `0xBA` (u16) | `41 B6 0000 0100 0009 \| B6 00 00 00 00 02 00 lo hi` |
| Fax name/number `0xBF`/`0xC0` (21 bytes) | `41 BF 0000 0100 001C \| BF 00 00 00 00 15 00` + 21 bytes |
| Speed-dial record, slot 3, `0xC5` (61 bytes) | `41 C5 0300 0100 0044 \| C5 03 00 00 00 3D 00` + 61 bytes |
| No-payload actions `0xBB`, `0xC8`, `0xE5` | `41 BB 0000 0100 0007 \| BB 00 00 00 00 00 00` |

On the 0447 (printer interface 0), wIndex is `0x0000` and everything else is
the same.

### 1.2 Confidence

* **That this is what Windows 10/11 puts on the wire: C (≈ 97 %).** The
  remaining doubt covers usbprint builds older than Windows 10, which we have
  not checked, and third-party USB filter drivers. Two things argue against
  any difference before Windows 10:
  * The handler is HP-derived code (`HPUsbIOCTLVendorSetCommand`). It is
    byte-for-byte the same in 2015, 2020 and 2024.
  * Gurich derived wLength 8 for the 1-byte 0xA2 command from usbmon
    captures of Windows on an SP 112, which is 7 + 1.
* **That the firmware expects or accepts this framing: I.** It is the
  only SET framing that Ricoh's shipped software can produce on these models,
  and the one framing that deviated from it wedged the device. The
  alternatives are all unlikely:
  * H1, the tested `n + 4` prefix framing: it is what hung the device;
  * H2, the bare payload with `wLength = n`: no Ricoh software produces it,
    and it shortens the data stage the same way the hung frame did;
  * H3, "the framing was fine and something else hung it": §2 ranks each of
    the other differences from the Windows frame as unlikely or ruled out.

### 1.3 Evidence chain

1. **The utility builds a 7 + n input buffer** (in RXEG_STMON.exe).
   * `0x419820 req_transfer_one` allocates `malloc(len + 8)` (`0x41995f`) and
     fills it:
     * `[0] = bRequest` (`0x419986`);
     * `[1..2] = W` LE (`0x419998` / `0x4199a5`);
     * `[3..4] = table wIndex` (0) (`0x4199b0`);
     * `[5..6] = len` (`0x4199bb`);
     * payload at `+7` (`monset_consume`, `0x419a29`).
   * It then calls `dev_vendor_request(dev, 0x41, [0], bswap16(W), wIndex, len, buf+7)`
     (`0x419a95`). The return value is ignored.
   * `0x41bb50 usb_vendor_ctrl_ioctl` rebuilds the same bytes into the IOCTL
     input:
     * `[0] = req`, `[1..2] = bswap(a5)` (`0x41bc01` / `0x41bc2b`);
     * `[3..4] = wIndex` LE (`0x41bc69`);
     * `[5..6] = n` LE (`0x41bc7e`);
     * payload (`0x41bc96`);
     * `nInBufferSize = n + 7` (`0x41bca5`);
     * IOCTL `0x220038` (`0x41bc55`).

     **C**
2. **usbprint.sys sends the whole buffer.** Checked with `objdump` on
   usbprint.sys builds 10.0.10240, 10.0.19041 and 10.0.26100. The binaries
   come from the Microsoft symbol server (msdl.microsoft.com) and are listed in
   Winbindex:
   https://winbindex.m417z.com/data/by_filename_compressed/usbprint.sys.json.gz.
   * **10.0.19041**, `HPUsbIOCTLVendorSetCommand` @ `0x1c00052e8`:
     * `0x1c0005308 mov rbx,[rdx+18h]` loads `Irp->AssociatedIrp.SystemBuffer`.
     * `0x1c000530f mov r14d,[rax+10h]` loads `Parameters.DeviceIoControl.InputBufferLength`.
     * `0x1c000531c cmp r14d,3 / jb` is the only check: length ≥ 3, otherwise
       `STATUS_INVALID_PARAMETER`.
     * `0x1c0005358..0x1c0005367` builds Value as `(in[1] << 8) | in[2]`.
     * `0x1c0005360 mov r8b,[rbx]` / `0x1c00053a0 mov [rsi+81h],r8b` sets Request.
     * `0x1c0005383..0x1c00053a7` sets Index from `iface[2] << 8 | iface[3]`
       (`USBD_INTERFACE_INFORMATION.InterfaceNumber` / `.AlternateSetting`).
     * `0x1c00053bd mov dword [rsi],180088h` sets the URB to length 0x88,
       function 0x18 (VENDOR_INTERFACE).
     * `0x1c0005390 and dword [rsi+20h],0` sets TransferFlags = OUT.
     * **`0x1c00053c6 mov [rsi+24h],r14d`** sets `TransferBufferLength = InputBufferLength`.
     * **`0x1c00053ca mov [rsi+28h],rbx`** sets `TransferBuffer = SystemBuffer` (no +3).
     * `0x1c00053d5` sets the timeout `0xFFFFFFFFFD050F80` (5 s relative).
     * `0x1c00053fb and qword [rdi+38h],0` sets `Irp->IoStatus.Information = 0`
       on every path.
   * **10.0.10240**, @ `0x1c0003a18`: the same code.
     * `0x1c0003a46 mov ebp,[rax+10h]`, `0x1c0003ae3 mov [rsi+24h],ebp`,
       `0x1c0003ae6 mov [rsi+28h],rdi`.
     * The timeout argument is `xor r8d,r8d` (NULL), so it waits forever.
   * **10.0.26100**, inlined in `USBPRINT_ProcessIOCTL`:
     * `0x1c0004bec mov eax,[rdx+10h]` → `[rbp-65h]`;
     * `0x1c0004c97 mov dword [rbx],180088h`;
     * `0x1c0004c9d mov [rbx+24h],eax`;
     * `0x1c0004ca4 mov [rbx+28h],r12`.

   **C**
3. **usbccgp.sys passes it through.** The SU/SF are composite devices, so
   usbprint sits on top of usbccgp. `DispatchPdoUrb` in usbccgp.sys 10.0.19041
   handles only URB functions 0x00, 0x01, 0x0B and 0x3B itself. Every other
   function, including 0x18, goes to the parent unmodified ("URB function …
   not implemented - passing to parent"). ReactOS `drivers/usb/usbccgp/pdo.c`
   behaves the same way. **C**
4. **Independent corroboration:**
   * **Gurich** (the Gurich driver, `src/prntother.c:111-115`) sends
     `libusb_control_transfer(h, 0x41, 162 /*0xA2*/, 0x0000, 0, testpagebuf, 8, 5000)`.
     The payload is 1 byte, so wLength 8 = 7 + 1. Its README lists "print the
     built-in test page" as working. The author built the driver from usbmon
     captures of Windows on an SP 112 (05ca:0447, so wIndex 0 is what usbprint
     would send there). Caveat: the 8 bytes are an uninitialised stack buffer.
     **I**
   * **Ricoh SP 150 "VOP" tool** (https://github.com/xoss/ricoh-sp150-lhpl,
     `sp150ctl.c`) is a reimplementation of Ricoh's own Mac/Linux utility. Its
     OUT request is `0x41 / 0x4d / wValue 0x3c2b / wIndex 0x100`, and the data
     begins `4d 3c 2b`: bRequest, then wValue MSB-first. That is exactly the
     usbprint whole-buffer layout, reproduced without usbprint, including
     wIndex 0x0100. It uses 5 s timeouts. **C** (for that model)
   * **Canon MegaTank reset project**
     (https://github.com/Jesssullivan/canon-megatank-reset,
     `src/canon_megatank/protocol/servicemode_transport.py`). An independent
     decompile of usbprint 10.0.26100.8328 reaches the same result. The author
     reports that it was confirmed live on a Canon G6020: a stripped prefix
     STALLs, the verbatim frame works. **I**
   * The same 7 + n SET builder also appears in the driver UI `rxeg2iui.dll`
     (`sub_18008ABE0`, `cbIn = n + 7` with IOCTL 0x220038). That copy is only
     ever called for GETs. The language monitor `rxeg2lmon.dll` contains no
     0x220038 at all. So no other SET framing exists anywhere in Ricoh's
     driver package (r74516xx). **C** (from disassembly of `rxeg2iui.dll` and
     `rxeg2lmon.dll`)
   * The usbscan path (`0x80002024`, `IO_BLOCK_EX`, bare payload) is dead for
     the printer. `device_select_and_open` calls `dev_set_transport_kind(dev, 0)`
     at `0x41387f` / `0x413882` before `dev_open` at `0x4138bc`. Ricoh's WIA
     driver uses that path only for GET 0x09 on the scanner interface. **C**
     (RXEG_STMON.exe at the cited addresses; for the WIA driver, from its
     disassembly)

### 1.4 What Windows sends for GETs (for comparison)

* Setup is `C1 <req> <wValue> 0100 <wLength>`. The IOCTL input is 3 bytes,
  so the app's wIndex and wLength never reach the device. usbprint fills
  wIndex the same way it does for SETs (19041 `0x1c00054af..0x1c00054dc`).
  **C**
* `wLength = OutputBufferLength`, which is almost always **1024** on Windows:
  * the I/O thread buffer is `n1024 = 1024` (`0x402482`) and is reset for
    every group member (`0x41a0db`);
  * the status poll uses 1024 (`0x402538`);
  * direct GETs such as `0xD2` use 1024 (`0x40b9df`).

  Inside record arrays the length shrinks to the previous reply's length
  (`0x419b1d`). The ping reuses whatever wLength the previous request had.
  **C**
* usbprint refuses output buffers shorter than 3 bytes without sending
  anything (19041 `0x1c000545a cmp r15d,3`). So the firmware has never seen a
  GET with `wLength < 3` from Windows. **C**
* On Linux, exact lengths, 1-byte GETs and `wIndex = 1` all work
  (`hardware-validation.md`). The firmware ignores wIndex on GETs and answers
  with short replies.

---

## 2. Why the 2026-11-26 SET hung

| | Windows (usbprint) | Our test |
|---|---|---|
| Setup | `41 BD 0000 0100 0008` | `41 BD 0000 0001 0005` |
| Data | `BD 00 00 00 00 01 00 01` | `00 00 01 00 01` |
| Preceding GET 0xD2 | wLength 1024, then a 1 s sleep only if byte 0 == 0. Only when registration, humidity or density changed. | wLength 1 |
| Timeout | 5 s, then cancel (19041/26100); none (10240) | 2 s |
| Other writes | The whole System group, back to back: A6, BC, AB, AC, AD, BD, BE, AF | 0xBD alone |
| Earlier in the session | `SET 0xC2 [01]` at start-up | none |

Ranked causes:

1. **The data stage was truncated or mis-framed. Primary (I, ≈ 80 %).**
   Every Windows SET carries a 7-byte header before the payload. Two
   mechanisms both produce what we saw:
   * **(a) Waiting for missing bytes.** The firmware knows the frame length
     from its own request table (7 + 1 for 0xBD), or reads it from
     `data[5..6]`, which we never sent. It keeps waiting on EP0 OUT for bytes
     that never come, so it never arms the status-stage ZLP. The host sees NAKs
     until its 2 s timeout. The handler is still blocked when the next SETUP
     arrives, so every later request also times out.
   * **(b) Parsing a garbage header.** The firmware parsed `data[0] = 0x00` as
     the command, with the length taken from stale buffer bytes. It ran a
     nonexistent or garbage-length handler and never returned.

   On this class of firmware the USB handler and the panel almost certainly
   share one task or main loop. That explains the frozen panel. It also
   explains why the setting was not applied (the 0x01 payload byte would sit
   at offset 7) and why only a power cycle helped.

   A detail that slightly favours (a): Gurich's 8-byte SET with uninitialised
   contents evidently did not wedge the printer. That points to length, not
   content, as what matters. **?**
2. **The 2 s timeout cancelling the transfer. Co-factor, not the cause
   (≈ 10 %).** Under cause 1 the transfer could never have completed, so a
   longer timeout would not have helped. For correct SETs that commit to
   NVRAM or wake the engine, use ≥ 5 s, as Windows does. SP 150 firmware is
   known to keep a stale reply after a timed-out request.
3. **wIndex `0x0001` instead of `0x0100`. Unlikely (≤ 5 %).** GETs work with
   wIndex 0, 1 and 0x0100. Ricoh's own WIA driver sends GET 0x09 with
   wIndex 1. A recipient check would normally STALL, not time out. Still, use
   0x0100 so the frame matches Windows.
4. **Unlikely (≤ 2 % each):**
   * the missing `0xC2 [01]` attach (Gurich's SET works without it);
   * the missing 1 s settle (D2 has always returned `01` on this unit, see
     `hardware-validation.md`);
   * `GET 0xD2` with wLength 1 (other 1-byte GETs work);
   * writing 0xBD alone instead of the whole group (this matters at protocol
     level, not at EP0 level);
   * concurrent usblp/CUPS traffic (EP0 transfers are serialised by the host
     controller, and Windows tolerates GETs between group members).
5. **Ruled out:**
   * bmRequestType: 0x41 is exactly what usbprint sends.
   * The overall length of the GET 0xD2: other short GETs worked before and
     after it in earlier sessions.

The two density LEDs lit at once are unexplained. **?** The panel task may
have frozen mid-update, or this may be one of the SP 112's documented
indicator-lamp error patterns; the user guide's indicator table may say.
Write it down if it happens again.

---

## 3. Hardware test plan, safest first

### 3.1 Rules for every step

* **Preconditions:**
  * Status is Ready (`CODE=100001`), no print or scan job is running, the CUPS
    queue is idle (`cupsdisable <queue>` for the duration), the GUI monitor is
    closed, and nothing has `/dev/usb/lp*` open.
  * `usblp` may stay bound: usbfs lets vendor requests through without a claim.
  * Paper is loaded for step 3.
* **Logging:** capture each step on the Linux side too:
  ```
  sudo modprobe usbmon
  sudo cat /sys/kernel/debug/usb/usbmon/<bus>u > stepN.txt
  ```
  You can use Wireshark on `usbmon<bus>` instead. Keep the exact bytes on
  record.
* **One SET at a time**, from a fresh process, with **timeout 10 000 ms**.
* **Never retry a failed SET.** Never change wIndex and resend.
* **Never use** `libusb_reset_device`, `USBDEVFS_RESET`, `usbreset` or
  `uhubctl`. A reset does not clear firmware state, and a third-party SP 112SF
  backend reports that a bus reset wedges the device's USB bridge until a cold
  power cycle (https://github.com/diepeterpan/scanner-driver PROTOCOL.md).
* **Abort procedure.** If a SET returns `LIBUSB_ERROR_TIMEOUT` or
  `LIBUSB_ERROR_PIPE`:
  1. Stop all further steps.
  2. Wait 10 s.
  3. Send one `GET C1 A4 0000 0100 0001` with a 5 s timeout.
  4. If the GET answers, the firmware is alive. A STALL is a clean refusal:
     write down the frame and stop.
  5. If the GET also times out, switch the printer off, wait at least 10 s and
     switch it on. Repeat step 0, and check that the panel works again.
* **Success after any SET:**
  * libusb returns exactly `wLength`;
  * `GET A4` (1 byte) and `GET 09` (1024 bytes, `CODE=100001`) answer
    afterwards;
  * the panel still reacts to a key press.

### Step 0: read-only baseline (no SET)

* `lsusb -v -d 05ca:0448`: note `bMaxPacketSize0` and the printer interface's
  `bInterfaceNumber` and `bAlternateSetting` (expected 1 and 0).
* Repeat the GETs with **wIndex `0x0100`** (until now we used 1):
  * `C1 A4 0000 0100 0001`;
  * `C1 09 0000 0100 0400`;
  * `C1 D2 0000 0100 0400`;
  * every settings register: groups 1, 19, 28 and 32, including the hidden
    `0xA7`.

  Expected: the same replies as with wIndex 1.
* Write down every current value. Steps 4–7 write them back.
* Recovery: none needed. These are the GETs Windows sends.

### Step 1: capture Ricoh's own traffic (zero novel bytes; do this if at all possible)

* **Setup:**
  * a Windows 10/11 VM with USB passthrough of `05ca:0448`;
  * Ricoh's public downloads installed in the VM: the printer driver package
    (r74516xx) and Smart Organizing Monitor v1.03;
  * on the Linux host, usbmon and Wireshark on that bus. Re-read the device
    address after passthrough, because it re-enumerates.
* **Actions and expected frames:**

  | Action | Expected frame |
  |---|---|
  | Start the utility | `41 C2 0000 0100 0008 \| C2 00 00 00 00 01 00 01` |
  | Status tab polls | `C1 09 0000 0100 0400` and group-1 GETs with wLength `0400` |
  | Paper Size/Type dialog → OK with values unchanged | `41 A4 … 0008 \| A4 00 00 00 00 01 00 <size>`, then the same for `A5` |
  | Printer Configuration → System → Apply with values unchanged | the 8 SETs A6, BC, AB, AC, AD, BD, BE, AF in that order (frames in §1.1); no D2 |
  | Toggle Low Humidity ON → Apply, then OFF → Apply | `C1 D2 0000 0100 0400`, then the 8 SETs with BD = `01` (then `00`) |
  | Exit the utility | `41 C2 … \| C2 00 00 00 00 01 00 00` |

* **Also measure** the time from SETUP to the status stage for each SET. That
  is the real commit time, and it tells us how long the timeout needs to be.
* **Result:**
  * If the capture matches §1.1, the framing is settled. Steps 2–7 then just
    replay the captured bytes.
  * If it differs, the capture wins: update this note and the code.
* **Recovery:** none expected, since this is Ricoh's own path. If it wedges,
  power-cycle; that would point to something outside the framing.

### Step 2: first Linux SET, monitor attach and detach (no persistent setting, no engine)

```c
uint8_t on[]  = {0xC2,0,0,0,0,1,0,1}, off[] = {0xC2,0,0,0,0,1,0,0};
libusb_control_transfer(h, 0x41, 0xC2, 0x0000, 0x0100, on,  8, 10000); /* expect 8 */
/* GET A4 (1), GET 09 (1024) */
libusb_control_transfer(h, 0x41, 0xC2, 0x0000, 0x0100, off, 8, 10000); /* expect 8 */
/* GET A4, GET 09 */
```
* **Why this request first:**
  * It is the SET the firmware has received most often: one at the start of
    every Windows session.
  * It changes no stored setting and does not touch the engine.
  * Windows does not send D2 before it, so neither do we.
* **Expected:** both calls return 8 almost immediately, the GETs answer, and
  the panel is unaffected.
* **Interpretation:**
  * Success means the 7 + n framing is accepted. Together with the earlier
    hang, it shows that framing was the cause.
  * A timeout means stop everything, power-cycle and go back to step 1. Do
    not try the other framings.

### Step 3 (optional): built-in test page, which checks the payload offset

`41 A2 0000 0100 0008 | A2 00 00 00 00 01 00 00`

* Precondition: status is not 100014 (the utility refuses then).
* **Expected:** the **Test Page** prints.
* **Interpretation:** this payload has `data[7] = 0` and `data[5] = 1`.
  * Test Page: the firmware reads the payload at offset 7, as the 7 + n model
    predicts.
  * Configuration Page: the firmware reads byte 5. Stop and reconsider.

  The Configuration Page (payload `01`) also prints the current settings,
  which gives a read-back channel that does not depend on GETs.
* **Recovery:** as in §3.1. A print action engages the engine, but Gurich
  issues exactly this command routinely.

### Step 4: Paper Size/Type write-back with values unchanged (Windows group 1 SET: A4 then A5)

```
41 A4 0000 0100 0008 | A4 00 00 00 00 01 00 <cur size>
41 A5 0000 0100 0008 | A5 00 00 00 00 01 00 <cur type>
```
* **Expected:** both return 8. `GET A4` and `GET A5` still return the old
  values. Nothing is engine-affecting.
* **Recovery:** as in §3.1. Since the values are unchanged, nothing needs
  restoring.

### Step 5: a real change, paper type (non-engine, easy to revert)

* Write `A4 <cur>`, then `A5 0C` (Recycled), assuming it is currently Plain
  (00).
* **Expected:** `GET A5` returns `0C`. That proves the payload byte is applied.
* Optionally power-cycle and read `A5` again to check that the value persists.
* Restore with `A4 <cur>`, `A5 <cur>`, and verify with GET.
* **Recovery:** as in §3.1. If the printer was power-cycled while the setting
  was wrong, restore it with the same two SETs once it is healthy again.

### Step 6: System group write-back with values unchanged (Windows Apply, no D2)

* Send the 8 SETs back to back, in the order A6, BC, AB, AC, AD, BD, BE, AF,
  with the values read in step 0. The frames are in §1.1. Registration bytes
  2–3 go back exactly as read.
* `0xAF` (Fixed USB Port) is written with its current value. Windows does the
  same on every Apply. **Do not change it:** that alters the USB identity.
* **Expected:** each SET returns `wLength`, and every GET afterwards matches
  step 0.
* **Recovery:** as in §3.1. If a member fails, do not send the remaining
  members. Windows aborts the group the same way (error 4).

### Step 7: Low Humidity ON, then OFF (the original goal; engine-affecting, so last)

1. Send `C1 D2 0000 0100 0400`. If byte 0 is 0, or the GET fails, sleep
   1000 ms (as `0x40b990` does).
2. Send the 8 System SETs with `BD = 01`:
   `41 BD 0000 0100 0008 | BD 00 00 00 00 01 00 01`.
3. **Expected:** `GET BD` returns `01`. The configuration page (step 3 with
   payload `01`) shows Low Humidity On.
4. Restore with D2, then the 8 SETs with `BD = 00`, and verify.
5. **Recovery:** as in §3.1. After a power cycle, check `GET BD`, and restore
   OFF once the device is healthy.

---

## 4. Changes for the Linux implementation

1. **`proto_set` framing** (`src/proto.c`). Replace the `[00 00][len][payload]`
   frame with the usbprint frame. Drop the `RICOH_SET_FRAMING=raw` option and
   the old 4-byte prefix: one is predicted to hang (H2) and the other did.
   ```c
   #define PROTO_SET_TIMEOUT_MS 10000
   unsigned char frame[7 + 256];
   if (length > sizeof(frame) - 7) return LIBUSB_ERROR_INVALID_PARAM;
   frame[0] = request;
   frame[1] = (unsigned char)(value >> 8);   /* usbprint: wValue = in[1]<<8 | in[2] */
   frame[2] = (unsigned char)(value & 0xff);
   frame[3] = 0; frame[4] = 0;               /* utility's table wIndex (always 0), LE */
   frame[5] = (unsigned char)(length & 0xff);/* payload length, LE */
   frame[6] = (unsigned char)(length >> 8);
   if (length) memcpy(frame + 7, payload, length);
   rc = libusb_control_transfer(dev->handle, 0x41, request, value,
                                (uint16_t)((dev->iface << 8) | dev->alt),
                                frame, (uint16_t)(7 + length), PROTO_SET_TIMEOUT_MS);
   if (rc >= 0 && rc != 7 + length) rc = LIBUSB_ERROR_IO;
   ```
   `value` is the wire wValue. For 0xC5 slot `i` it is `proto_index_value(i) = i << 8`,
   which gives `frame[1..2] = [i][00]`, matching Windows.
2. **wIndex for vendor requests.** Use `(iface << 8) | alt`: `0x0100` on
   SU/SF, `0x0000` on the 0447. **Remove the STALL fallback for SETs** in
   `transfer()`: a SET must never be resent with a different wIndex. For
   GETs, a fallback chain of 0x0100, then iface (1), then 0 may stay, since
   GETs are read-only. Keep `RICOH_WINDEX` as a debug override for GETs only.
3. **Timeouts.**
   * SET: 10 s. Windows 19041+ cancels at 5 s; 10240 never cancels.
   * GET: 5 s, the Windows value.
   * A SET timeout is reported as "the printer may need a power cycle". No
     retry. The process sends nothing more to the device, and no reset of any
     kind is attempted.
4. **Write whole groups, as Windows does** (`settings_write`, `src/settings.c`).
   Send every writable member of the affected group, in the Windows order,
   with freshly read values plus the edits:

   | Group | Members in order |
   |---|---|
   | Paper (1) | A4, A5 (never D3) |
   | System (19) | A6, BC, AB, AC, AD, BD, BE, AF |
   | Printer (28) | B4, B5, B6 |
   | Copy (32) | A7, B2, A8, BA. `0xA7` is not exposed but must be read and written back unchanged |
   | Fax (40) | BF, C0. Leave B9/C5 out until tested |

   Abort the rest of a group on the first failure.
5. **D2 ready check** (`proto_wait_ready`): send it once, before a System
   group write in which BC, BD or BE changed. This is the condition the
   utility sets at `0x40a26b`, `0x40a32d` and `0x40a83a`. It already uses
   wLength 1024. It should also sleep 1 s when the GET fails, since Windows'
   zeroed buffer reads as "not ready".
6. **Monitor attach `0xC2`.** Once SETs are verified, the GUI should send
   `[01]` at start-up and `[00]` at exit, as the utility does (start
   `0x40fb61`/`0x40fb67`, exit `0x40f71e..0x40f904`). Never leave it set to
   `[01]` after the GUI exits. The CLI does not need it.
7. **First test setting.** The tool's first real write should not be 0xBD.
   Use the order of §3: `0xC2`, then `0xA2 [00]`, then `A4/A5` write-back,
   then an `A5` change, then System write-back, then `BD`. Keep
   `RICOH_ENABLE_WRITES=1` gating until steps 2–5 have passed on hardware.
   After that, enable per group (Paper and Printer first, System after step 7,
   Fax last).
8. **GET lengths. No change needed.** Exact lengths are verified on hardware.
   For Windows-identical behaviour in write sequences, use 1024 for D2 (done)
   and for the read-before-write. Never ask for fewer than 3 bytes there;
   Windows never can. The 1-byte ping can stay.
9. **Tests** (`tests/fakeusb.c`, `tests/run_tests.py`).
   * Make the fake device check the 7 + n frame: `data[0] == bRequest`,
     `data[1..2] == wValue` big-endian, `data[3..4] == 0`,
     `data[5..6] == wLength - 7 == register length`, and
     `wIndex == (iface << 8) | alt`.
   * Make it model the real failure: any other framing returns
     `LIBUSB_ERROR_TIMEOUT`, and every later control transfer times out
     ("wedged") until the state file is reset.
   * Add exact-frame tests for C2, A2, BB (wLength 7), BD, A6 (wLength 12)
     and C5 slot 3 (`wValue 0x0300`, wLength 68).
   * Add a test that a SET is never retried.
10. **Serialisation (hygiene, not a fix).** Hold an `flock` on a per-device
    lock file for the length of a group write, so that the GUI's poller (a
    separate tool process) cannot slip GETs between the members. Windows
    tolerates such GETs, so this is defence in depth only.

---

## 5. Corrections needed in `status-monitor-protocol.md`

| Section | Correction |
|---|---|
| §0.1 bullet 2 | The data stage is the full 7-byte header plus payload, wLength n + 7, wIndex 0x0100 on SU/SF. |
| §2.3 | For SETs, usbprint always sets `Information = 0`, so `BytesReturned` is 0 even on success. The utility ignores it (`0x419a95`). For GETs, usbprint refuses output buffers shorter than 3 bytes. |
| §2.4 | wIndex = `(ifnum << 8) \| alt` (**C**, no longer "?"). wLength = n + 7. Data = the whole buffer. Paper type Thick is `41 A5 0000 0100 0008 \| A5 00 00 00 00 01 00 07`. |
| §2.4.1 | Replace the SET rows with the frames in §1.1. The GET rows should use wIndex 0x0100. |
| §3.1 | "wLength is the exact reply length for GETs" describes the table, not the wire. Windows asks for 1024. |
| §9.2 | `0xBB` on the wire is wLength 7, data `BB 00 00 00 00 00 00`. |
| §11.3 | Windows 19041+ waits 5 s per vendor request and then cancels; 10240 waits forever. Use 5 s for GETs and 10 s for SETs. |
| §12 | Items 1, 3 and 4 are answered statically. Item 1 still needs the hardware confirmation of §3. |
| §3.2 | `0x08` is sent by `rxeg2lmon.dll` EndDocPort when a job is cancelled (reply discarded). |

---

## 6. Evidence index

* **RXEG_STMON.exe** (English x86 build, Smart Organizing Monitor v1.03):
  * `0x419820` req_transfer_one;
  * `0x41bb50` usb_vendor_ctrl_ioctl;
  * `0x419df0` flag_execute;
  * `0x4022d0` io_worker_thread (`0x402482` n1024, `0x402538`);
  * `0x40b990` get_D2_ready_wait (`0x40b9df`, `0x40b9f1`);
  * `0x41a480` dev_vendor_request;
  * transport kind forced to 0 at `0x41387f` / `0x413882`;
  * `0xC2` at start-up: `0x40fb61` / `0x40fb67`.
* **usbprint.sys** 10.0.10240, 10.0.19041 and 10.0.26100 (from the Microsoft
  symbol server, each with Microsoft's public symbols):
  * SET handler: 19041 `0x1c00052e8`, 10240 `0x1c0003a18`, 26100 inlined at
    `0x1c0004bec..0x1c0004cbf`;
  * GET handler: 19041 `0x1c0005424`.
* **usbccgp.sys 10.0.19041**: `DispatchPdoUrb` passes function 0x18 to the parent.
* **Microsoft docs** (the input buffer table only; says nothing about
  stripping):
  * https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/usbprint/ni-usbprint-ioctl_usbprint_vendor_set_command
  * https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/usb/ns-usb-_urb_control_vendor_or_class_request
    (URB layout)
* **ReactOS** (constants and pass-through behaviour):
  * https://raw.githubusercontent.com/reactos/reactos/master/sdk/include/psdk/usb.h
  * https://raw.githubusercontent.com/reactos/reactos/master/drivers/usb/usbport/urb.c
  * https://raw.githubusercontent.com/reactos/reactos/master/drivers/usb/usbccgp/pdo.c
* **Gurich**: `src/prntother.c:111-115` in the Gurich driver; initial
  commit https://raw.githubusercontent.com/ghagl/Gurich/0c94fbef3e/src/prntother.c;
  blog https://ghaglund.se/blog/gurich.
* **Ricoh SP 150 VOP**: https://github.com/xoss/ricoh-sp150-lhpl (`sp150ctl.c`
  header, `vop()`, `drain_pending()`).
* **Canon usbprint decompile**: https://github.com/Jesssullivan/canon-megatank-reset
  (`servicemode_transport.py`).
* **SP 112SF bus-reset warning**: https://github.com/diepeterpan/scanner-driver
  (PROTOCOL.md).
* **Linux usblp wIndex convention**:
  https://raw.githubusercontent.com/torvalds/linux/master/drivers/usb/class/usblp.c
  (`usblp_ctrl_msg`).
* **Hardware log**: `re/notes/hardware-validation.md`.

## 7. Still open

* A capture of a real settings SET on an SU/SF (step 1). No public capture
  exists.
* usbprint behaviour on XP and Windows 7. Strongly expected to be identical
  (same HP-derived function), but not checked.
* What `0xC2` does in the firmware. It is sent by every Windows session; we
  do not know its effect.
* The meaning of the two-LED panel pattern.
