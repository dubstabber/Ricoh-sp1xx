#!/bin/sh
# Share the Ricoh SP 1xx printers, and the SU/SF flatbed scanner, with the
# local network. Run it on the machine the printer is plugged into, after
# install.sh. Other computers and phones then print over IPP (CUPS), scan
# through saned (SANE's network scanner server) and, in the Android app,
# see the printer's live status (ricoh-sp1xx-server, port 6631).
#
#   ./server-setup.sh              share with this machine's local networks
#   ./server-setup.sh --allow NET  networks saned and the status service serve
#                                  (e.g. 192.168.88.0/24) instead of the
#                                  detected ones; repeatable
#   ./server-setup.sh --no-scan    share the printers only
#   ./server-setup.sh --no-status  no live status service
#   ./server-setup.sh --pin        only set the PIN the app needs to change
#                                  settings and print test pages (without
#                                  one the live status is read-only)
#   ./server-setup.sh --undo       stop sharing
#
# CUPS serves its local networks only (@LOCAL). With nftables (postmarketOS,
# Alpine) the firewall rules added here accept Wi-Fi and Ethernet only, never
# the cellular modem; with firewalld they go into the default zone.
set -eu

case " $* " in
  *" -h "*|*" --help "*) sed -n '2,21p' "$0"; exit 0 ;;
esac
if [ "$(id -u)" -ne 0 ]; then # through sh: works without the exec bit or ./
  if command -v sudo >/dev/null 2>&1; then exec sudo sh "$0" "$@"; fi
  exec doas sh "$0" "$@"
fi

ALLOW=""
SCAN=1
STATUS=1
PIN=0
UNDO=0
NARGS=$#
while [ $# -gt 0 ]; do
  case "$1" in
    --allow) [ $# -ge 2 ] || { echo "--allow needs a network" >&2; exit 2; }
             ALLOW="$ALLOW $2"; shift ;;
    --allow=*) ALLOW="$ALLOW ${1#--allow=}" ;;
    --no-scan) SCAN=0 ;;
    --no-status) STATUS=0 ;;
    --pin) PIN=1 ;;
    --undo) UNDO=1 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
if [ "$PIN" -eq 1 ] && [ "$NARGS" -ne 1 ]; then
  echo "--pin goes alone: it only sets the PIN" >&2; exit 2
fi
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
STATUS_PORT=6631 # ricoh-sp1xx-server, the Android app's live status
STATUS_USER=ricoh-sp1xx # its system user and group
STATUS_SVC=ricoh-sp1xx-server # OpenRC service; systemd: $STATUS_SVC.service
STATUS_DIR=/etc/ricoh-sp1xx
STATUS_CONF=$STATUS_DIR/server.conf
STATUS_INIT=/etc/init.d/$STATUS_SVC
STATUS_UNIT=/etc/systemd/system/$STATUS_SVC.service
STATUS_UDEV=/etc/udev/rules.d/48-ricoh-sp1xx-server.rules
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

