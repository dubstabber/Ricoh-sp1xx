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
#include <stdio.h>

typedef struct {
  char line[256];
  size_t len;
  unsigned long remaining; /* bytes left in the current image chunk */
  bool in_page, in_job;
  bool cr;       /* the partial line's last byte was a CR */
  bool dotcount; /* the open page's DOTCOUNT went out */
  bool need_uel; /* EOJ went out, the closing UEL not yet */
  char filename[96]; /* PJL FILENAME / TIMESTAMP: find the job in the */
  char timestamp[32]; /* printer's job log afterwards */
} pjl_tracker_t;

/* Account for n bytes that reached the printer. */
void pjl_track(pjl_tracker_t *t, const unsigned char *p, size_t n);

/* True while the stream stops inside a job: it needs pjl_finish(). */
bool pjl_open(const pjl_tracker_t *t);

/*
 * Writes up to n bytes and sets *done to how many reached the printer;
 * returns 0 when all n did, non-zero when it gave up.
 */
typedef int (*pjl_write_fn)(void *ctx, const void *data, size_t n,
                            size_t *done);

/*
 * End a cut-off stream: finish a partial PJL line, pad the open image
 * chunk with zeros, then close the page and the job. True when the
 * stream is ended. On a failed write the tracker still matches what
 * reached the printer, and a later call carries on from there: however
 * often it is interrupted, the printer gets the same bytes as from one
 * uninterrupted call.
 */
bool pjl_finish(pjl_tracker_t *t, pjl_write_fn write, void *ctx);

/*
 * Save a tracker as text, or load it back: so that a later process can
 * end a stream that this one had to leave open. False on a write error or
 * a file that is not a saved tracker.
 */
bool pjl_save(const pjl_tracker_t *t, FILE *f);
bool pjl_load(pjl_tracker_t *t, FILE *f);

#endif
