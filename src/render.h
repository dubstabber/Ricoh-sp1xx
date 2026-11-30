/*
 * Page rendering shared by the CUPS filter and the stand-alone encoder:
 * sheet geometry, tone curve, halftoning, rotation, dot count and JBIG.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_RENDER_H
#define RICOH_RENDER_H

#include "ddst.h"
#include "halftone.h"

typedef struct {
  ht_kind_t halftone;
  bool vendor_screens;
  bool toner_save;
  bool skip_blank;
  bool tone_correction;     /* measured dot-gain compensation */
  int brightness, contrast; /* -50..50 */
  const char *media_type;   /* PJL value */
  const char *media_source; /* PJL value */
  bool duplex, tumble, collate;
  int copies;
  int scan_text; /* 0 off, 1 darker, 2 bold, 3 bolder */
} render_settings_t;

typedef struct {
  const char *paper; /* PJL name, NULL = CUSTOM */
  unsigned width, height; /* sheet in device pixels, portrait */
  int xdpi, ydpi;
  bool landscape; /* source raster is landscape: rotate onto the sheet */
} render_geometry_t;

typedef enum {
  RENDER_UNSUPPORTED,
  RENDER_BILEVEL_BLACK1, /* 1 bit, 1 = black */
  RENDER_BILEVEL_WHITE1, /* 1 bit, 1 = white */
  RENDER_INK8,           /* 8 bit, 255 = black */
  RENDER_GREY8,          /* 8 bit, 255 = white */
  RENDER_RGB24,          /* 8 bit RGB, 255 = white */
} render_format_t;

typedef bool (*render_read_fn)(void *ctx, unsigned char *line);

typedef struct {
  const render_settings_t *settings;
  uint8_t lut[256];
  const uint8_t *dotgain; /* NULL = no compensation for this page */
  ht_t ht;
  bool ht_ready;
  int ht_xdpi;
  unsigned ht_capacity;
} render_t;

void render_settings_defaults(render_settings_t *s);

/*
 * Apply a PPD-style option (RicohHalftone, RicohVendorScreens,
 * RicohTonerSave, RicohSkipBlankPages, RicohBrightness, RicohContrast,
 * RicohToneCorrection, RicohScanText, MediaType, InputSlot). NULL values are
 * ignored. RicohScanText takes Off, Darker, Bold or Bolder (any case). Returns
 * false for an unknown value.
 */
bool render_set(render_settings_t *s, const char *key, const char *value);

/* Sheet geometry for a page size in points and a device resolution. */
bool render_geometry(double width_pt, double height_pt, int xres, int yres,
                     render_geometry_t *g);

void render_init(render_t *r, const render_settings_t *settings);
void render_free(render_t *r);

/*
 * Read a source page (src_width x src_height pixels, `bytes_per_line`
 * per line, delivered by `read`), place its top-left corner at
 * (x_offset, y_offset) on the sheet (CUPS rasters often cover only the
 * imageable area) and produce an encoded image and the page description.
 */
bool render_page(render_t *r, const render_geometry_t *g,
                 render_format_t format, unsigned src_width,
                 unsigned src_height, unsigned bytes_per_line,
                 unsigned x_offset, unsigned y_offset, render_read_fn read,
                 void *ctx, bool back_side, ddst_image_t *image,
                 ddst_page_t *page);

#endif
