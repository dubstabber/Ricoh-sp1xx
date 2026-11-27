#!/bin/sh
# Download and unpack the C libraries the Android app builds from source:
# libusb (LGPL-2.1+, USB access from an Android file descriptor) and
# jbigkit (GPL-2.0+, the printer's JBIG compression; used for printing).
set -eu
cd "$(dirname "$0")"
mkdir -p third_party
cd third_party
fetch() { # url file sha256
  if [ ! -f "$2" ] || ! echo "$3  $2" | sha256sum -c - >/dev/null 2>&1; then
    curl -fL -o "$2" "$1"
  fi
  echo "$3  $2" | sha256sum -c -
}
fetch https://github.com/libusb/libusb/releases/download/v1.0.30/libusb-1.0.30.tar.bz2 \
  libusb-1.0.30.tar.bz2 fea36f34f9156400209595e300840767ab1a385ede1dc7ee893015aea9c6dbaf
fetch https://www.cl.cam.ac.uk/~mgk25/jbigkit/download/jbigkit-2.1.tar.gz \
  jbigkit-2.1.tar.gz de7106b6bfaf495d6865c7dd7ac6ca1381bd12e0d81405ea81e7f2167263d932
[ -d libusb-1.0.30 ] || tar xjf libusb-1.0.30.tar.bz2
[ -d jbigkit-2.1 ] || tar xzf jbigkit-2.1.tar.gz
echo "Dependencies ready in $(pwd)"
