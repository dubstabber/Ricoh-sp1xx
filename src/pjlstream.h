/*
 * Following a DDST print stream byte by byte, so that a stream cut off
 * anywhere (cancel, write error) can be ended at a valid point: the
 * printer otherwise reads what follows an unfinished IMAGELEN chunk as
 * image data. A job cut off for good stays on the printer while it waits
 * for paper (seen on an SP 112SU: Stop then cancels for 60 s and returns
 * to "out of paper"; Start then clears it).
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_PJLSTREAM_H
#define RICOH_PJLSTREAM_H

#include <stdbool.h>
#include <stddef.h>

typedef struct {
  char line[256];
  size_t len;
  unsigned long remaining; /* bytes left in the current image chunk */
  bool in_page, in_job;
  char filename[96]; /* PJL FILENAME / TIMESTAMP: find the job in the */
  char timestamp[32]; /* printer's job log afterwards */
} pjl_tracker_t;

/* Account for n bytes that reached the printer. */
void pjl_track(pjl_tracker_t *t, const unsigned char *p, size_t n);

/* Writes all n bytes or returns non-zero. */
typedef int (*pjl_write_fn)(void *ctx, const void *data, size_t n);

/*
 * End a cut-off stream: finish a partial PJL line, pad the open image
 * chunk with zeros, then close the page and the job. True on success.
 */
bool pjl_finish(pjl_tracker_t *t, pjl_write_fn write, void *ctx);

#endif
