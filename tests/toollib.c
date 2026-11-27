/*
 * toollib - drive the ricoh-sp1xx command library the way the Android app
 * does (open from an fd with ricoh_usb_wrap, JSON into a memory stream).
 * Built against tests/fakeusb.c: `toollib COMMAND [ARGS]` prints the JSON.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "ricohusb.h"
#include "toolcmd.h"

#include <stdio.h>
#include <stdlib.h>

int main(int argc, char *argv[]) {
  libusb_context *ctx;
  ricoh_dev_t dev;
  char *buf = NULL;
  size_t len = 0;
  FILE *mem;
  int rc;

#if LIBUSB_API_VERSION < 0x01000107
  (void)argc; (void)argv; (void)dev; (void)buf; (void)len; (void)mem; (void)rc;
  (void)ctx;
  return 77; /* libusb too old for ricoh_usb_wrap: test skipped */
#else
  if (argc < 2 || ricoh_usb_init(&ctx) != 0)
    return 2;
  if ((rc = ricoh_usb_wrap(ctx, 42, &dev, false)) != 0) {
    printf("{\"wrap_error\":\"%s\"}\n", libusb_error_name(rc));
    return 1;
  }
  mem = open_memstream(&buf, &len);
  rc = ricoh_tool_json(&dev, mem, argc - 1, argv + 1);
  fclose(mem);
  fwrite(buf, 1, len, stdout);
  free(buf);
  ricoh_usb_close(&dev);
  libusb_exit(ctx);
  return rc;
#endif
}