# Restart a service, which starts it if it was stopped: restart_service
# systemd-unit openrc-name
restart_service() {
  if is_systemd; then
    systemctl restart "$1" >/dev/null 2>&1 || echo "  warning: could not start $1"
  elif is_openrc; then
    rc-service "$2" restart >/dev/null 2>&1 || echo "  warning: could not start $2"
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

# The serial number in the first Ricoh queue URI that has one.
ricoh_serial() {
  LC_ALL=C LC_MESSAGES=C LANG=C lpstat -v 2>/dev/null | while read -r _ _ _ uri; do
    case "$uri" in
      *RICOH*SP%2011*|*ricohsp://*)
        printf '%s\n' "$uri" | sed -n 's|.*[?&]serial=\([^&]*\).*|\1|p' ;;
    esac
  done | head -n 1
}

wait_cups() { # cupsctl restarts the scheduler
  i=0
  while [ $i -lt 20 ]; do
    LC_ALL=C lpstat -r 2>/dev/null | grep -q 'is running' && return 0
    sleep 0.5; i=$((i + 1))
  done
  echo "  warning: the CUPS scheduler is not running" >&2
}

# Networks of this machine's LAN interfaces, e.g. 192.168.88.0/24 and
# [fd00::]/64 (IPv6 on-link prefixes but link-local, in saned's brackets).
local_nets() {
  {
    ip -4 route show 2>/dev/null | awk -v not="$NOT_LAN" '
      $1 ~ /\// && / scope link/ {
        d = ""
        for (i = 2; i < NF; i++) if ($i == "dev") { d = $(i + 1); break }
        if (d != "" && d !~ not) print $1
      }'
    ip -f inet6 route show 2>/dev/null | awk -v not="$NOT_LAN" '
      $1 ~ /\// && $1 !~ /^(fe80|ff)/ && !/ via / {
        d = ""
        for (i = 2; i < NF; i++) if ($i == "dev") { d = $(i + 1); break }
        if (d != "" && d !~ not) { split($1, p, "/"); print "[" p[1] "]/" p[2] }
      }'
  } | sort -u
}

local_addrs() {
  ip -4 -o addr show 2>/dev/null | awk -v not="$NOT_LAN" '
    $3 == "inet" && $2 !~ not && / scope global/ { split($4, a, "/"); print a[1] }'
}

# Networks saned and the status service serve: --allow, else the local ones.
find_nets() { [ -n "$nets" ] || nets=${ALLOW:-$(local_nets)}; }
need_nets() {
  find_nets
  if [ -z "$nets" ]; then
    echo "No local network found: pass --allow NET (e.g. 192.168.1.0/24)." >&2
    exit 1
  fi
}

udev_apply() { # to the Ricoh devices already plugged in
  if have udevadm; then
    udevadm control --reload-rules >/dev/null 2>&1 || true
    udevadm trigger --subsystem-match=usb --attr-match=idVendor=05ca >/dev/null 2>&1 || true
    udevadm settle >/dev/null 2>&1 || true
  fi
}

# ricoh-sp1xx-server, the live status service: a system user that may open
# the printer, its configuration (networks, printer, PIN) and its service.
has_group() { grep -q "^$1:" /etc/group 2>/dev/null || getent group "$1" >/dev/null 2>&1; }
status_installed() { [ -f "$STATUS_INIT" ] || [ -f "$STATUS_UNIT" ]; }

add_status_user() {
  if ! id -u "$STATUS_USER" >/dev/null 2>&1; then
    if have useradd; then
      if has_group "$STATUS_USER"; then set -- -g "$STATUS_USER"; else set -- --user-group; fi
      useradd --system --no-create-home --shell /sbin/nologin "$@" "$STATUS_USER"
    else # busybox
      has_group "$STATUS_USER" || addgroup -S "$STATUS_USER"
      adduser -S -D -H -s /sbin/nologin -G "$STATUS_USER" "$STATUS_USER"
    fi
    echo "Added the system user $STATUS_USER (live status service)"
  fi
  # SANE's udev rule, when installed, gives the printer to group scanner.
  if has_group scanner; then
    case " $(id -nG "$STATUS_USER") " in
      *" scanner "*) ;;
      *) if have usermod; then usermod -a -G scanner "$STATUS_USER"
         else addgroup "$STATUS_USER" scanner; fi ;;
    esac
  fi
}

write_status_udev() {
  cat > "$STATUS_UDEV" <<EOF
# Ricoh SP 1xx (server-setup.sh): the live status service, user
# $STATUS_USER, may open the printer. Numbered 48 so that SANE's
# 49-sane.rules, when installed, comes after it and wins with
# GROUP="scanner", which the service user is in as well.
ACTION!="add|change", GOTO="ricoh_sp1xx_server_end"
SUBSYSTEM!="usb", GOTO="ricoh_sp1xx_server_end"
ENV{DEVTYPE}!="usb_device", GOTO="ricoh_sp1xx_server_end"
ATTR{idVendor}=="05ca", ATTR{idProduct}=="0447|0448|0449", GROUP="$STATUS_USER", MODE="0664"
LABEL="ricoh_sp1xx_server_end"
EOF
  udev_apply
}

