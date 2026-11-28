#!/bin/sh
# Share the Ricoh SP 1xx printers, and the SU/SF flatbed scanner, with the
# local network. Run it on the machine the printer is plugged into, after
# install.sh. Other computers and phones then print over IPP (CUPS) and scan
# through saned (SANE's network scanner server).
#
#   ./server-setup.sh              share with this machine's local networks
#   ./server-setup.sh --allow NET  networks saned serves (e.g. 192.168.88.0/24)
#                                  instead of the detected ones; repeatable
#   ./server-setup.sh --no-scan    share the printers only
#   ./server-setup.sh --undo       stop sharing
#
# CUPS serves its local networks only (@LOCAL). With nftables (postmarketOS,
# Alpine) the firewall rules added here accept Wi-Fi and Ethernet only, never
# the cellular modem; with firewalld they go into the default zone.
set -eu

case " $* " in
  *" -h "*|*" --help "*) sed -n '2,15p' "$0"; exit 0 ;;
esac
if [ "$(id -u)" -ne 0 ]; then # through sh: works without the exec bit or ./
  if command -v sudo >/dev/null 2>&1; then exec sudo sh "$0" "$@"; fi
  exec doas sh "$0" "$@"
fi

ALLOW=""
SCAN=1
UNDO=0
while [ $# -gt 0 ]; do
  case "$1" in
    --allow) [ $# -ge 2 ] || { echo "--allow needs a network" >&2; exit 2; }
             ALLOW="$ALLOW $2"; shift ;;
    --allow=*) ALLOW="$ALLOW ${1#--allow=}" ;;
    --no-scan) SCAN=0 ;;
    --undo) UNDO=1 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
for net in $ALLOW; do
  printf '%s' "$net" | grep -Eq '^[0-9A-Za-z.:/_-]+$' ||
    { echo "not a network or host name: $net" >&2; exit 2; }
done

PATH="$PATH:/usr/sbin:/sbin"; export PATH
NFT_FILE=/etc/nftables.d/50_ricoh_sp1xx.nft
FWD_SERVICE=ricoh-sp1xx # a firewalld service of our own: undo touches nothing else
FWD_FILE=/etc/firewalld/services/$FWD_SERVICE.xml
SANED_CONF=/etc/sane.d/saned.conf
MARK_BEGIN="# >>> ricoh-sp1xx (server-setup.sh)"
MARK_END="# <<< ricoh-sp1xx"
DATA_PORTS="10000-10100" # saned's scan data connections
# Interfaces that are never "the local network".
NOT_LAN='^(lo|wwan|rmnet|ccmni|docker|veth|virbr|br-|tun|tap|wg|ppp)'

have() { command -v "$1" >/dev/null 2>&1; }
is_systemd() { have systemctl && [ -d /run/systemd/system ]; }
is_openrc() { have rc-service && have rc-update && ! is_systemd; }

# Start a service now and at boot: enable_service systemd-unit openrc-name
enable_service() {
  if is_systemd; then
    systemctl enable --now "$1" >/dev/null 2>&1 || echo "  warning: could not start $1"
  elif is_openrc; then
    rc-update add "$2" default >/dev/null 2>&1 || true
    rc-service "$2" status >/dev/null 2>&1 || rc-service "$2" start >/dev/null 2>&1 ||
      echo "  warning: could not start $2"
  fi
}

# Queues of Ricoh SP 1xx printers (as install.sh finds them).
ricoh_queues() {
  LC_ALL=C LC_MESSAGES=C LANG=C lpstat -v 2>/dev/null | while read -r _ _ queue uri; do
    case "$uri" in
      *RICOH*SP%2011*|*ricohsp://*) printf '%s\n' "${queue%:}" ;;
    esac
  done
}

wait_cups() { # cupsctl restarts the scheduler
  i=0
  while [ $i -lt 20 ]; do
    LC_ALL=C lpstat -r 2>/dev/null | grep -q 'is running' && return 0
    sleep 0.5; i=$((i + 1))
  done
  echo "  warning: the CUPS scheduler is not running" >&2
}

