/*
 * Ending cut-off DDST print streams, see pjlstream.h.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "pjlstream.h"

#include <stdlib.h>
#include <string.h>

static void pjl_value(char *dst, size_t size, const char *line) {
  const char *v = strchr(line, '=');
  size_t n;

  if (v == NULL)
    return;
  v++;
  n = strcspn(v, "\r\n");
  if (n >= size)
    n = size - 1;
  memcpy(dst, v, n);
  dst[n] = '\0';
}

void pjl_track(pjl_tracker_t *t, const unsigned char *p, size_t n) {
  while (n > 0) {
    if (t->remaining > 0) {
      size_t k = n < t->remaining ? n : (size_t)t->remaining;
      t->remaining -= k;
      p += k;
      n -= k;
      continue;
    }
    if (*p == '\n') {
      t->line[t->len] = '\0';
      if (strstr(t->line, "\033%-12345X@PJL") != NULL)
        t->in_job = true;
      if (!strncmp(t->line, "@PJL SET IMAGELEN=", 18))
        t->remaining = strtoul(t->line + 18, NULL, 10);
      else if (strstr(t->line, "PAGESTATUS=START"))
        t->in_page = true;
      else if (strstr(t->line, "PAGESTATUS=END"))
        t->in_page = false;
      else if (!strncmp(t->line, "@PJL EOJ", 8))
        t->in_job = t->in_page = false;
      else if (!strncmp(t->line, "@PJL SET FILENAME=", 18))
        pjl_value(t->filename, sizeof(t->filename), t->line);
      else if (!strncmp(t->line, "@PJL SET TIMESTAMP=", 19))
        pjl_value(t->timestamp, sizeof(t->timestamp), t->line);
      t->len = 0;
    } else if (t->len + 1 < sizeof(t->line)) {
      t->line[t->len++] = (char)*p;
    }
    p++;
    n--;
  }
}

bool pjl_finish(pjl_tracker_t *t, pjl_write_fn write, void *ctx) {
  static const unsigned char zeros[4096];
  static const char page_end[] =
      "@PJL SET DOTCOUNT=0\r\n@PJL SET PAGESTATUS=END\r\n";
  static const char job_end[] = "@PJL EOJ\r\n\033%-12345X\r\n";

  if (t->len > 0 && t->remaining == 0) {
    /* The cut fell inside a PJL line: end it (it may declare a chunk). */
    const char *eol = t->line[t->len - 1] == '\r' ? "\n" : "\r\n";
    if (write(ctx, eol, strlen(eol)) != 0)
      return false;
    pjl_track(t, (const unsigned char *)eol, strlen(eol));
  }
  while (t->remaining > 0) {
    size_t k = t->remaining < sizeof(zeros) ? (size_t)t->remaining
                                            : sizeof(zeros);
    if (write(ctx, zeros, k) != 0)
      return false;
    t->remaining -= k;
  }
  if (t->in_page) {
    if (write(ctx, page_end, sizeof(page_end) - 1) != 0)
      return false;
    pjl_track(t, (const unsigned char *)page_end, sizeof(page_end) - 1);
  }
  if (t->in_job) {
    if (write(ctx, job_end, sizeof(job_end) - 1) != 0)
      return false;
    pjl_track(t, (const unsigned char *)job_end, sizeof(job_end) - 1);
  }
  return true;
}
