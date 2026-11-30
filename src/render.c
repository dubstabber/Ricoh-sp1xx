/*
 * Page rendering shared by the CUPS filter and the stand-alone encoder.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "render.h"
#include "dotgain.h"
#include "scantext.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#ifndef HALFTONE_DIR
#define HALFTONE_DIR "/usr/share/ricoh-sp1xx/halftones"
#endif

/* Custom paper limits from the vendor UI, in 1/1000 inch. */
#define MIN_W_MIL 3543  /*  90 mm */
#define MAX_W_MIL 8504  /* 216 mm */
#define MIN_H_MIL 5827  /* 148 mm */
#define MAX_H_MIL 14016 /* 356 mm */

void render_settings_defaults(render_settings_t *s) {
  memset(s, 0, sizeof(*s));
  s->halftone = HT_PHOTO;
  s->media_type = "PLAINRECYCLE";
  s->media_source = "TRAY1";
  s->collate = true;
  s->copies = 1;
  s->tone_correction = true;
}

static bool parse_bool(const char *v) {
  return !strcasecmp(v, "true") || !strcasecmp(v, "on") ||
         !strcasecmp(v, "yes") || !strcmp(v, "1");
}

static bool parse_level(const char *v, int *out) {
  char *end;
  long n;

  errno = 0;
  n = strtol(v, &end, 10);
  if (errno || end == v || *end)
    return false;
  *out = n < -50 ? -50 : n > 50 ? 50 : (int)n;
  return true;
}

bool render_set(render_settings_t *s, const char *key, const char *value) {
  const char *pjl;

  if (value == NULL || *value == '\0')
    return true;
  if (!strcmp(key, "RicohHalftone")) {
    if (!strcasecmp(value, "Photo"))
      s->halftone = HT_PHOTO;
    else if (!strcasecmp(value, "Text"))
      s->halftone = HT_TEXT;
    else if (!strcasecmp(value, "Graphics"))
      s->halftone = HT_GRAPHICS;
    else if (!strcasecmp(value, "Diffusion"))
      s->halftone = HT_DIFFUSION;
    else if (!strcasecmp(value, "Threshold"))
      s->halftone = HT_THRESHOLD;
    else
      return false;
  } else if (!strcmp(key, "RicohVendorScreens")) {
    s->vendor_screens = parse_bool(value);
  } else if (!strcmp(key, "RicohTonerSave")) {
    s->toner_save = parse_bool(value);
  } else if (!strcmp(key, "RicohSkipBlankPages")) {
    s->skip_blank = parse_bool(value);
  } else if (!strcmp(key, "RicohToneCorrection")) {
    s->tone_correction = parse_bool(value);
  } else if (!strcmp(key, "RicohScanText")) {
    if (!strcasecmp(value, "Off"))
      s->scan_text = 0;
    else if (!strcasecmp(value, "Darker"))
      s->scan_text = 1;
    else if (!strcasecmp(value, "Bold"))
      s->scan_text = 2;
    else if (!strcasecmp(value, "Bolder"))
      s->scan_text = 3;
    else
      return false;
  } else if (!strcmp(key, "RicohBrightness")) {
    return parse_level(value, &s->brightness);
  } else if (!strcmp(key, "RicohContrast")) {
    return parse_level(value, &s->contrast);
  } else if (!strcmp(key, "MediaType")) {
    if ((pjl = ddst_media_type(value)) == NULL)
      return false;
    s->media_type = pjl;
  } else if (!strcmp(key, "InputSlot")) {
    if ((pjl = ddst_media_source(value)) == NULL)
      return false;
    s->media_source = pjl;
  } else {
    return false;
  }
  return true;
}

bool render_geometry(double width_pt, double height_pt, int xres, int yres,
                     render_geometry_t *g) {
  int wmil = (int)(width_pt * 1000.0 / 72.0 + 0.5);
  int hmil = (int)(height_pt * 1000.0 / 72.0 + 0.5);
  int tw, th;

  memset(g, 0, sizeof(*g));
  if (yres != 600 || (xres != 600 && xres != 1200)) {
    fprintf(stderr, "ERROR: Unsupported resolution %dx%d dpi.\n", xres, yres);
    return false;
  }
  g->xdpi = xres;
  g->ydpi = yres;
  if (wmil > hmil) {
    int t = wmil;
    wmil = hmil;
    hmil = t;
    g->landscape = true;
    if (xres != yres) {
      fprintf(stderr, "ERROR: Landscape page sizes are only supported at "
                      "600x600 dpi.\n");
      return false;
    }
  }
  g->paper = ddst_paper_name(wmil, hmil);
  if (g->paper != NULL && ddst_paper_size(g->paper, &tw, &th)) {
    wmil = tw;
    hmil = th;
  } else if (wmil < MIN_W_MIL - 20 || wmil > MAX_W_MIL + 20 ||
             hmil < MIN_H_MIL - 20 || hmil > MAX_H_MIL + 20) {
    fprintf(stderr,
            "ERROR: Unsupported paper size %.1fx%.1f mm. Custom paper must "
            "be 90-216 mm wide and 148-356 mm long.\n",
            wmil * 0.0254, hmil * 0.0254);
    return false;
  }
  g->width = ddst_mil_to_px(wmil, xres);
  g->height = ddst_mil_to_px(hmil, yres);
  return g->width > 0 && g->height > 0;
}