# IPv4 networks of this machine's LAN interfaces, e.g. 192.168.88.0/24.
local_nets() {
  ip -4 route show 2>/dev/null | awk -v not="$NOT_LAN" '
    $1 ~ /\// && / scope link/ {
      d = ""
      for (i = 2; i < NF; i++) if ($i == "dev") { d = $(i + 1); break }
      if (d != "" && d !~ not) print $1
    }' | sort -u
}

local_addrs() {
  ip -4 -o addr show 2>/dev/null | awk -v not="$NOT_LAN" '
    $3 == "inet" && $2 !~ not && / scope global/ { split($4, a, "/"); print a[1] }'
}

# saned.conf without the block this script adds.
saned_conf_rest() {
  [ -f "$SANED_CONF" ] || return 0
  awk -v b="$MARK_BEGIN" -v e="$MARK_END" '
    $0 == b { skip = 1 } !skip { print } $0 == e { skip = 0 }' "$SANED_CONF"
}

write_saned_conf() { # networks...
  tmp=$(mktemp)
  saned_conf_rest > "$tmp"
  if [ $# -gt 0 ]; then
    {
      echo "$MARK_BEGIN"
      echo "# Scan data connections use these ports (opened in the firewall)."
      echo "data_portrange = ${DATA_PORTS%-*} - ${DATA_PORTS#*-}"
      echo "127.0.0.1"
      echo "[::1]"
      for net in "$@"; do echo "$net"; done
      echo "$MARK_END"
    } >> "$tmp"
  fi
  cat "$tmp" > "$SANED_CONF" # keeps the file's owner and mode
  rm -f "$tmp"
}

# Firewall: postmarketOS/Alpine keep rule files in /etc/nftables.d.
nft_dir_used() {
  have nft && [ -d /etc/nftables.d ] &&
    grep -qs '/etc/nftables.d/' /etc/nftables.nft /etc/nftables.conf /etc/sysconfig/nftables.conf
}
nft_main() {
  for f in /etc/nftables.nft /etc/nftables.conf /etc/sysconfig/nftables.conf; do
    if grep -qs '/etc/nftables.d/' "$f"; then echo "$f"; return; fi
  done
}
nft_reload() {
  if is_systemd; then systemctl try-reload-or-restart nftables >/dev/null 2>&1 || true
  elif is_openrc; then rc-service --ifstarted nftables reload >/dev/null || true
  fi
}
write_nft() {
  {
    echo "#!/usr/sbin/nft -f"
    echo "# Ricoh SP 1xx print server (server-setup.sh): printing (IPP), printer"
    echo "# discovery (mDNS) and scanning (saned) from the local network."
    echo "# Wi-Fi and Ethernet only, never the cellular modem."
    echo
    echo "table inet filter {"
    echo "	chain input {"
    for i in "wlan*" "eth*" "en*"; do
      echo "		iifname \"$i\" tcp dport 631 accept comment \"ricoh-sp1xx: IPP printing\""
      echo "		iifname \"$i\" udp dport 5353 accept comment \"ricoh-sp1xx: printer discovery (mDNS)\""
      if [ "$SCAN" -eq 1 ]; then
        echo "		iifname \"$i\" tcp dport 6566 accept comment \"ricoh-sp1xx: saned\""
        echo "		iifname \"$i\" tcp dport $DATA_PORTS accept comment \"ricoh-sp1xx: saned scan data\""
      fi
    done
    echo "	}"
    echo "}"
  } > "$NFT_FILE"
}

firewalld_on() { have firewall-cmd && firewall-cmd --state >/dev/null 2>&1; }
firewalld_add() {
  {
    echo '<?xml version="1.0" encoding="utf-8"?>'
    echo '<service>'
    echo '  <short>Ricoh SP 1xx print server</short>'
    echo '  <description>Printing (IPP), printer discovery (mDNS) and scanning (saned), opened by server-setup.sh of the ricoh-sp1xx driver.</description>'
    echo '  <port protocol="tcp" port="631"/>'
    echo '  <port protocol="udp" port="5353"/>'
    if [ "$SCAN" -eq 1 ]; then
      echo '  <port protocol="tcp" port="6566"/>'
      echo "  <port protocol=\"tcp\" port=\"$DATA_PORTS\"/>"
    fi
    echo '</service>'
  } > "$FWD_FILE"
  firewall-cmd --reload >/dev/null # learn the new (or changed) service first
  firewall-cmd --permanent --add-service="$FWD_SERVICE" >/dev/null 2>&1 || true # may be on already
  firewall-cmd --reload >/dev/null
}
firewalld_remove() {
  firewall-cmd --permanent --remove-service="$FWD_SERVICE" >/dev/null 2>&1 || true
  rm -f "$FWD_FILE"
  firewall-cmd --reload >/dev/null
}

restart_saned() {
  if is_openrc; then rc-service --ifstarted saned restart >/dev/null || true; fi
  # systemd starts saned per connection (saned.socket): nothing to restart.
}

if ! have cupsctl && [ "$UNDO" -eq 0 ]; then echo "CUPS is not installed." >&2; exit 1; fi
if have cupsctl; then # (--undo without CUPS still removes the rest)
  # lpstat and cupsctl need a running scheduler (OpenRC starts cupsd only
  # when told to); setting up also starts it at boot.
  if [ "$UNDO" -eq 1 ]; then
    if is_systemd; then systemctl start cups.service >/dev/null 2>&1 || true
    elif is_openrc; then rc-service cupsd status >/dev/null 2>&1 || rc-service cupsd start >/dev/null 2>&1 || true
    fi
  else
    enable_service cups.service cupsd
  fi
  wait_cups

  # CUPS lets only its SystemGroup change printers; Alpine and postmarketOS
  # ("SystemGroup lpadmin") leave root out of it.
  if ! err=$(LC_ALL=C cupsctl 2>&1 >/dev/null); then
    case "$err" in
      *Forbidden*)
        echo "CUPS does not let root change printers: root is not in CUPS's" >&2
        echo "SystemGroup (/etc/cups/cups-files.conf). Add it, on Alpine and" >&2
        echo "postmarketOS with: doas adduser root lpadmin" >&2
        echo "then run ./server-setup.sh again." >&2
        exit 1 ;;
    esac
  fi
