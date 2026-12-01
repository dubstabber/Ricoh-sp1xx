#!/bin/sh
# Build and install the Ricoh SP 110/111/112 driver, then set up queues.
#
#   ./install.sh               build, install, migrate existing Ricoh queues
#   ./install.sh --keep-usb    keep the usb:// backend on migrated queues
#   ./install.sh --no-migrate  install files only
set -eu

KEEP_USB=0
MIGRATE=1
for arg in "$@"; do
  case "$arg" in
    --keep-usb) KEEP_USB=1 ;;
    --no-migrate) MIGRATE=0 ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

cd "$(dirname "$0")"
# lpinfo/lpadmin live in /usr/sbin on Debian/openSUSE.
PATH="$PATH:/usr/sbin:/sbin"; export PATH
SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1; then SUDO="sudo"; else SUDO="doas"; fi
fi

PPDDIR=/usr/share/ppd/ricoh-sp1xx
# The test suite (tests/run_tests.py, class Install) sets
# RICOH_SP1XX_TEST_PPDDIR: only the queue migration runs, with fake CUPS
# tools and the PPDs in that directory.
if [ -n "${RICOH_SP1XX_TEST_PPDDIR:-}" ]; then
  PPDDIR=$RICOH_SP1XX_TEST_PPDDIR
else
  # Distributions that package jbigkit get it from the package manager; on
  # the others (Alpine, postmarketOS) its source is downloaded and built in.
  JBIG_DIR=""
  BUNDLE_JBIG=0
  if [ ! -e /usr/include/jbig.h ] && ! command -v dnf >/dev/null 2>&1 &&
     ! command -v apt-get >/dev/null 2>&1; then
    BUNDLE_JBIG=1
  fi

  missing=""
  command -v cups-config >/dev/null 2>&1 || missing="$missing cups-devel"
  command -v msgfmt >/dev/null 2>&1 || missing="$missing gettext"
  pkg-config --exists libusb-1.0 2>/dev/null || missing="$missing libusb1-devel"
  [ -e /usr/include/jbig.h ] || [ "$BUNDLE_JBIG" -eq 1 ] || missing="$missing jbigkit-devel"
  if [ -n "$missing" ]; then
    echo "Missing build dependencies:$missing"
    if command -v dnf >/dev/null 2>&1; then
      echo "Install with: sudo dnf install gcc make$missing"
    elif command -v apt-get >/dev/null 2>&1; then
      echo "Install with: sudo apt-get install build-essential libcups2-dev libusb-1.0-0-dev libjbig-dev gettext"
    elif command -v apk >/dev/null 2>&1; then
      echo "Install with: doas apk add build-base cups cups-dev libusb-dev pkgconf python3 gettext"
    elif command -v pacman >/dev/null 2>&1; then
      echo "Install with: sudo pacman -S --needed base-devel cups libusb jbigkit"
    fi
    exit 1
  fi
  if [ "$BUNDLE_JBIG" -eq 1 ]; then
    echo "jbigkit is not installed: building it from source."
    JBIG_DIR=$(tools/fetch-jbigkit.sh)
  fi

  make ${JBIG_DIR:+JBIG_DIR="$JBIG_DIR"}
  $SUDO make install ${JBIG_DIR:+JBIG_DIR="$JBIG_DIR"}
  if command -v udevadm >/dev/null 2>&1; then
    $SUDO udevadm control --reload-rules || true
    $SUDO udevadm trigger --subsystem-match=usb --attr-match=idVendor=05ca || true
  fi
  if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    $SUDO systemctl try-restart cups.service || true
  elif command -v rc-service >/dev/null 2>&1; then
    $SUDO rc-service --ifstarted cupsd restart || true # OpenRC (Alpine, postmarketOS)
  fi
fi

[ "$MIGRATE" -eq 1 ] || exit 0

# After a restart the scheduler takes a moment to accept requests (OpenRC
# returns at once), and lpstat would find no queues.
i=0
while [ $i -lt 15 ] && ! LC_ALL=C LC_MESSAGES=C LANG=C lpstat -r 2>/dev/null | grep -q 'is running'; do
  sleep 1; i=$((i + 1))
done
# CUPS lets only its SystemGroup change printers; Alpine and postmarketOS
# ("SystemGroup lpadmin") leave root out of it.
if ! err=$($SUDO env LC_ALL=C cupsctl 2>&1 >/dev/null); then
  case "$err" in
    *Forbidden*)
      echo "CUPS does not let root change printers: root is not in CUPS's"
      echo "SystemGroup (/etc/cups/cups-files.conf). Add it, on Alpine and"
      echo "postmarketOS with: doas adduser root lpadmin"
      echo "then run ./install.sh again."
      exit 1 ;;
  esac
