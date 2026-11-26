/*
 * DDST print-stream encoder for Ricoh SP 110/111/112 series printers.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "ddst.h"

#include <jbig.h>

#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

/* Vendor toner-save mask (rxeg2io.dll 0x40a20e40): 32 lines x 4 bytes. */
static const unsigned char toner_mask[32][4] = {
    {0x0f, 0x0f, 0x0f, 0x0f}, {0x0f, 0x0f, 0x0f, 0x0f},
    {0x0f, 0x0f, 0x0f, 0x0f}, {0x1f, 0x1f, 0x1f, 0x1f},
    {0xf1, 0xf0, 0xf1, 0xf0}, {0xf0, 0xf0, 0xf0, 0xf0},
    {0xf0, 0xf0, 0xf0, 0xf0}, {0xf1, 0xf1, 0xf1, 0xf1},
    {0x0f, 0x0f, 0x0f, 0x0f}, {0x0f, 0x0f, 0x0f, 0x0f},
    {0x0f, 0x0f, 0x0f, 0x0f}, {0x1f, 0x1f, 0x1f, 0x1f},
    {0xf0, 0xf1, 0xf0, 0xf1}, {0xf0, 0xf0, 0xf0, 0xf0},
    {0xf0, 0xf0, 0xf0, 0xf0}, {0xf1, 0xf1, 0xf1, 0xf1},
    {0x0f, 0x0f, 0x0f, 0x0f}, {0x0f, 0x0f, 0x0f, 0x0f},
    {0x0f, 0x0f, 0x0f, 0x0f}, {0x1f, 0x1f, 0x1f, 0x1f},
    {0xf1, 0xf0, 0xf1, 0xf0}, {0xf0, 0xf0, 0xf0, 0xf0},
    {0xf0, 0xf0, 0xf0, 0xf0}, {0xf1, 0xf1, 0xf1, 0xf1},
    {0x0f, 0x0f, 0x0f, 0x0f}, {0x0f, 0x0f, 0x0f, 0x0f},
    {0x0f, 0x0f, 0x0f, 0x0f}, {0x1f, 0x1f, 0x1f, 0x1f},
    {0xf0, 0xf1, 0xf0, 0xf1}, {0xf0, 0xf0, 0xf0, 0xf0},
    {0xf0, 0xf0, 0xf0, 0xf0}, {0xf1, 0xf1, 0xf1, 0xf1},
};

/* Vendor paper table (rxeg2io.dll 0x40a20f80), 1/1000 inch, portrait. */
static const struct {
  int width, height;
  const char *name;
} papers[] = {
    {8500, 11000, "LETTER"},      {8268, 11693, "A4"},
    {5846, 8268, "A5"},           {4134, 5827, "A6"},
    {7165, 10118, "JISB5"},       {5039, 7165, "JIS B6"},
    {5500, 8500, "INVOICE"},      {7677, 10630, "16K"},
    {7757, 10748, "16K_197x273"}, {7243, 10237, "16K_184x260"},
    {7248, 10500, "EXECUTIVE"},   {8500, 14000, "LEGAL"},
    {8000, 13000, "8x13"},        {8500, 13000, "8.5x13"},
    {8250, 13000, "8.25x13"},
};

/* rxeg2io.dll 0x40a20ec0 */
static const struct {
  const char *name, *pjl;
} media_types[] = {
    {"Plain", "PAPER"},
    {"Transparency", "TRANSPARENCY"},
    {"Thick", "CARDSTOCK"},
    {"Envelope", "ENVELOPE"},
    {"Thick1", "THICK1"},
    {"Thick2", "THICK2"},
    {"Thin", "THIN"},
    {"PlainAndRecycle", "PLAINRECYCLE"},
    {"Recycle", "RECYCLE"},
};

/* rxeg2io.dll 0x40a20f50 */
static const struct {
  const char *name, *pjl;
} media_sources[] = {
    {"Tray1", "TRAY1"},
    {"Manual", "MANUALFEED"},
    {"Auto", "AUTO"},
};

static const unsigned char tail_masks[8] = {0x00, 0x80, 0xc0, 0xe0,
                                            0xf0, 0xf8, 0xfc, 0xfe};

int ddst_stdio_write(void *ctx, const void *data, size_t length) {
  return fwrite(data, 1, length, (FILE *)ctx) == length ? 0 : -1;
}

void ddst_out_init(ddst_out_t *out, ddst_write_fn fn, void *ctx) {
  out->write = fn;
  out->ctx = ctx;
  out->failed = false;
}

bool ddst_write(ddst_out_t *out, const void *data, size_t length) {
  if (out->failed)
    return false;
  if (length > 0 && out->write(out->ctx, data, length) != 0)
    out->failed = true;
  return !out->failed;
}

