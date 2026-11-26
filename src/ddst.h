/*
 * DDST print-stream encoder for Ricoh SP 110/111/112 series printers.
 *
 * Produces the PJL + JBIG stream byte-compatible with Ricoh's Windows
 * driver (see re/notes/print-stream.md).
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_DDST_H
#define RICOH_DDST_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

/* First JBIG chunk holds the 20-byte BIH plus 64 KiB, later ones 64 KiB. */
#define DDST_FIRST_CHUNK 65556u
#define DDST_CHUNK 65536u

typedef int (*ddst_write_fn)(void *ctx, const void *data, size_t length);

typedef struct {
  ddst_write_fn write;
  void *ctx;
  bool failed;
} ddst_out_t;

typedef struct {
  const char *username; /* sanitised to printable ASCII */
  const char *filename; /* truncated to 80 characters like the vendor */
  time_t timestamp;
} ddst_job_t;

typedef struct {
  int copies;               /* 1..999 */
  const char *media_source; /* "TRAY1", "MANUALFEED", "AUTO" */
  const char *media_type;   /* PJL value, see ddst_media_type() */
  const char *paper;        /* PJL name, or NULL for CUSTOM */
  unsigned width, height;   /* pixels: PAPERWIDTH / PAPERLENGTH */
  int xdpi;                 /* 600 or 1200 */
  bool flip_side;           /* emit MANUALDUPLEX=FLIPSIDE first */
  bool empty_paper;         /* PURPOSE=MANUALDUPLEXEMPTYPAPER */
} ddst_page_t;

/* An encoded page: JBIG data (BIH included) plus black-pixel count. */
typedef struct {
  unsigned char *data;
  size_t length;
  size_t capacity;
  uint32_t dotcount;
  unsigned width, height;
  bool failed;
} ddst_image_t;

/* Writes to a stdio stream. */
int ddst_stdio_write(void *ctx, const void *data, size_t length);

void ddst_out_init(ddst_out_t *out, ddst_write_fn fn, void *ctx);
bool ddst_printf(ddst_out_t *out, const char *fmt, ...)
    __attribute__((format(printf, 2, 3)));
bool ddst_write(ddst_out_t *out, const void *data, size_t length);

bool ddst_job_begin(ddst_out_t *out, const ddst_job_t *job);
bool ddst_page_write(ddst_out_t *out, const ddst_page_t *page,
                     const ddst_image_t *image);
bool ddst_job_end(ddst_out_t *out);

/*
 * Prepare a packed 1-bit page (1 = black, MSB first) for encoding: clear
 * the padding bits past `width`, apply the toner-save mask when requested
 * and return the number of black pixels.
 */
uint32_t ddst_prepare_bitmap(unsigned char *bitmap, unsigned width,
                             unsigned height, size_t stride, bool toner_save);

/* Toner-save mask for one line (4 bytes, indexed by byte column & 3). */
const unsigned char *ddst_toner_mask(unsigned line);

/*
 * JBIG-encode a prepared bitmap with the vendor parameters
 * (L0 = 128, MX = 0, order ILEAVE|SMID, options LRLTWO|TPBON).
 * `stride` must equal (width + 7) / 8. Returns false on failure.
 */
bool ddst_encode(const unsigned char *bitmap, unsigned width,
                 unsigned height, ddst_image_t *image);
void ddst_image_free(ddst_image_t *image);

/* An all-white page of the given size (used for manual-duplex filler). */
bool ddst_encode_blank(unsigned width, unsigned height, ddst_image_t *image);

/* Paper name for a sheet in 1/1000 inch, or NULL when it is CUSTOM. */
const char *ddst_paper_name(int width_mil, int height_mil);

/* Size in 1/1000 inch for a PJL paper name, false if unknown. */
bool ddst_paper_size(const char *pjl_name, int *width_mil, int *height_mil);

/* Pixels for a length in 1/1000 inch, rounded like the vendor driver. */
unsigned ddst_mil_to_px(int mil, int dpi);

/* PJL MEDIATYPE value for a driver media name (case-insensitive). */
const char *ddst_media_type(const char *name);

/* PJL MEDIASOURCE value for a driver source name (case-insensitive). */
const char *ddst_media_source(const char *name);

#endif
