/*
 * pjlfinish CUT < stream > out: send only the first CUT bytes of a DDST
 * stream (as a cancel or a cable pull would), then end it with
 * pjl_finish(). The result must still be a well-formed job.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "pjlstream.h"

#include <stdio.h>
#include <stdlib.h>

static int out(void *ctx, const void *data, size_t n) {
  (void)ctx;
  return fwrite(data, 1, n, stdout) == n ? 0 : -1;
}

int main(int argc, char *argv[]) {
  static unsigned char buf[1 << 24];
  size_t n = fread(buf, 1, sizeof(buf), stdin), cut;
  pjl_tracker_t t = {0};

  if (argc != 2)
    return 2;
  cut = strtoul(argv[1], NULL, 10);
  if (cut > n)
    cut = n;
  fwrite(buf, 1, cut, stdout);
  pjl_track(&t, buf, cut);
  return pjl_finish(&t, out, NULL) ? 0 : 1;
}
