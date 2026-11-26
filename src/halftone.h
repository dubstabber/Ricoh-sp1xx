/*
 * Tone correction and halftoning for the Ricoh DDST filter.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_HALFTONE_H
#define RICOH_HALFTONE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef enum {
  HT_PHOTO,     /* 45 degree clustered dot, ~106 lpi at 600 dpi */
  HT_TEXT,      /* 45 degree clustered dot, ~141 lpi at 600 dpi */
  HT_GRAPHICS,  /* 0 degree line screen, 150 lines per inch */
  HT_DIFFUSION, /* serpentine Floyd-Steinberg error diffusion */
  HT_THRESHOLD, /* 50 % threshold, no halftone */
} ht_kind_t;

/* Threshold screen: pixel is black when ink >= cells[y % h][x % w]. */
typedef struct {
  unsigned width, height;
  uint8_t *cells; /* values 1..255 */
} ht_screen_t;

typedef struct {
  ht_kind_t kind;
  bool vendor; /* using an imported Ricoh screen (has its own tone curve) */
  ht_screen_t screen;
  unsigned width;     /* pixels per line */
  int16_t *errors[2]; /* diffusion error rows, width + 2 each */
  unsigned row;
} ht_t;

/*
 * Vendor brightness/contrast curve on grey values (0 = black, 255 = white),
 * contrast and brightness in -50..50 (rxeg2io.dll 0x40a05550).
 */
void ht_tone_curve(uint8_t lut[256], int contrast, int brightness);

/* Generate a screen; xscale = 2 for 1200 x 600 dpi. */
bool ht_screen_generate(ht_screen_t *screen, ht_kind_t kind, int xscale);

/*
 * Load plane `plane` (or the last non-empty plane when < 0) of a vendor
 * "tHsG" halftone file (*.HFT).
 */
bool ht_screen_load(ht_screen_t *screen, const char *path, int plane);
void ht_screen_free(ht_screen_t *screen);

/* Prepare a halftoner. `vendor_path` may be NULL; it overrides screens. */
bool ht_init(ht_t *ht, ht_kind_t kind, unsigned width, int xscale,
             const char *vendor_path);
void ht_free(ht_t *ht);

/* Start a new page (resets diffusion state and the line counter). */
void ht_page(ht_t *ht);

/*
 * Halftone one line of ink values (0 = none, 255 = full black) into packed
 * 1-bit output (1 = black, MSB first). `out` must hold (width + 7) / 8 bytes.
 */
void ht_line(ht_t *ht, const uint8_t *ink, uint8_t *out);

#endif