write_status_conf() { # networks...
  # Re-runs keep the PIN (set by ricoh-sp1xx-server set-pin).
  pin=$(grep -E '^[[:space:]]*pin[[:space:]]*=' "$STATUS_CONF" 2>/dev/null | tail -n 1)
  serial=$(ricoh_serial)
  case "$serial" in *[!A-Za-z0-9]*) serial="" ;; esac
  mkdir -p "$STATUS_DIR"
  chown root:"$STATUS_USER" "$STATUS_DIR"
  chmod 0750 "$STATUS_DIR"
  {
    echo "# ricoh-sp1xx-server, the live printer status for the Android app:"
    echo "# written by server-setup.sh, read when the service starts."
    echo "port=$STATUS_PORT"
    echo "allow=$*"
    if [ -n "$serial" ]; then echo "serial=$serial"; fi
    if [ -n "$pin" ]; then echo "$pin"; fi
  } > "$STATUS_CONF.new"
  chown root:"$STATUS_USER" "$STATUS_CONF.new"
  chmod 0640 "$STATUS_CONF.new"
  mv -f "$STATUS_CONF.new" "$STATUS_CONF"
}

write_status_service() {
  server=$(command -v ricoh-sp1xx-server)
  tool=$(command -v ricoh-sp1xx) || tool=/usr/bin/ricoh-sp1xx
  if is_systemd; then
    cat > "$STATUS_UNIT" <<EOF
[Unit]
Description=Ricoh SP 1xx live printer status for the Android app (server-setup.sh)
After=network.target cups.service

[Service]
ExecStart=$server --tool $tool
User=$STATUS_USER
Group=$STATUS_USER
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
# libusb opens /dev/bus/usb and follows udev over netlink: no PrivateDevices
# or DevicePolicy=closed, and AF_NETLINK stays.
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable "$STATUS_SVC.service" >/dev/null 2>&1 || true
  else
    cat > "$STATUS_INIT" <<EOF
#!/sbin/openrc-run
# Ricoh SP 1xx live printer status for the Android app (server-setup.sh).
description="Ricoh SP 1xx live printer status"
supervisor=supervise-daemon
command="$server"
command_args="--tool $tool"
command_user="$STATUS_USER:$STATUS_USER"
error_logger="logger -t $STATUS_SVC -p daemon.info"
respawn_delay=5

depend() {
	need net
	after cupsd
}
EOF
    chmod 0755 "$STATUS_INIT"
    rc-update add "$STATUS_SVC" default >/dev/null 2>&1 || true
  fi
  restart_service "$STATUS_SVC.service" "$STATUS_SVC" # reads its configuration
}