fi

# ------------------------------------------------------------------ undo

if [ "$UNDO" -eq 1 ]; then
  if have cupsctl; then
    for q in $(ricoh_queues); do
      lpadmin -p "$q" -o printer-is-shared=false && echo "Stopped sharing $q"
    done
    cupsctl --no-share-printers && wait_cups
  fi
  if [ -f "$NFT_FILE" ]; then
    rm -f "$NFT_FILE"; nft_reload; echo "Removed $NFT_FILE"
  fi
  if firewalld_on && [ -f "$FWD_FILE" ]; then
    firewalld_remove; echo "Removed the firewalld service $FWD_SERVICE"
  fi
  if [ -f "$SANED_CONF" ] && grep -qxF "$MARK_BEGIN" "$SANED_CONF"; then
    write_saned_conf; restart_saned
    echo "saned no longer serves the network (it stays installed and enabled)"
  fi
  exit 0
fi

# ---------------------------------------------------------------- printing

queues=$(ricoh_queues)
if [ -z "$queues" ]; then
  echo "No Ricoh SP 1xx queue found: run ./install.sh with the printer connected" >&2
  echo "(or add one with lpadmin, see README.md), then run this again." >&2
  exit 1
fi
echo "Sharing printers:"
for q in $queues; do
  # A job that fails (USB write error) ends; the queue keeps taking jobs
  # rather than stopping until someone resumes it on this machine.
  lpadmin -p "$q" -o printer-is-shared=true -o printer-error-policy=abort-job
  echo "  $q"
