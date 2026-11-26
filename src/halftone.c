/*
 * Tone correction and halftoning for the Ricoh DDST filter.
 *
 * The built-in screens are generated here (supercell clustered-dot and line
 * screens with 255 grey levels); they imitate the character of the vendor
 * screens without containing vendor data. Vendor screens can be loaded at
 * run time from the user's own copy of the Windows driver.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "halftone.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

void ht_tone_curve(uint8_t lut[256], int contrast, int brightness) {
  double kb, kc, gamma;

  if (contrast < -50)
    contrast = -50;
  if (contrast > 50)
    contrast = 50;
  if (brightness < -50)
    brightness = -50;
  if (brightness > 50)
    brightness = 50;

  kb = (double)(brightness + 50) / 100.0 * 2.0 - 1.0;
  kb = kb / (1.001 - fabs(kb));
  gamma = kb >= 0.0 ? 1.0 / (kb + 1.0) : 1.0 - kb;
  kc = (double)(contrast + 50) / 100.0 * 2.0 - 1.0;
  kc = kc / (1.001 - fabs(kc));

  lut[0] = 0;
  lut[255] = 255;
  for (int i = 1; i < 255; i++) {
    double x = pow((double)i / 255.0, gamma) * 2.0 - 1.0;
    double y;
    int v;

    if (kc > 0.0)
      y = (kc + 1.0) * x / (fabs(x) * kc + 1.0);
    else
      y = x / ((1.0 - fabs(x)) * fabs(kc) + 1.0);
    v = (int)((y + 1.0) * 255.0 * 0.5 + 0.5);
    lut[i] = (uint8_t)(v < 0 ? 0 : v > 255 ? 255 : v);
  }
}

/* Ordered-dither rank of (x, y) in a size x size Bayer matrix (power of 2). */
static unsigned bayer(unsigned x, unsigned y, unsigned size) {
  static const unsigned b2[2][2] = {{0, 2}, {3, 1}};
  unsigned bits = 0, v = 0;

  while ((1u << bits) < size)
    bits++;
  for (unsigned b = 0; b < bits; b++)
    v += b2[(y >> b) & 1u][(x >> b) & 1u] << (2u * (bits - 1u - b));
  return v;
}

typedef struct {
  double spot;  /* higher = turns black earlier */
  double order; /* cell order in the supercell */
  double tie;   /* growth order inside a cell */
  unsigned index;
} ht_pixel_t;

static int compare_pixels(const void *a, const void *b) {
  const ht_pixel_t *p = a, *q = b;

  if (p->spot != q->spot)
    return p->spot > q->spot ? -1 : 1;
  if (p->order != q->order)
    return p->order < q->order ? -1 : 1;
  if (p->tie != q->tie)
    return p->tie < q->tie ? -1 : 1;
  return p->index < q->index ? -1 : p->index > q->index;
}

/* Round so that congruent pixels of different cells compare equal. */
static double quantize(double v) { return floor(v * 1e7 + 0.5) / 1e7; }