remove_status_service() {
  status_installed || [ -f "$STATUS_UDEV" ] || return 0
  if [ -f "$STATUS_UNIT" ]; then
    systemctl disable --now "$STATUS_SVC.service" >/dev/null 2>&1 || true
    rm -f "$STATUS_UNIT"
    systemctl daemon-reload >/dev/null 2>&1 || true
  fi
  if [ -f "$STATUS_INIT" ]; then
    rc-service --ifstarted "$STATUS_SVC" stop >/dev/null 2>&1 || true
    rc-update del "$STATUS_SVC" default >/dev/null 2>&1 || true
    rm -f "$STATUS_INIT"
  fi
  if [ -f "$STATUS_UDEV" ]; then rm -f "$STATUS_UDEV"; udev_apply; fi
  echo "Removed the live status service. Its configuration and PIN stay in"
  echo "$STATUS_CONF and its user $STATUS_USER stays, for a later setup."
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
    echo "# discovery (mDNS), scanning (saned) and the live printer status"
    echo "# (ricoh-sp1xx-server) from the local network."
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
      if [ "$STATUS" -eq 1 ]; then
        echo "		iifname \"$i\" tcp dport $STATUS_PORT accept comment \"ricoh-sp1xx: live printer status\""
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
    echo '  <description>Printing (IPP), printer discovery (mDNS), scanning (saned) and the live printer status (ricoh-sp1xx-server), opened by server-setup.sh of the ricoh-sp1xx driver.</description>'
    echo '  <port protocol="tcp" port="631"/>'
    echo '  <port protocol="udp" port="5353"/>'
    if [ "$SCAN" -eq 1 ]; then
      echo '  <port protocol="tcp" port="6566"/>'
      echo "  <port protocol=\"tcp\" port=\"$DATA_PORTS\"/>"
    fi
    if [ "$STATUS" -eq 1 ]; then
      echo "  <port protocol=\"tcp\" port=\"$STATUS_PORT\"/>"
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

# -------------------------------------------------------------------- PIN

if [ "$PIN" -eq 1 ]; then
  if ! have ricoh-sp1xx-server; then
    echo "ricoh-sp1xx-server is not installed: run ./install.sh first." >&2
    exit 1
  fi
  ricoh-sp1xx-server set-pin --config "$STATUS_CONF" # asks for it twice
  if status_installed; then
    restart_service "$STATUS_SVC.service" "$STATUS_SVC"
    echo "Restarted $STATUS_SVC: changes from the Android app need this PIN."
  else
    echo "The live status service is not set up yet: run ./server-setup.sh"
  fi
  exit 0
fi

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
  remove_status_service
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
    need_nets
    # shellcheck disable=SC2086 # one network per word
    write_saned_conf $nets
    if ! grep -Eqs '^[[:space:]]*ricoh2([[:space:]]|$)' /etc/sane.d/dll.conf /etc/sane.d/dll.d/*; then
      echo "  warning: SANE's ricoh2 backend is not installed (Alpine: sane-backend-ricoh2)"
    fi
    udev_apply # SANE's udev rules (scanner group) for the printer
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

# ------------------------------------------------------------- live status

if [ "$STATUS" -eq 1 ] && ! have ricoh-sp1xx-server; then
  echo
  echo "ricoh-sp1xx-server is not installed (run ./install.sh again): the"
  echo "Android app gets no live status."
  STATUS=0
elif [ "$STATUS" -eq 1 ] && ! is_systemd && ! is_openrc; then
  echo
  echo "Neither systemd nor OpenRC runs here: start ricoh-sp1xx-server yourself"
  echo "(as a user that may open the printer) for the app's live status."
  STATUS=0
elif [ "$STATUS" -eq 1 ] && { find_nets; [ -z "$nets" ]; }; then
  echo # (scanning stops the script earlier without a network)
  echo "No local network found: the Android app gets no live status. For it,"
  echo "pass --allow NET (e.g. 192.168.1.0/24)."
  STATUS=0
fi
if [ "$STATUS" -eq 1 ]; then
  add_status_user
  write_status_udev
  # shellcheck disable=SC2086 # one network per word
  write_status_conf $nets
  write_status_service
else
  remove_status_service # set up by an earlier run: no longer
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
  fw="Firewall: if one is active, open 631/tcp, 5353/udp"
  if [ "$SCAN" -eq 1 ]; then fw="$fw, 6566/tcp, $DATA_PORTS/tcp"; fi
  if [ "$STATUS" -eq 1 ]; then fw="$fw, $STATUS_PORT/tcp"; fi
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
if [ "$STATUS" -eq 1 ]; then
  echo "Live status (Android app): http://$host:$STATUS_PORT, for$(printf ' %s' $nets)"
  if grep -Eqs '^[[:space:]]*pin[[:space:]]*=' "$STATUS_CONF"; then
    echo "  changes from the app need the PIN (a new one: ./server-setup.sh --pin)"
  else
    echo "  read-only: set a PIN for changes from the app with ./server-setup.sh --pin"
  fi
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
