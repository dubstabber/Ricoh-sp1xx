# Setting up a print server

This guide turns an always-on Linux machine with the printer on USB into a
print and scan server for your home network. Afterwards every phone, tablet
and computer on the network can print and scan without a cable, with all of
the driver's options.

```mermaid
flowchart LR
  A["Android app"] -- "print stream (IPP)<br>scans (saned)<br>live status" --> S
  L["Linux computers"] -- "print stream (IPP)<br>scans (saned)" --> S
  O["Other devices"] -- "documents (driverless IPP)" --> S
  S["Server<br>CUPS + saned +<br>ricoh-sp1xx-server"] -- USB --> P["Ricoh SP 1xx"]
```

The Android app and Linux computers with this driver render each job
themselves, with every Ricoh option, and send the finished printer stream to
the server, which passes it to the printer unchanged. Other devices send
documents, which the server renders with its own default settings.

[README.md](README.md#print-server) describes each part in more detail;
this guide covers the setup from start to finish.

## What you need

* **A Linux machine that stays on**: a Raspberry Pi or another small
  board, an old laptop, a mini PC, or a PinePhone with postmarketOS on a
  USB-C dock. A slow machine is enough: jobs from the Android app and from
  Linux computers arrive already rendered.
* **The printer on USB** to that machine: SP 110, 111 or 112 (the SU and SF
  models also scan).
* **A home network** that the server and your devices share, by Wi-Fi or
  Ethernet.
* **Administrator rights** on the server (`sudo` or `doas`).

## 1. Prepare the server

Install the build tools, CUPS and the scanner server. Pick your system:

```sh
# Fedora
sudo dnf install gcc make cups cups-devel jbigkit-devel libusb1-devel \
     gettext python3 sane-backends-daemon

# Debian, Ubuntu, Raspberry Pi OS
sudo apt install build-essential cups libcups2-dev libjbig-dev \
     libusb-1.0-0-dev gettext python3 sane-utils

# Arch Linux
sudo pacman -S --needed base-devel cups libusb jbigkit python sane
sudo systemctl enable --now cups.service

# postmarketOS, Alpine
doas apk add build-base cups cups-dev libusb-dev pkgconf gettext python3 \
     sane-saned sane-backend-ricoh2 sane-udev sane-utils
doas adduser root lpadmin
```

On postmarketOS and Alpine, CUPS lets only the `lpadmin` group change
printers, and root is not in it: the last line fixes that. jbigkit is not
packaged there, so `install.sh` downloads its source (checksum-verified)
and builds it in.

Optional:

* `avahi` (`avahi-daemon` on Debian) lets computers find the printer by
  themselves. The Android app and ricoh-monitor connect by address, so they
  work without it.
* `cups-filters` is needed only to print documents on the server itself,
  or from devices without this driver (see [Other devices](#other-devices)).

Get the driver onto the server:

```sh
git clone https://github.com/dubstabber/Ricoh-sp1xx.git ricoh-sp1xx
cd ricoh-sp1xx
```

Without git on the server, copy it from another computer. Run this in the
driver's folder there:

```sh
tar -cf - --exclude=./.git --exclude=./build --exclude=./android . |
    ssh user@SERVER 'mkdir -p ricoh-sp1xx && tar -C ricoh-sp1xx -xf -'
```

## 2. Install the driver

Connect the printer to the server, switch it on, and run:

```sh
./install.sh
```

The script builds and installs the driver, then sets up a CUPS queue for
each Ricoh SP 1xx printer it finds. Check that the queue is there:

```sh
lpstat -v
# device for RICOH_SP_112SU_DDST: ricohsp://RICOH/SP%20112SU?serial=…
ricoh-sp1xx status
```

If `install.sh` says that no queue was found, add one by hand as shown in
[README.md](README.md#installing).

## 3. Share the printer and the scanner

```sh
./server-setup.sh
```

This does the following:

* **Printing:** shares the Ricoh queues on the local network (IPP, port
  631). CUPS answers only the local network. A failed job is dropped
  instead of stopping the queue, because nobody at the server is there to
  resume it.
* **Scanning:** sets up saned, SANE's network scanner server, for the
  networks of this machine.
* **Live status:** sets up `ricoh-sp1xx-server` (port 6631). It gives the
  Android app and ricoh-monitor the printer's status, toner, counters, job
  log and settings at any time.
* **Firewall:** opens these ports for Wi-Fi and Ethernet only, never for a
  phone's mobile network. It adds a file in `/etc/nftables.d` on
  postmarketOS and Alpine, and a `ricoh-sp1xx` service on firewalld. With
  another firewall, such as ufw, it lists the ports for you to open (see
  [Ports](#ports)).
* **Start at boot:** CUPS, saned and the status service.

At the end it prints the server's address and the printer's IPP URL. Write
down the address: the devices need it in step 6.

Useful options:

| Option | What it does |
|---|---|
| `--allow 192.168.1.0/24` | Serve this network instead of the detected ones (repeatable: list every network to serve) |
| `--no-scan` | Share the printer only |
| `--no-status` | No live status service |
| `--pin` | Set the PIN for changes from other devices (run it alone) |
| `--undo` | Stop sharing (see [Day to day](#day-to-day)) |

### Set a PIN

Without a PIN, the live status is read-only. With one, the Android app and
ricoh-monitor can also change the printer's settings and print its test and
configuration pages, after asking for the PIN:

```sh
./server-setup.sh --pin
```

It asks for the PIN twice and stores only a hash of it
(`/etc/ricoh-sp1xx/server.conf`). After five wrong PINs, that device is
locked out for 5 minutes.

## 4. Keep the server reachable

* **A fixed address.** Reserve the server's IP address in your router's
  DHCP settings (often called "static lease" or "address reservation").
  Devices connect by address, and they lose the printer when it changes.
* **No sleep.** A sleeping machine is off the network. On a laptop, set the
  lid to do nothing and turn off automatic suspend.
* **A steady connection.** Ethernet is more dependable than Wi-Fi with
  power saving.

### A phone as the server (PinePhone, postmarketOS, sxmo)

* **Suspend.** sxmo suspends the phone when it is idle. To stop that, either
  create `~/.cache/sxmo/sxmo.nosuspend`, which keeps it awake always, or
  block suspend only while the printer is plugged in.

  For the second way, copy sxmo's `sxmo_hook_block_suspend.sh` (from
  `/usr/share/sxmo/default_hooks/`) to `~/.config/sxmo/hooks/`. Add this
  check before the wait loop:

  ```sh
  ricoh_printer_attached() {
  	grep -qsx 05ca /sys/bus/usb/devices/*/idVendor
  }
  ```

  Then add `wait_item ricoh_printer_attached` inside the loop.
* **The USB-C dock.** After the dock or the printer disconnects, the
  PinePhone's USB-C port can come back up as a USB *device* instead of a
  *host*, and then it sees no printer. `lsusb` lists no `05ca:` device, and
  `cat /sys/class/typec/port0/data_role` shows `[device]`. Writing `host` to
  that file can time out. Restarting the phone with the dock connected
  fixes it.
* **The dock's Ethernet** is more dependable than Wi-Fi, if a cable reaches.

## 5. Check from another computer

Replace `SERVER` with the server's address:

```sh
lpstat -h SERVER:631 -p                       # the shared queue: "is idle"
curl http://SERVER:6631/api/v1/hello          # the live status service
SANE_NET_HOSTS=SERVER scanimage -L            # the scanner: net:SERVER:ricoh2:…
```

If one of them fails, see [Troubleshooting](#troubleshooting).

## 6. Connect the devices

### Android

1. Install the app (see [README.md](README.md#android-app)).
2. Tap **Print server…** and enter the server's address, for example
   `192.168.88.7`. The app finds the shared queue there.
3. **Print** and **Scan** now go through the server whenever no printer is
   plugged into the device. The app renders the job with all of its
   settings, including Scanned text.
4. With the live status service, the screen shows the printer as it does
   over USB: status, toner, paper, counters and job log. **Printer
   settings…** asks for the server's PIN once, and can remember it.
5. Other apps' Print menus list the server as "Ricoh SP 112SU (print
   server)".

### Linux

Install the driver on the computer too (`./install.sh`). The computer
renders the jobs, so it needs the driver, not the server.

* **With ricoh-monitor:** click **Print server…**, enter the server's
  address and click **Connect**. This adds the printer "Ricoh SP 112SU on
  SERVER (print server)" to the computer's CUPS.

  Every application (PDF readers, Firefox, office programs and text
  editors) then prints to it with all of the Ricoh options. The monitor
  shows its live status, job log and settings, and the Scan tab lists the
  server's scanner. **Remove** takes the printer away again.
* **Without ricoh-monitor:** add the queue yourself. Use the PPD of the
  server's model (`lpinfo -m | grep ricoh-sp1xx`), and the queue name from
  step 3. Put an IPv6 address in brackets.

  ```sh
  sudo lpadmin -p Ricoh_SP_112SU_on_SERVER -E \
       -v ricohnet://SERVER:631/printers/RICOH_SP_112SU_DDST \
       -m lsb/usr/ricoh-sp1xx/Ricoh-SP_112SU.ppd -o printer-is-shared=false
  ```

  `ricohnet` sends the finished stream as is. Cancelling the job on the
  computer cancels it on the server.

### Other devices

Print dialogs may also show a printer named like "RICOH_SP_112SU_DDST @
SERVER". That is the server's queue, found by itself (driverless IPP). Its
jobs reach the server as documents and are rendered there with the server
queue's defaults (this needs `cups-filters` on the server). Only the
"(print server)" printer and the Android app offer the Ricoh options.

To change what those jobs get, set the defaults on the server:

```sh
sudo lpadmin -p RICOH_SP_112SU_DDST -o RicohTonerSave=True -o RicohScanText=Darker
lpoptions -p RICOH_SP_112SU_DDST -l      # all options and their values
```

Ready-made printer streams (from `ddst-encode`) go through as is:
`lp -h SERVER -d RICOH_SP_112SU_DDST -o raw job.prn`.

### Scanning from Linux

* **ricoh-monitor:** the Scan tab lists the server's scanner by itself
  once the print server is added.
* **Other scanning programs** (Simple Scan, XSane, scanimage): add the
  server's address on its own line to `/etc/sane.d/net.conf`.

The server refuses to start a scan while it prints: SANE's `ricoh2` backend
resets the printer's USB connection when a scan starts.

## Day to day

* **Update the driver.** Run `git pull && ./install.sh && ./server-setup.sh`
  on the server. Running `server-setup.sh` again keeps the PIN and restarts
  the status service with the new version.

  Remember that Linux computers render their own jobs: they need
  `./install.sh` too to get new printing options. The Android app gets them
  with its own update.
* **Pause and resume printing:** `cupsdisable QUEUE` and `cupsenable QUEUE`
  on the server. Paused queues keep their jobs. These and `lpadmin` need
  root, or membership in CUPS's admin group (`lpadmin` on Debian and
  Alpine, `wheel` on Fedora).
* **See the jobs:** `lpstat -o` (waiting) and `lpstat -W completed -o`
  (done) on the server, or the job log in the app and in ricoh-monitor.
* **Change the PIN:** `./server-setup.sh --pin`.
* **Stop sharing:** `./server-setup.sh --undo`.
  * Stops sharing the queues, the scanner and the status service, and
    closes the firewall ports.
  * Keeps the driver, the queues, and the status service's configuration
    and PIN for a later setup.
  * `--no-scan` instead stops sharing only the scanner.

## Troubleshooting

| Problem | Cause and fix |
|---|---|
| `lpadmin: Forbidden` from `install.sh` or `server-setup.sh` | Root is not in CUPS's admin group (postmarketOS, Alpine). Run `doas adduser root lpadmin`, then run the script again. |
| No queue after `install.sh` | The printer was off or not detected. On the server, `lsusb` must list a `05ca:` device. On a PinePhone dock, see [A phone as the server](#a-phone-as-the-server-pinephone-postmarketos-sxmo). Then run `./install.sh` again. |
| Devices cannot reach the server | Check that it is awake, still at its address (`ip addr` on the server) and on the same network. Check the firewall: `nft list ruleset \| grep ricoh` or `firewall-cmd --list-services`. |
| Jobs wait and nothing prints | The server's queue is paused: `lpstat -p` says "disabled". Resume it with `cupsenable QUEUE`. Also check the printer for paper and errors (`ricoh-sp1xx status`). |
| The app shows no live status | Check the service: `rc-service ricoh-sp1xx-server status` (OpenRC) or `systemctl status ricoh-sp1xx-server`. Then `curl http://SERVER:6631/api/v1/hello` from the device's network. If the device is on another subnet, list every network to serve: `./server-setup.sh --allow 192.168.1.0/24 --allow 192.168.2.0/24`. |
| Settings cannot be changed from the app | No PIN is set (`./server-setup.sh --pin`), or the device is locked out for 5 minutes after wrong PINs. Changes are also refused while the printer prints or scans. |
| `scanimage -L` does not list the server's scanner | On the server, `scanimage -L` must find `ricoh2:…` (Alpine needs `sane-backend-ricoh2`). Check that the client's network is in `/etc/sane.d/saned.conf`. On the client, the server's address must be in `/etc/sane.d/net.conf`, or in `SANE_NET_HOSTS`. |
| Printed pages lack the Ricoh options | The job went to the driverless "… @ SERVER" printer. Print to the "(print server)" printer instead, or set the defaults on the server. |
| Printing stops when the phone is idle | It suspended: see [A phone as the server](#a-phone-as-the-server-pinephone-postmarketos-sxmo). |

## Security

* Everything stays on the local network. CUPS answers only local addresses,
  and the firewall rules open Wi-Fi and Ethernet only. **Never forward
  these ports in your router.**
* Jobs, scans and the PIN travel unencrypted on the local network, like
  most home printers. Anyone on your Wi-Fi can print and scan, and read
  the printer's status. Changing settings or printing its own pages needs
  the PIN.

## Ports

| Port | Service | Used by |
|---|---|---|
| 631/tcp | CUPS (IPP) | Printing from every device |
| 5353/udp | mDNS (Avahi) | Finding the printer by itself |
| 6566/tcp, 10000–10100/tcp | saned | Scanning |
| 6631/tcp | ricoh-sp1xx-server | Live status and settings (Android app, ricoh-monitor) |