void render_init(render_t *r, const render_settings_t *settings) {
  memset(r, 0, sizeof(*r));
  r->settings = settings;
  ht_tone_curve(r->lut, settings->contrast, settings->brightness);
}

void render_free(render_t *r) {
  if (r->ht_ready)
    ht_free(&r->ht);
  r->ht_ready = false;
}

static void vendor_screen_path(char *buf, size_t size, ht_kind_t kind,
                               int xdpi) {
  const char *dir = getenv("RICOH_HALFTONE_DIR");
  const char *name = kind == HT_TEXT       ? "TEXT"
                     : kind == HT_GRAPHICS ? "OFF"
                                           : "PHOTO";

  snprintf(buf, size, "%s/%s.%s.HFT", dir ? dir : HALFTONE_DIR, name,
           xdpi >= 1200 ? "1200X600" : "600X600");
}

static bool prepare_halftone(render_t *r, unsigned width, int xdpi) {
  const render_settings_t *s = r->settings;
  char path[512];

  if (r->ht_ready && r->ht_xdpi == xdpi && r->ht_capacity >= width) {
    r->ht.width = width;
    return true;
  }
  render_free(r);
  vendor_screen_path(path, sizeof(path), s->halftone, xdpi);
  if (!ht_init(&r->ht, s->halftone, width, xdpi / 600,
               s->vendor_screens ? path : NULL)) {
    fprintf(stderr, "ERROR: Unable to initialise halftoning.\n");
    return false;
  }
  r->ht_ready = true;
  r->ht_xdpi = xdpi;
  r->ht_capacity = width;
  return true;
}

/* Source line -> ink (0 none .. 255 black) through the vendor tone curve. */
static void to_ink(render_format_t format, const uint8_t *in, uint8_t *ink,
                   unsigned count, const uint8_t lut[256],
                   const uint8_t *dotgain) {
  switch (format) {
  case RENDER_INK8:
    for (unsigned x = 0; x < count; x++)
      ink[x] = (uint8_t)(255 - lut[255 - in[x]]);
    break;
  case RENDER_GREY8:
    for (unsigned x = 0; x < count; x++)
      ink[x] = (uint8_t)(255 - lut[in[x]]);
    break;
  case RENDER_RGB24:
    /* Vendor grey conversion: 74/155/27 of 256 (rxeg2io.dll 0x40a05550). */
    for (unsigned x = 0; x < count; x++) {
      const uint8_t *p = in + 3u * x;
      unsigned g = (74u * lut[p[0]] + 155u * lut[p[1]] + 27u * lut[p[2]]) >> 8;
      ink[x] = (uint8_t)(255u - g);
    }
    break;
  default:
    memset(ink, 0, count);
  }
  if (dotgain != NULL)
    for (unsigned x = 0; x < count; x++)
      ink[x] = dotgain[ink[x]];
}

/* Source line -> grey (255 = white) for the "Scanned text" step. */
static void to_grey(render_format_t format, const uint8_t *in, uint8_t *grey,
                    unsigned count) {
  switch (format) {
  case RENDER_INK8:
    for (unsigned x = 0; x < count; x++)
      grey[x] = (uint8_t)(255 - in[x]);
    break;
  case RENDER_GREY8:
    memcpy(grey, in, count);
    break;
  case RENDER_RGB24:
    /* The vendor weights of to_ink(), on the raw channels. */
    for (unsigned x = 0; x < count; x++) {
      const uint8_t *p = in + 3u * x;
      grey[x] = (uint8_t)((74u * p[0] + 155u * p[1] + 27u * p[2]) >> 8);
    }
    break;
  default:
    memset(grey, 255, count);
  }
}