bool ht_screen_generate(ht_screen_t *screen, ht_kind_t kind, int xscale) {
  /* n: dot cell half-diagonal (45 degree) or line period (0 degree). */
  unsigned n, tile, width, height, count;
  bool lines = kind == HT_GRAPHICS;
  ht_pixel_t *pixels;

  memset(screen, 0, sizeof(*screen));
  if (xscale < 1)
    xscale = 1;
  switch (kind) {
  case HT_PHOTO:
    n = 4, tile = 128;
    break;
  case HT_TEXT:
    n = 3, tile = 96;
    break;
  case HT_GRAPHICS:
    n = 4, tile = 128;
    break;
  default:
    return false;
  }
  width = tile * (unsigned)xscale;
  height = tile;
  count = width * height;
  pixels = calloc(count, sizeof(*pixels));
  screen->cells = malloc(count);
  if (pixels == NULL || screen->cells == NULL) {
    free(pixels);
    free(screen->cells);
    screen->cells = NULL;
    return false;
  }

  for (unsigned y = 0; y < height; y++) {
    for (unsigned x = 0; x < width; x++) {
      ht_pixel_t *p = &pixels[y * width + x];
      double px = (x + 0.5) / xscale, py = y + 0.5;
      unsigned m = tile / n; /* supercell size in cells, power of two */

      p->index = y * width + x;
      if (lines) {
        double u = px / n;
        double i = floor(u), fu = u - i - 0.5;
        unsigned j = (unsigned)floor(py / n);
        p->spot = quantize(cos(2.0 * M_PI * fu));
        p->order = bayer((unsigned)i % m, j % m, m);
        p->tie = bayer(0, (unsigned)floor(py) % n, n);
      } else {
        double u = (px + py) / (2.0 * n), v = (px - py) / (2.0 * n);
        double i = floor(u), j = floor(v);
        double fu = u - i - 0.5, fv = v - j - 0.5;
        long a = (long)i + (long)j + 1, b = (long)i - (long)j;
        unsigned ax = (unsigned)(((a % (long)m) + (long)m) % (long)m);
        unsigned by = (unsigned)(((b % (long)m) + (long)m) % (long)m);
        p->spot = quantize(cos(2.0 * M_PI * fu) + cos(2.0 * M_PI * fv));
        p->order = bayer(ax, by, m);
        p->tie = quantize(atan2(fv, fu));
      }
    }
  }

  qsort(pixels, count, sizeof(*pixels), compare_pixels);
  for (unsigned r = 0; r < count; r++)
    screen->cells[pixels[r].index] =
        (uint8_t)(1u + (unsigned)((unsigned long long)r * 255u / count));
  free(pixels);
  screen->width = width;
  screen->height = height;
  return true;
}

static unsigned le16(const unsigned char *p) { return p[0] | (p[1] << 8); }
static unsigned long le32(const unsigned char *p) {
  return (unsigned long)p[0] | ((unsigned long)p[1] << 8) |
         ((unsigned long)p[2] << 16) | ((unsigned long)p[3] << 24);
}

bool ht_screen_load(ht_screen_t *screen, const char *path, int plane) {
  FILE *fp = fopen(path, "rb");
  unsigned char *data = NULL;
  long size;
  unsigned long planes;
  bool ok = false;

  memset(screen, 0, sizeof(*screen));
  if (fp == NULL)
    return false;
  if (fseek(fp, 0, SEEK_END) != 0 || (size = ftell(fp)) < 20 ||
      size > 16 * 1024 * 1024 || fseek(fp, 0, SEEK_SET) != 0)
    goto done;
  data = malloc((size_t)size);
  if (data == NULL || fread(data, 1, (size_t)size, fp) != (size_t)size)
    goto done;
  if (memcmp(data, "tHsG", 4) != 0)
    goto done;
  planes = le32(data + 4);
  if (planes == 0 || planes > 16 || 8 + planes * 12 > (unsigned long)size)
    goto done;

  for (long i = (long)planes - 1; i >= 0; i--) {
    const unsigned char *entry = data + 8 + i * 12;
    unsigned long offset = le32(entry + 4), length = le32(entry + 8);
    unsigned w, h;
    const unsigned char *cells;
    bool constant = true;

    if (plane >= 0 && (long)plane != i)
      continue;
    if (offset + 8 > (unsigned long)size || length < 8 ||
        offset + length > (unsigned long)size)
      continue;
    w = le16(data + offset);
    h = le16(data + offset + 2);
    if (w == 0 || h == 0 || (unsigned long)w * h + 8 != length)
      continue;
    cells = data + offset + 8;
    for (unsigned long k = 1; k < (unsigned long)w * h; k++)
      if (cells[k] != cells[0]) {
        constant = false;
        break;
      }
    if (constant)
      continue;
    screen->cells = malloc((size_t)w * h);
    if (screen->cells == NULL)
      goto done;
    for (unsigned long k = 0; k < (unsigned long)w * h; k++)
      screen->cells[k] = cells[k] ? cells[k] : 1;
    screen->width = w;
    screen->height = h;
    ok = true;
    break;
  }

done:
  free(data);
  fclose(fp);
  return ok;
}