done
# Port 631 on all interfaces, Browsing, and <Location /> Allow @LOCAL.
cupsctl --share-printers
wait_cups
enable_service avahi-daemon.service avahi-daemon # announces the printers

# ---------------------------------------------------------------- scanning

nets=""
if [ "$SCAN" -eq 1 ]; then
  if ! have saned; then
    echo
    echo "saned is not installed: the scanner is not shared. Install it with"
    if have apk; then echo "  apk add sane-saned sane-backend-ricoh2 sane-udev sane-utils"
    elif have dnf; then echo "  dnf install sane-backends-daemon"
    elif have apt-get; then echo "  apt-get install sane-utils"
    fi
    echo "and run this again."
    SCAN=0
  else
    nets=${ALLOW:-$(local_nets)}
    if [ -z "$nets" ]; then
      echo "No local network found for saned: pass --allow NET (e.g. 192.168.1.0/24)." >&2
      exit 1
    fi
    # shellcheck disable=SC2086 # one network per word
    write_saned_conf $nets
    if ! grep -Eqs '^[[:space:]]*ricoh2([[:space:]]|$)' /etc/sane.d/dll.conf /etc/sane.d/dll.d/*; then
      echo "  warning: SANE's ricoh2 backend is not installed (Alpine: sane-backend-ricoh2)"
    fi
    if have udevadm; then # apply SANE's udev rules (scanner group) to the printer
      udevadm trigger --subsystem-match=usb --attr-match=idVendor=05ca >/dev/null 2>&1 || true
      udevadm settle >/dev/null 2>&1 || true
    fi
    if is_systemd; then
      enable_service saned.socket saned
    else
      restart_saned # if it runs: read the new saned.conf
      enable_service saned.service saned
    fi
  fi
fi
if [ "$SCAN" -eq 0 ] && [ -f "$SANED_CONF" ] && grep -qxF "$MARK_BEGIN" "$SANED_CONF"; then
  write_saned_conf # shared by an earlier run: no longer
  restart_saned
  echo "The scanner is no longer shared (saned stays installed)."
fi

# ---------------------------------------------------------------- firewall

if nft_dir_used; then
  write_nft
  main=$(nft_main)
  if ! nft -c -f "$main" >/dev/null 2>&1; then
    rm -f "$NFT_FILE"
    echo "The firewall rejected the rules ($NFT_FILE); nothing was changed:" >&2
    nft -c -f "$main" >&2 || true
    exit 1
  fi
  nft_reload
  fw="Firewall: $NFT_FILE"
elif firewalld_on; then
  firewalld_add
  fw="Firewall: firewalld service $FWD_SERVICE in the default zone"
else
  fw="Firewall: if one is active, open 631/tcp and 5353/udp"
  if [ "$SCAN" -eq 1 ]; then fw="$fw, 6566/tcp and $DATA_PORTS/tcp"; fi
fi

# ---------------------------------------------------------------- summary

addrs=$(local_addrs)
host=$(local_addrs | head -n 1)
[ -n "$host" ] || host=$(hostname)
echo
echo "Done. This machine: $(echo $addrs) ($(hostname).local)"
echo
echo "Printers (IPP, local network only):"
for q in $queues; do echo "  ipp://$host:631/printers/$q"; done
if [ "$SCAN" -eq 1 ]; then
  echo "Scanner: saned on $host, for$(printf ' %s' $nets)"
fi
echo "$fw"
echo
echo "On a Linux computer:"
echo "  print: most desktops find the printer by themselves; or"
echo "         sudo lpadmin -p Ricoh -E -v ipp://$host:631/printers/$(echo "$queues" | head -n 1) -m everywhere"
if [ "$SCAN" -eq 1 ]; then
  echo "  scan:  add $host to /etc/sane.d/net.conf, then scanimage -L (or ricoh-monitor's Scan tab)"
fi
echo "On Android: turn on Android's own print service (Settings > Connected"
echo "  devices > Printing > Default Print Service); it lists shared IPP printers."