static inline bool get_bit(const unsigned char *line, unsigned x) {
  return (line[x >> 3] >> (7u - (x & 7u))) & 1u;
}

static inline void set_bit(unsigned char *line, unsigned x) {
  line[x >> 3] |= (unsigned char)(0x80u >> (x & 7u));
}

/* Rotate 180 degrees (short-edge back sides). */
static bool rotate180(unsigned char *bitmap, unsigned width, unsigned height) {
  size_t stride = ((size_t)width + 7u) / 8u;
  unsigned char *a = malloc(stride), *b = malloc(stride);

  if (a == NULL || b == NULL) {
    free(a);
    free(b);
    return false;
  }
  for (unsigned y = 0; y < (height + 1u) / 2u; y++) {
    unsigned char *top = bitmap + (size_t)y * stride;
    unsigned char *bottom = bitmap + (size_t)(height - 1u - y) * stride;
    memset(a, 0, stride);
    memset(b, 0, stride);
    for (unsigned x = 0; x < width; x++) {
      if (get_bit(top, x))
        set_bit(b, width - 1u - x);
      if (get_bit(bottom, x))
        set_bit(a, width - 1u - x);
    }
    memcpy(top, a, stride);
    if (bottom != top)
      memcpy(bottom, b, stride);
  }
  free(a);
  free(b);
  return true;
}

/*
 * Rotate a landscape canvas (cw x ch) by 90 degrees counter-clockwise onto a
 * portrait sheet (ch x cw): the top edge of the landscape page lands on the
 * left edge of the sheet, as with PostScript landscape orientation.
 */
static unsigned char *rotate90(const unsigned char *canvas, unsigned cw,
                               unsigned ch) {
  size_t cstride = ((size_t)cw + 7u) / 8u;
  size_t sstride = ((size_t)ch + 7u) / 8u;
  unsigned char *sheet = calloc(sstride, cw);

  if (sheet == NULL)
    return NULL;
  for (unsigned y = 0; y < ch; y++) {
    const unsigned char *line = canvas + (size_t)y * cstride;
    for (unsigned x = 0; x < cw; x++)
      if (get_bit(line, x))
        set_bit(sheet + (size_t)(cw - 1u - x) * sstride, y);
  }
  return sheet;
}

/* OR `count` bits of src (from bit 0) into dst starting at bit `x`. */
static void or_bits(unsigned char *dst, unsigned x, const unsigned char *src,
                    unsigned count) {
  unsigned shift = x & 7u;
  unsigned char *d = dst + (x >> 3);
  size_t bytes = ((size_t)count + 7u) / 8u;

  if (shift == 0) {
    for (size_t i = 0; i < bytes; i++)
      d[i] |= src[i];
    return;
  }
  for (size_t i = 0; i < bytes; i++) {
    d[i] |= (unsigned char)(src[i] >> shift);
    d[i + 1] |= (unsigned char)(src[i] << (8u - shift));
  }
}