void ht_screen_free(ht_screen_t *screen) {
  free(screen->cells);
  memset(screen, 0, sizeof(*screen));
}

bool ht_init(ht_t *ht, ht_kind_t kind, unsigned width, int xscale,
             const char *vendor_path) {
  memset(ht, 0, sizeof(*ht));
  ht->kind = kind;
  ht->width = width;
  if (kind == HT_DIFFUSION) {
    for (int i = 0; i < 2; i++) {
      ht->errors[i] = calloc((size_t)width + 2, sizeof(int16_t));
      if (ht->errors[i] == NULL) {
        ht_free(ht);
        return false;
      }
    }
    return true;
  }
  if (kind == HT_THRESHOLD)
    return true;
  if (vendor_path != NULL && ht_screen_load(&ht->screen, vendor_path, -1)) {
    ht->vendor = true;
    return true;
  }
  return ht_screen_generate(&ht->screen, kind, xscale);
}

void ht_free(ht_t *ht) {
  ht_screen_free(&ht->screen);
  free(ht->errors[0]);
  free(ht->errors[1]);
  ht->errors[0] = ht->errors[1] = NULL;
}

void ht_page(ht_t *ht) {
  ht->row = 0;
  for (int i = 0; i < 2; i++)
    if (ht->errors[i])
      memset(ht->errors[i], 0, ((size_t)ht->width + 2) * sizeof(int16_t));
}

static void diffuse_line(ht_t *ht, const uint8_t *ink, uint8_t *out) {
  int16_t *cur = ht->errors[ht->row & 1u] + 1;
  int16_t *next = ht->errors[(ht->row + 1u) & 1u] + 1;
  bool reverse = ht->row & 1u;
  int dir = reverse ? -1 : 1;
  unsigned w = ht->width;

  memset(next - 1, 0, ((size_t)w + 2) * sizeof(int16_t));
  for (unsigned k = 0; k < w; k++) {
    unsigned x = reverse ? w - 1u - k : k;
    int value = ink[x] + cur[x];
    int error;

    if (value >= 128) {
      out[x >> 3] |= (uint8_t)(0x80u >> (x & 7u));
      error = value - 255;
    } else {
      error = value;
    }
    /* Floyd-Steinberg 7/16, 3/16, 5/16, 1/16 in scan direction. */
    cur[(int)x + dir] += (int16_t)(error * 7 / 16);
    next[(int)x - dir] += (int16_t)(error * 3 / 16);
    next[x] += (int16_t)(error * 5 / 16);
    next[(int)x + dir] += (int16_t)(error / 16);
  }
}

void ht_line(ht_t *ht, const uint8_t *ink, uint8_t *out) {
  unsigned w = ht->width;

  memset(out, 0, ((size_t)w + 7u) / 8u);
  switch (ht->kind) {
  case HT_DIFFUSION:
    diffuse_line(ht, ink, out);
    break;
  case HT_THRESHOLD:
    for (unsigned x = 0; x < w; x++)
      if (ink[x] >= 128)
        out[x >> 3] |= (uint8_t)(0x80u >> (x & 7u));
    break;
  default: {
    const uint8_t *row =
        ht->screen.cells + (size_t)(ht->row % ht->screen.height) *
                               ht->screen.width;
    unsigned sw = ht->screen.width, sx = 0;
    for (unsigned x = 0; x < w; x++) {
      if (ink[x] != 0 && ink[x] >= row[sx])
        out[x >> 3] |= (uint8_t)(0x80u >> (x & 7u));
      if (++sx == sw)
        sx = 0;
    }
    break;
  }
  }
  ht->row++;
}