bool ddst_printf(ddst_out_t *out, const char *fmt, ...) {
  char buffer[512];
  va_list ap;
  int n;

  va_start(ap, fmt);
  n = vsnprintf(buffer, sizeof(buffer), fmt, ap);
  va_end(ap);
  if (n < 0 || (size_t)n >= sizeof(buffer)) {
    out->failed = true;
    return false;
  }
  return ddst_write(out, buffer, (size_t)n);
}

/* Copy printable ASCII, replacing anything else, at most `max` chars. */
static void sanitize(char *dst, size_t size, const char *src, size_t max,
                     const char *fallback) {
  size_t i = 0;

  if (src == NULL || src[0] == '\0')
    src = fallback;
  for (; src[i] != '\0' && i + 1 < size && i < max; i++) {
    unsigned char c = (unsigned char)src[i];
    dst[i] = (c >= 32 && c < 127) ? (char)c : '_';
  }
  dst[i] = '\0';
}

bool ddst_job_begin(ddst_out_t *out, const ddst_job_t *job) {
  char user[64], name[96];
  struct tm tm;
  time_t now = job->timestamp ? job->timestamp : time(NULL);

  sanitize(user, sizeof(user), job->username, 60, "user");
  sanitize(name, sizeof(name), job->filename, 80, "Document");
  if (localtime_r(&now, &tm) == NULL)
    memset(&tm, 0, sizeof(tm));

  return ddst_printf(out, "\033%%-12345X@PJL\r\n") &&
         ddst_printf(out,
                     "@PJL SET TIMESTAMP=%04d/%02d/%02d %02d:%02d:%02d\r\n",
                     tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour,
                     tm.tm_min, tm.tm_sec) &&
         ddst_printf(out, "@PJL SET FILENAME=%s\r\n", name) &&
         ddst_printf(out, "@PJL SET COMPRESS=JBIG\r\n") &&
         ddst_printf(out, "@PJL SET USERNAME=%s\r\n", user) &&
         ddst_printf(out, "@PJL SET COVER=OFF\r\n") &&
         ddst_printf(out, "@PJL SET HOLD=OFF\r\n");
}

bool ddst_page_write(ddst_out_t *out, const ddst_page_t *page,
                     const ddst_image_t *image) {
  size_t offset = 0;
  int copies = page->copies < 1 ? 1 : page->copies > 999 ? 999 : page->copies;

  if (page->flip_side && !ddst_printf(out, "@PJL SET MANUALDUPLEX=FLIPSIDE\r\n"))
    return false;
  if (!ddst_printf(out, "@PJL SET PAGESTATUS=START\r\n") ||
      !ddst_printf(out, "@PJL SET COPIES=%d\r\n", copies) ||
      !ddst_printf(out, "@PJL SET MEDIASOURCE=%s\r\n",
                   page->media_source ? page->media_source : "TRAY1") ||
      !ddst_printf(out, "@PJL SET MEDIATYPE=%s\r\n",
                   page->media_type ? page->media_type : "PLAINRECYCLE") ||
      !ddst_printf(out, "@PJL SET PAPER=%s\r\n",
                   page->paper ? page->paper : "CUSTOM") ||
      !ddst_printf(out, "@PJL SET PAPERWIDTH=%u\r\n", page->width) ||
      !ddst_printf(out, "@PJL SET PAPERLENGTH=%u\r\n", page->height) ||
      !ddst_printf(out, "@PJL SET RESOLUTION=%d\r\n",
                   page->xdpi >= 1200 ? 1200 : 600))
    return false;
  if (page->empty_paper &&
      !ddst_printf(out, "@PJL SET PURPOSE=MANUALDUPLEXEMPTYPAPER\r\n"))
    return false;

  while (offset < image->length) {
    size_t limit = offset == 0 ? DDST_FIRST_CHUNK : DDST_CHUNK;
    size_t chunk = image->length - offset;
    if (chunk > limit)
      chunk = limit;
    if (!ddst_printf(out, "@PJL SET IMAGELEN=%zu\r\n", chunk) ||
        !ddst_write(out, image->data + offset, chunk))
      return false;
    offset += chunk;
  }

  return ddst_printf(out, "@PJL SET DOTCOUNT=%u\r\n", (unsigned)image->dotcount) &&
         ddst_printf(out, "@PJL SET PAGESTATUS=END\r\n");
}

bool ddst_job_end(ddst_out_t *out) {
  return ddst_printf(out, "@PJL EOJ\r\n") &&
         ddst_printf(out, "\033%%-12345X\r\n");
}

