#!/bin/sh
# Download and unpack jbigkit 2.1 (GPL-2.0+, the printer's JBIG compression)
# into third_party/ for systems that do not package it (Alpine,
# postmarketOS). Prints the libjbig source directory for make JBIG_DIR=...
set -eu
cd "$(dirname "$0")/.."
mkdir -p third_party
cd third_party
f=jbigkit-2.1.tar.gz
url=https://www.cl.cam.ac.uk/~mgk25/jbigkit/download/$f
sum=de7106b6bfaf495d6865c7dd7ac6ca1381bd12e0d81405ea81e7f2167263d932
if [ ! -f "$f" ] || ! echo "$sum  $f" | sha256sum -c - >/dev/null 2>&1; then
  rm -f "$f"
  echo "Downloading $url" >&2
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL -o "$f" "$url"
  else
    wget -q -O "$f" "$url"
  fi
fi
echo "$sum  $f" | sha256sum -c - >&2
[ -f jbigkit-2.1/libjbig/jbig.c ] || tar xzf "$f"
printf '%s\n' "$(pwd)/jbigkit-2.1/libjbig"