bool render_page(render_t *r, const render_geometry_t *g,
                 render_format_t format, unsigned src_width,
                 unsigned src_height, unsigned bytes_per_line,
                 unsigned x_offset, unsigned y_offset, render_read_fn read,
                 void *ctx, bool back_side, ddst_image_t *image,
                 ddst_page_t *page) {
  const render_settings_t *s = r->settings;
  /* Canvas: the page as delivered (landscape canvases are rotated later). */
  unsigned cw = g->landscape ? g->height : g->width;
  unsigned ch = g->landscape ? g->width : g->height;
  /* One spare byte per line lets or_bits() spill past the last column. */
  size_t cstride = ((size_t)cw + 7u) / 8u + 1u;
  unsigned ox = x_offset < cw ? x_offset : cw;
  unsigned cols = src_width < cw - ox ? src_width : cw - ox;
  /* Source rows that land on the canvas (the rest is consumed and dropped). */
  unsigned rows = y_offset >= ch                ? 0
                  : src_height < ch - y_offset ? src_height
                                               : ch - y_offset;
  bool bilevel =
      format == RENDER_BILEVEL_BLACK1 || format == RENDER_BILEVEL_WHITE1;
  int xdpi = g->landscape ? g->ydpi : g->xdpi; /* across the canvas */
  bool scan_text = s->scan_text > 0 && !bilevel && cols > 0 && rows > 0;
  unsigned char *canvas = NULL, *line = NULL, *bitmap = NULL, *bits = NULL;
  uint8_t *ink = NULL;
  uint8_t *scan = NULL; /* "Scanned text": the delivered area, grey */
  bool ok = false;

  memset(image, 0, sizeof(*image));
  if (format == RENDER_UNSUPPORTED)
    return false;
  canvas = calloc(cstride, ch);
  line = malloc(bytes_per_line ? bytes_per_line : 1);
  ink = calloc(cw, 1);
  bits = calloc(cstride, 1);
  if (scan_text)
    scan = malloc((size_t)cols * rows);
  if (canvas == NULL || line == NULL || ink == NULL || bits == NULL ||
      (scan_text && scan == NULL)) {
    fprintf(stderr, "ERROR: Out of memory for a %ux%u page.\n", cw, ch);
    goto done;
  }
  if (!bilevel && !prepare_halftone(r, cw, xdpi))
    goto done;
  if (r->ht_ready) {
    ht_page(&r->ht);
    r->ht.row = y_offset; /* keep the screen aligned to the sheet */
  }
  /*
   * Measured dot-gain compensation for the generated screens and error
   * diffusion (tests/data/dotgain-*.json); imported Ricoh screens carry
   * their own tone curve, and pure black/white needs none.
   */
  r->dotgain = NULL;
  if (s->tone_correction && r->ht_ready && !r->ht.vendor &&
      s->halftone <= HT_DIFFUSION)
    r->dotgain = ricoh_dotgain[s->halftone];

  for (unsigned y = 0; y < src_height; y++) {
    unsigned cy = y + y_offset;
    unsigned char *dst = canvas + (size_t)cy * cstride;

    if (!read(ctx, line))
      goto done;
    if (cy >= ch || cols == 0)
      continue; /* crop, but keep consuming the source */
    if (bilevel) {
      size_t bytes = ((size_t)cols + 7u) / 8u;
      for (size_t i = 0; i < bytes; i++)
        bits[i] = format == RENDER_BILEVEL_WHITE1 ? (unsigned char)~line[i]
                                                  : line[i];
      if (cols & 7u)
        bits[bytes - 1] &= (unsigned char)(0xffu << (8u - (cols & 7u)));
      or_bits(dst, ox, bits, cols);
      continue;
    }
    if (scan_text) { /* halftoned below, once the page is complete */
      to_grey(format, line, scan + (size_t)y * cols, cols);
      continue;
    }
    memset(ink, 0, cw);
    to_ink(format, line, ink + ox, cols, r->lut, r->dotgain);
    ht_line(&r->ht, ink, dst);
  }

  /*
   * "Scanned text": process the delivered area as a whole, then halftone its
   * rows in order exactly as a GREY8 page (tone curve, dot gain, the screen
   * still aligned to the sheet).
   */
  if (scan_text) {
    if (!scantext_page(scan, cols, rows, cols, xdpi, s->scan_text)) {
      fprintf(stderr,
              "ERROR: Out of memory for Scanned text on a %ux%u page: "
              "print with RicohScanText=Off.\n", cw, ch);
      goto done;
    }
    for (unsigned y = 0; y < rows; y++) {
      memset(ink, 0, cw);
      to_ink(RENDER_GREY8, scan + (size_t)y * cols, ink + ox, cols, r->lut,
             r->dotgain);
      ht_line(&r->ht, ink, canvas + (size_t)(y + y_offset) * cstride);
    }
  }

  /* Drop the spare byte: pack lines to (width + 7) / 8 bytes. */
  for (unsigned y = 1; y < ch; y++)
    memmove(canvas + (size_t)y * (cstride - 1u), canvas + (size_t)y * cstride,
            cstride - 1u);
  if (g->landscape) {
    bitmap = rotate90(canvas, cw, ch);
    if (bitmap == NULL)
      goto done;
  } else {
    bitmap = canvas;
    canvas = NULL;
  }
  if (back_side && s->tumble && !rotate180(bitmap, g->width, g->height))
    goto done;

  image->dotcount = ddst_prepare_bitmap(bitmap, g->width, g->height,
                                        ((size_t)g->width + 7u) / 8u,
                                        s->toner_save);
  if (!ddst_encode(bitmap, g->width, g->height, image)) {
    fprintf(stderr, "ERROR: JBIG encoding failed.\n");
    ddst_image_free(image);
    goto done;
  }

  memset(page, 0, sizeof(*page));
  page->copies = 1;
  page->media_source = s->media_source;
  page->media_type = s->media_type;
  page->paper = g->paper;
  page->width = g->width;
  page->height = g->height;
  page->xdpi = g->xdpi;
  ok = true;

done:
  free(canvas);
  free(bitmap);
  free(line);
  free(ink);
  free(bits);
  free(scan);
  return ok;
}