const unsigned char *ddst_toner_mask(unsigned line) {
  return toner_mask[line & 31u];
}

uint32_t ddst_prepare_bitmap(unsigned char *bitmap, unsigned width,
                             unsigned height, size_t stride,
                             bool toner_save) {
  uint32_t dots = 0;
  size_t full = width / 8u;
  unsigned tail = width & 7u;

  for (unsigned y = 0; y < height; y++) {
    unsigned char *line = bitmap + (size_t)y * stride;
    const unsigned char *mask = toner_mask[y & 31u];
    size_t x;

    for (x = 0; x < full; x++) {
      if (toner_save)
        line[x] &= mask[x & 3u];
      dots += (uint32_t)__builtin_popcount(line[x]);
    }
    if (tail) {
      if (toner_save)
        line[x] &= mask[x & 3u];
      line[x] &= tail_masks[tail];
      dots += (uint32_t)__builtin_popcount(line[x]);
      x++;
    }
    for (; x < stride; x++)
      line[x] = 0;
  }
  return dots;
}

static void collect(unsigned char *data, size_t length, void *context) {
  ddst_image_t *image = context;

  if (image->failed)
    return;
  if (length > image->capacity - image->length) {
    size_t capacity = image->capacity ? image->capacity : 65536;
    unsigned char *grown;
    while (capacity - image->length < length) {
      if (capacity > SIZE_MAX / 2) {
        image->failed = true;
        return;
      }
      capacity *= 2;
    }
    grown = realloc(image->data, capacity);
    if (grown == NULL) {
      image->failed = true;
      return;
    }
    image->data = grown;
    image->capacity = capacity;
  }
  memcpy(image->data + image->length, data, length);
  image->length += length;
}

bool ddst_encode(const unsigned char *bitmap, unsigned width,
                 unsigned height, ddst_image_t *image) {
  struct jbg_enc_state state;
  unsigned char *planes[1] = {(unsigned char *)bitmap};

  image->length = 0;
  image->failed = false;
  image->width = width;
  image->height = height;
  if (width == 0 || height == 0)
    return false;

  jbg_enc_init(&state, width, height, 1, planes, collect, image);
  jbg_enc_layers(&state, 0);
  jbg_enc_options(&state, JBG_ILEAVE | JBG_SMID, JBG_LRLTWO | JBG_TPBON, 128,
                  0, 0);
  jbg_enc_out(&state);
  jbg_enc_free(&state);

  return !image->failed && image->length >= 20;
}

bool ddst_encode_blank(unsigned width, unsigned height, ddst_image_t *image) {
  size_t stride = ((size_t)width + 7u) / 8u;
  unsigned char *bitmap = calloc(stride ? stride : 1, height ? height : 1);
  bool ok;

  if (bitmap == NULL)
    return false;
  ok = ddst_encode(bitmap, width, height, image);
  image->dotcount = 0;
  free(bitmap);
  return ok;
}

void ddst_image_free(ddst_image_t *image) {
  free(image->data);
  image->data = NULL;
  image->length = image->capacity = 0;
}

const char *ddst_paper_name(int width_mil, int height_mil) {
  int w = width_mil < height_mil ? width_mil : height_mil;
  int h = width_mil < height_mil ? height_mil : width_mil;

  for (size_t i = 0; i < sizeof(papers) / sizeof(papers[0]); i++)
    if (abs(papers[i].width - w) < 100 && abs(papers[i].height - h) < 100)
      return papers[i].name;
  return NULL;
}

bool ddst_paper_size(const char *pjl_name, int *width_mil, int *height_mil) {
  for (size_t i = 0; i < sizeof(papers) / sizeof(papers[0]); i++)
    if (strcmp(papers[i].name, pjl_name) == 0) {
      *width_mil = papers[i].width;
      *height_mil = papers[i].height;
      return true;
    }
  return false;
}

unsigned ddst_mil_to_px(int mil, int dpi) {
  if (mil <= 0 || dpi <= 0)
    return 0;
  return (unsigned)(((long long)mil * dpi + 500) / 1000);
}

const char *ddst_media_type(const char *name) {
  if (name == NULL)
    return "PLAINRECYCLE";
  for (size_t i = 0; i < sizeof(media_types) / sizeof(media_types[0]); i++)
    if (strcasecmp(media_types[i].name, name) == 0)
      return media_types[i].pjl;
  return NULL;
}

const char *ddst_media_source(const char *name) {
  if (name == NULL)
    return "TRAY1";
  for (size_t i = 0; i < sizeof(media_sources) / sizeof(media_sources[0]); i++)
    if (strcasecmp(media_sources[i].name, name) == 0)
      return media_sources[i].pjl;
  return NULL;
}
