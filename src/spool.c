/*
 * Page ordering for DDST jobs.
 *
 * Manual duplex follows the Windows driver: all front sides in order, then
 * "@PJL SET MANUALDUPLEX=FLIPSIDE" before the first back side, then the
 * back sides in order. The printer stops and asks the user to turn the
 * stack over (status 102036). An odd last sheet gets a blank back side
 * tagged PURPOSE=MANUALDUPLEXEMPTYPAPER.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "spool.h"

#include <errno.h>
#include <stdlib.h>
#include <string.h>

void spool_init(spool_t *sp, ddst_out_t *out, const ddst_job_t *job,
                int copies, bool collate, bool duplex, bool skip_blank) {
  memset(sp, 0, sizeof(*sp));
  sp->out = out;
  sp->job = *job;
  sp->copies = copies < 1 ? 1 : copies > 999 ? 999 : copies;
  sp->collate = collate;
  sp->duplex = duplex;
  sp->skip_blank = skip_blank && !duplex;
}

static bool spooling(const spool_t *sp) {
  return sp->duplex || (sp->collate && sp->copies > 1);
}

bool spool_next_is_back(const spool_t *sp) {
  return sp->duplex && (sp->received & 1u);
}

static bool start(spool_t *sp) {
  if (sp->started)
    return true;
  sp->started = ddst_job_begin(sp->out, &sp->job);
  return sp->started;
}

static bool write_page(spool_t *sp, const ddst_page_t *page,
                       const ddst_image_t *image, int copies, bool flip) {
  ddst_page_t p = *page;

  p.copies = copies;
  p.flip_side = flip;
  if (!start(sp) || !ddst_page_write(sp->out, &p, image))
    return false;
  sp->emitted++;
  if (sp->on_page)
    sp->on_page(sp->emitted, copies, sp->ctx);
  return true;
}

static bool store(spool_t *sp, const ddst_page_t *page,
                  const ddst_image_t *image) {
  spool_page_t *entry;

  if (sp->file == NULL && (sp->file = tmpfile()) == NULL) {
    fprintf(stderr, "ERROR: Unable to create spool file: %s\n",
            strerror(errno));
    return false;
  }
  if (sp->count == sp->capacity) {
    size_t cap = sp->capacity ? sp->capacity * 2 : 32;
    spool_page_t *grown = realloc(sp->pages, cap * sizeof(*grown));
    if (grown == NULL)
      return false;
    sp->pages = grown;
    sp->capacity = cap;
  }
  entry = &sp->pages[sp->count];
  if (fseek(sp->file, 0, SEEK_END) != 0 ||
      (entry->offset = ftell(sp->file)) < 0 ||
      fwrite(image->data, 1, image->length, sp->file) != image->length) {
    fprintf(stderr, "ERROR: Unable to write spool file: %s\n",
            strerror(errno));
    return false;
  }
  entry->length = image->length;
  entry->dotcount = image->dotcount;
  entry->page = *page;
  sp->count++;
  return true;
}

static bool replay(spool_t *sp, size_t index, bool flip) {
  spool_page_t *entry = &sp->pages[index];
  ddst_image_t image = {0};
  bool ok;

  if (sp->cancel != NULL && *sp->cancel) {
    sp->skipped++;
    return true; /* canceled: skip, but still end the job cleanly */
  }

  image.data = malloc(entry->length ? entry->length : 1);
  if (image.data == NULL)
    return false;
  if (fseek(sp->file, entry->offset, SEEK_SET) != 0 ||
      fread(image.data, 1, entry->length, sp->file) != entry->length) {
    fprintf(stderr, "ERROR: Unable to read spool file.\n");
    free(image.data);
    return false;
  }
  image.length = entry->length;
  image.dotcount = entry->dotcount;
  ok = write_page(sp, &entry->page, &image, 1, flip);
  free(image.data);
  return ok;
}

bool spool_add(spool_t *sp, const ddst_page_t *page,
               const ddst_image_t *image) {
  bool back = spool_next_is_back(sp);

  sp->received++;
  if (sp->skip_blank && image->dotcount == 0) {
    fprintf(stderr, "INFO: Skipping blank page %u.\n", sp->received);
    return true;
  }
  if (!back &&
      !write_page(sp, page, image, spooling(sp) ? 1 : sp->copies, false))
    return false;
  if (spooling(sp) && !store(sp, page, image))
    return false;
  return true;
}

bool spool_finish(spool_t *sp) {
  if (sp->duplex && sp->count == 1) {
    /* A single page needs no back side and no flip prompt. */
    for (int c = 1; c < sp->copies; c++)
      if (!replay(sp, 0, false))
        return false;
  } else if (sp->duplex && sp->count > 0) {
    size_t sheets = (sp->count + 1u) / 2u;

    if (sp->count & 1u) {
      ddst_image_t blank = {0};
      ddst_page_t page = sp->pages[sp->count - 1].page;
      bool ok;

      page.empty_paper = true;
      ok = ddst_encode_blank(page.width, page.height, &blank) &&
           store(sp, &page, &blank);
      ddst_image_free(&blank);
      if (!ok)
        return false;
    }
    for (int c = 1; c < sp->copies; c++)
      for (size_t i = 0; i < sheets; i++)
        if (!replay(sp, 2 * i, false))
          return false;
    for (int c = 0; c < sp->copies; c++)
      for (size_t i = 0; i < sheets; i++)
        if (!replay(sp, 2 * i + 1, c == 0 && i == 0))
          return false;
  } else if (spooling(sp)) {
    for (int c = 1; c < sp->copies; c++)
      for (size_t i = 0; i < sp->count; i++)
        if (!replay(sp, i, false))
          return false;
  }
  if (!sp->started)
    return true; /* nothing to print (all pages blank) */
  return ddst_job_end(sp->out);
}

void spool_abort(spool_t *sp) {
  if (sp->started && !sp->out->failed)
    ddst_job_end(sp->out);
}

void spool_free(spool_t *sp) {
  if (sp->file)
    fclose(sp->file);
  free(sp->pages);
  sp->file = NULL;
  sp->pages = NULL;
  sp->count = sp->capacity = 0;
}
