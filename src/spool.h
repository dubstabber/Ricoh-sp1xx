/*
 * Page ordering for DDST jobs: hardware copies, collated copies, blank-page
 * skipping and printer-assisted manual duplex.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_SPOOL_H
#define RICOH_SPOOL_H

#include "ddst.h"

#include <signal.h>

typedef struct {
  long offset;
  size_t length;
  uint32_t dotcount;
  ddst_page_t page;
} spool_page_t;

typedef struct {
  /* configuration */
  ddst_out_t *out;
  ddst_job_t job;
  int copies;
  bool collate;
  bool duplex;
  bool skip_blank; /* simplex only */
  void (*on_page)(unsigned number, int copies, void *ctx);
  void *ctx;
  volatile sig_atomic_t *cancel; /* stop replaying copies/back sides */

  /* state */
  bool started;
  unsigned received; /* pages handed in */
  unsigned emitted;  /* pages written */
  unsigned skipped;  /* copies/back sides not sent because of cancel */
  FILE *file;
  spool_page_t *pages;
  size_t count, capacity;
} spool_t;

void spool_init(spool_t *sp, ddst_out_t *out, const ddst_job_t *job,
                int copies, bool collate, bool duplex, bool skip_blank);

/* True when the next page handed in will be printed on a back side. */
bool spool_next_is_back(const spool_t *sp);

/*
 * Add an encoded page. `page->copies` is ignored (the spooler decides).
 * Front sides and simplex pages are written immediately.
 */
bool spool_add(spool_t *sp, const ddst_page_t *page, const ddst_image_t *image);

/* Write remaining copies/back sides and end the job. */
bool spool_finish(spool_t *sp);

/* Terminate a started job cleanly after cancellation or an error. */
void spool_abort(spool_t *sp);

void spool_free(spool_t *sp);

#endif
