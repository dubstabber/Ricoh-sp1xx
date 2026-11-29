"""Stand-in for SANE's scanimage in the GUI tests (behaves like ricoh2).

Environment: FAKESCAN_LOG (append the arguments), FAKESCAN_DELAY (seconds
per band of rows), FAKESCAN_ERROR=busy (fail like a busy scanner),
FAKESCAN_DEVICES=2 (a second scanner at 001:009), FAKESCAN_DEVICES=net
(the scanner only through saned on another machine, whose libusb name has
the printer's bus and address), SANE_NET_HOSTS (each host's scanner
through saned is listed too; logged with the arguments), FAKESCAN_F_DELAY and
FAKESCAN_A_DELAY (seconds before answering -f / -A), FAKESCAN_RICOH2=1 (an
A4 page at 300 dpi as ricoh2 sends it: its unfilled first read buffer, 61200
bytes of zeros with a few stray bytes, then the image).
"""
import os
import re
import signal
import sys
import time

DEVICE = "ricoh2:libusb:001:005"
WIDTH, ROWS = 85, 117  # 85 x 117 delivered; the header claims 4 more rows

args = sys.argv[1:]
NET_HOSTS = os.environ.get("SANE_NET_HOSTS")
if os.environ.get("FAKESCAN_LOG"):
    with open(os.environ["FAKESCAN_LOG"], "a") as f:
        f.write(" ".join(args) + ("" if NET_HOSTS is None else
                                  "  SANE_NET_HOSTS=" + NET_HOSTS) + "\n")

if "-f" in args:
    time.sleep(float(os.environ.get("FAKESCAN_F_DELAY", "0")))
    devices = [DEVICE]
    if os.environ.get("FAKESCAN_DEVICES") == "2":
        devices.append("ricoh2:libusb:001:009")
    elif os.environ.get("FAKESCAN_DEVICES") == "net":
        devices = ["net:192.168.88.7:" + DEVICE]
    devices += ["net:%s:%s" % (h, DEVICE)
                for h in re.findall(r"\[[^\]]*\]|[^:]+", NET_HOSTS or "")]
    for dev in devices:
        fmt = args[args.index("-f") + 1]
        for k, v in (("%d", dev), ("%v", "Ricoh"),
                     ("%m", "Aficio SP-111SU/SP-112SU"),
                     ("%t", "flatbed scanner"), ("%n", "\n")):
            fmt = fmt.replace(k, v)
        sys.stdout.write(fmt)
    sys.exit(0)

if "-A" in args:
    time.sleep(float(os.environ.get("FAKESCAN_A_DELAY", "0")))
    print("\nAll options specific to device `%s':" % args[args.index("-d") + 1])
    print("    --mode Color|Gray [Color]\n"
          "        Selects the scan mode (e.g., lineart, monochrome, or color).\n"
          "    --resolution 300|600dpi [300]\n"
          "        Sets the resolution of the scanned image.\n")
    sys.exit(0)

if os.environ.get("FAKESCAN_ERROR") == "busy":
    sys.stderr.write("scanimage: open of device %s failed: Device busy\n"
                     % DEVICE)
    sys.exit(1)

RICOH2 = os.environ.get("FAKESCAN_RICOH2") == "1"
if RICOH2:
    WIDTH, ROWS = 2550, 3504
canceled = False


def on_term(_sig, _frame):
    global canceled
    canceled = True


signal.signal(signal.SIGTERM, on_term)
color = "--mode" in args and args[args.index("--mode") + 1] == "Color"
delay = float(os.environ.get("FAKESCAN_DELAY", "0"))
out = sys.stdout.buffer
out.write(b"P6\n" if color else b"P5\n")
out.write(b"# SANE data follows\n%d %d\n255\n" % (WIDTH, ROWS + 4))
bpp = 3 if color else 1
band = 61200 // (WIDTH * bpp) if RICOH2 else 0  # rows of ricoh2's first read
base = bytes((x * 3) % 256 for x in range(WIDTH))
for y in range(ROWS):
    if canceled:
        sys.stderr.write("scanimage: sane_read: Operation was cancelled\n")
        sys.exit(1)
    if y < band:
        row = bytearray(WIDTH * bpp)
        if y == 0:
            row[536:539] = b"\x21\xfa\x01"  # allocator leftovers
        out.write(row)
        continue
    # (x * 3 + image row) % 256; the image starts after ricoh2's band
    k = (y - band) % 256
    row = base.translate(bytes((i + k) % 256 for i in range(256)))
    out.write(bytes(b for v in row for b in (v, v, v)) if color else row)
    if y % 13 == 0:
        sys.stderr.write("Progress: %3.1f%%\r" % (100.0 * y / ROWS))
        sys.stderr.flush()
        time.sleep(delay)
out.flush()
sys.stderr.write("Progress: 100.0%\r")