fi

echo
echo "Looking for Ricoh SP 1xx queues..."
# lpstat output is localised: parse it in the C locale.
LC_ALL=C LC_MESSAGES=C LANG=C lpstat -v 2>/dev/null | while read -r _ _ queue uri; do
  queue=${queue%:}
  serial=""
  case "$uri" in
    ricohnet://*)
      # A print server's queue (ricoh-monitor's Print server..., or lpadmin
      # as in README.md). Its URI names the server's queue, not the model,
      # and stays as it is: the model is the one of the queue's PPD,
      # printer-make-and-model='Ricoh SP 112SU DDST, ricoh-sp1xx 1.0.0'.
      mm=$(lpoptions -p "$queue" 2>/dev/null | sed -n \
           -e "s/.*printer-make-and-model='\([^']*\)'.*/\1/p" \
           -e "s/.*printer-make-and-model=\([^' ][^ ]*\).*/\1/p")
      model=$(printf ' %s ' "${mm%%,*}" | tr 'a-z' 'A-Z' |
              sed -n 's/.*[^A-Z0-9]SP[ _-]\{0,1\}\(11[012][A-Z]*\)[^A-Z0-9].*/SP \1/p') ;;
    *RICOH*SP%2011*|*ricohsp://*)
      model=$(printf '%s' "$uri" | sed -n 's|.*/\(SP%20[0-9]*[A-Z]*\).*|\1|p' | sed 's/%20/ /')
      serial=$(printf '%s' "$uri" | sed -n 's|.*serial=\([^&]*\).*|\1|p') ;;
    *) continue ;;
  esac
  [ -n "$model" ] || model="SP 112"
  ppd="$PPDDIR/Ricoh-$(printf '%s' "$model" | tr ' ' '_').ppd"
  [ -f "$ppd" ] || ppd="$PPDDIR/Ricoh-SP_112.ppd"
  if [ "$KEEP_USB" -eq 1 ] || [ -z "$serial" ]; then
    newuri="$uri"
  else
    newuri="ricohsp://RICOH/$(printf '%s' "$model" | sed 's/ /%20/g')?serial=$serial"
  fi
  # The CUPS model name of the PPD just installed (cups-driverd lists
  # /usr/share/ppd as lsb/usr/...): installing by model name keeps the
  # queue's saved option defaults. Exact match only, never a stale copy.
  want="lsb/usr/ricoh-sp1xx/${ppd##*/}"
  ppdname=$(lpinfo -m 2>/dev/null | awk -v f="$want" '$1 == f { print $1; exit }')
  wasdisabled=0
  LC_ALL=C LC_MESSAGES=C LANG=C lpstat -p "$queue" 2>/dev/null | grep -q ' disabled' && wasdisabled=1
  echo "  $queue: $uri"
  if [ "$newuri" != "$uri" ]; then
    echo "    -> $newuri"
    $SUDO lpadmin -p "$queue" -v "$newuri"
  fi
  if [ -n "$ppdname" ]; then
    echo "    -> $ppdname"
    # -m alone keeps the queue's defaults. But lpadmin re-uploads the
    # queue's current PPD instead (ignoring the model) when that PPD's
    # *DefaultImageableArea/PaperDimension disagree with *DefaultPageSize,
    # a state copy_model itself leaves behind for non-A4 defaults. Of two
    # calls, one always installs the model and the other only normalises
    # the page-size lines; both keep the defaults.
    $SUDO lpadmin -p "$queue" -m "$ppdname"
    $SUDO lpadmin -p "$queue" -m "$ppdname"
  else
    echo "    -> $ppd"
    echo "    warning: CUPS does not list $want yet; the queue's option"
    echo "    defaults are reset to the PPD's (re-run after restarting CUPS)."
    $SUDO lpadmin -p "$queue" -P "$ppd"
  fi
  if [ "$wasdisabled" -eq 1 ]; then
    echo "    (queue is paused; resume it with: cupsenable $queue)"
  fi
done

if ! LC_ALL=C LC_MESSAGES=C LANG=C lpstat -v 2>/dev/null | grep -q -i -E 'RICOH.*SP%2011|ricohsp://|ricohnet://'; then
  echo "No existing queue found. Connect the printer and run:"
  echo "  lpinfo -v | grep ricohsp"
  echo "  sudo lpadmin -p Ricoh_SP_112SU -E -v 'ricohsp://...' -P $PPDDIR/Ricoh-SP_112SU.ppd"
fi
echo
echo "Done. Start the utility with: ricoh-monitor"
