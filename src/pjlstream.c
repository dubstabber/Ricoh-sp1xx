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
      if (strstr(t->line, "\033%-12345X") != NULL)
        t->need_uel = false;
      if (strstr(t->line, "\033%-12345X@PJL") != NULL) {
        t->in_job = true; /* a new job: its own name and time follow */
        t->filename[0] = t->timestamp[0] = '\0';
      }
      if (!strncmp(t->line, "@PJL SET IMAGELEN=", 18))
        t->remaining = strtoul(t->line + 18, NULL, 10);
      else if (!strncmp(t->line, "@PJL SET PAGESTATUS=START", 25))
        t->in_page = true, t->dotcount = false;
      else if (!strncmp(t->line, "@PJL SET PAGESTATUS=END", 23))
        t->in_page = t->dotcount = false;
      else if (!strncmp(t->line, "@PJL SET DOTCOUNT=", 18))
        t->dotcount = t->in_page;
      else if (!strncmp(t->line, "@PJL EOJ", 8))
        t->in_job = t->in_page = t->dotcount = false, t->need_uel = true;
      else if (!strncmp(t->line, "@PJL SET FILENAME=", 18))
        pjl_value(t->filename, sizeof(t->filename), t->line);
      else if (!strncmp(t->line, "@PJL SET TIMESTAMP=", 19))
        pjl_value(t->timestamp, sizeof(t->timestamp), t->line);
      t->len = 0;
      t->cr = false;
    } else {
      if (t->len + 1 < sizeof(t->line))
        t->line[t->len++] = (char)*p;
      t->cr = *p == '\r'; /* also past what line[] keeps */
    }
    p++;
    n--;
  }
}

bool pjl_open(const pjl_tracker_t *t) {
  return t->len > 0 || t->remaining > 0 || t->in_page || t->in_job ||
         t->need_uel;
}

/* The line pjl_finish writes next in this state, or NULL when done. */
static const char *next_line(const pjl_tracker_t *t) {
  if (t->in_page)
    return t->dotcount ? "@PJL SET PAGESTATUS=END\r\n"
                       : "@PJL SET DOTCOUNT=0\r\n";
  if (t->in_job)
    return "@PJL EOJ\r\n";
  if (t->need_uel)
    return "\033%-12345X\r\n";
  return NULL;
}

bool pjl_finish(pjl_tracker_t *t, pjl_write_fn write, void *ctx) {
  static const unsigned char zeros[4096];

  for (;;) {
    const char *next = next_line(t);
    const void *piece;
    size_t n, done = 0;
    int rc;

    if (t->remaining > 0) {
      piece = zeros;
      n = t->remaining < sizeof(zeros) ? (size_t)t->remaining : sizeof(zeros);
    } else if (t->len > 0) {
      /* A partial line. One of ours, cut by an earlier call, is completed
       * as it would have been; any other is ended where it stops (it may
       * declare an image chunk, padded next). */
      size_t ln = next != NULL ? strlen(next) : 0;
      if (t->len < ln && !memcmp(t->line, next, t->len)) {
        piece = next + t->len;
        n = ln - t->len;
      } else {
        piece = t->cr ? "\n" : "\r\n";
        n = strlen(piece);
      }
    } else if (next != NULL) {
      piece = next;
      n = strlen(next);
    } else {
      return true;
    }
    rc = write(ctx, piece, n, &done);
    if (done > n)
      done = n;
    pjl_track(t, piece, done);
    if (rc != 0 || done < n)
      return false;
  }
}

bool pjl_save(const pjl_tracker_t *t, FILE *f) {
  fprintf(f, "ricoh-pjl-tracker 1\nremaining=%lu\nin_page=%d\nin_job=%d\n"
             "dotcount=%d\nneed_uel=%d\ncr=%d\nline=",
          t->remaining, t->in_page, t->in_job, t->dotcount, t->need_uel,
          t->cr);
  for (size_t i = 0; i < t->len; i++)
    fprintf(f, "%02x", (unsigned char)t->line[i]);
  fprintf(f, "\nfilename=%s\ntimestamp=%s\n", t->filename, t->timestamp);
  return fflush(f) == 0 && !ferror(f);
}

static bool flag(const char *v, bool *out) {
  if (strcmp(v, "0") && strcmp(v, "1"))
    return false;
  *out = *v == '1';
  return true;
}

bool pjl_load(pjl_tracker_t *t, FILE *f) {
  char buf[1024] = ""; /* fortify-headers (Alpine) warn about fgets otherwise */
  int seen = 0;

  memset(t, 0, sizeof(*t));
  if (fgets(buf, sizeof(buf), f) == NULL ||
      strcmp(buf, "ricoh-pjl-tracker 1\n"))
    return false;
  while (fgets(buf, sizeof(buf), f) != NULL) {
    char *v = strchr(buf, '=');
    size_t n = strcspn(buf, "\n");

    if (v == NULL)
      return false;
    buf[n] = '\0';
    *v++ = '\0';
    bool *b = !strcmp(buf, "in_page")    ? &t->in_page
              : !strcmp(buf, "in_job")   ? &t->in_job
              : !strcmp(buf, "dotcount") ? &t->dotcount
              : !strcmp(buf, "need_uel") ? &t->need_uel
              : !strcmp(buf, "cr")       ? &t->cr
                                         : NULL;
    if (b != NULL) {
      if (!flag(v, b))
        return false;
    } else if (!strcmp(buf, "remaining")) {
      char *end;
      if (*v < '0' || *v > '9')
        return false; /* strtoul takes "-1" */
      t->remaining = strtoul(v, &end, 10);
      if (*end)
        return false;
    } else if (!strcmp(buf, "line")) {
      size_t len = strlen(v);
      if (len % 2 || len / 2 >= sizeof(t->line))
        return false;
      for (size_t i = 0; i < len / 2; i++) {
        unsigned b;
        if (sscanf(v + 2 * i, "%2x", &b) != 1)
          return false;
        t->line[i] = (char)b;
      }
      t->len = len / 2;
      t->line[t->len] = '\0';
    } else if (!strcmp(buf, "filename")) {
      snprintf(t->filename, sizeof(t->filename), "%s", v);
    } else if (!strcmp(buf, "timestamp")) {
      snprintf(t->timestamp, sizeof(t->timestamp), "%s", v);
    } else {
      continue; /* a newer field: ignore */
    }
    seen++;
  }
  return seen >= 9;
}
