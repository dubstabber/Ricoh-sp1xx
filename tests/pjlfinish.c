/*
 * pjlfinish CUT [STEP] < stream > out: send only the first CUT bytes of a
 * DDST stream (as a cancel or a cable pull would), then end it with
 * pjl_finish(). The result must still be a well-formed job. With STEP,
 * every write takes at most STEP bytes and then fails (a printer that
 * stops taking data), so pjl_finish() is called again until it is done:
 * the output must be the same as without STEP.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "pjlstream.h"

#include <stdio.h>
#include <stdlib.h>

static size_t step;

static int out(void *ctx, const void *data, size_t n, size_t *done) {
  size_t k = step > 0 && n > step ? step : n;

  (void)ctx;
  *done = fwrite(data, 1, k, stdout);
  return *done == n ? 0 : -1;
}

int main(int argc, char *argv[]) {
  static unsigned char buf[1 << 24];
  size_t n = fread(buf, 1, sizeof(buf), stdin), cut;
  pjl_tracker_t t = {0};
  long calls = 0;

  if (argc != 2 && argc != 3)
    return 2;
  cut = strtoul(argv[1], NULL, 10);
  step = argc == 3 ? strtoul(argv[2], NULL, 10) : 0;
  if (cut > n)
    cut = n;
  fwrite(buf, 1, cut, stdout);
  pjl_track(&t, buf, cut);
  while (!pjl_finish(&t, out, NULL))
    if (++calls > 1000000)
      return 1;
  return pjl_open(&t) ? 1 : 0;
}
