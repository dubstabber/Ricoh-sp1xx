/*
 * ddst-encode - encode Netpbm pages (PBM/PGM/PPM, raw) into a Ricoh DDST
 * print stream. Useful for testing and for printing without CUPS:
 *
 *   gs -q -sDEVICE=pgmraw -r600 -o - doc.pdf |
 *       ddst-encode -s 595.28x841.89 > /dev/usb/lp0
 *
 * (-s: the sheet in points, here A4; without it, the image's size at -r.)
 *
 * Installed as ricoh-sp1xx-encode: ricoh-monitor's Print tab renders pages
 * itself and pipes them in as PPM. With -G it writes each page's grey after
 * the "Scanned text" step as PGM instead (the Print tab's preview).
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "ddst.h"
#include "render.h"
#include "scantext.h"
#include "spool.h"

#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static void usage(const char *argv0) {
  fprintf(stderr,
          "Usage: %s [options] [input.pnm] > stream\n"
          "  -r 600|1200      horizontal resolution of the input (default 600)\n"
          "  -s WxH           sheet size in points (default: from image size)\n"
          "  -m TYPE          media type (PlainAndRecycle, Plain, Recycle, Thin,\n"
          "                   Thick1, Thick, Envelope, Transparency)\n"
          "  -i SLOT          input slot (Tray1, Manual, Auto)\n"
          "  -h KIND          halftone (Photo, Text, Graphics, Diffusion, Threshold)\n"
          "  -V               use imported Ricoh screens ($RICOH_HALFTONE_DIR)\n"
          "  -N               no dot-gain compensation (linear coverage)\n"
          "  -b N / -c N      brightness / contrast, -50..50\n"
          "  -t               toner save\n"
          "  -S LEVEL         scanned text: Off, Darker, Bold, Bolder\n"
          "  -B               skip blank pages\n"
          "  -d long|short    printer-assisted manual duplex\n"
          "  -n N             copies;  -u  uncollated\n"
          "  -U USER -T TITLE job user name and title\n"
          "  -G               preview: write each page's grey after the Scanned\n"
          "                   text step (-S, at -r) as PGM instead of a stream\n"
          "  -P WxH           with -G: box-filter each page down to WxH pixels\n",
          argv0);
}

typedef struct {
  FILE *fp;
  int kind; /* 4 = PBM, 5 = PGM, 6 = PPM */
  unsigned width, height, maxval;
} pnm_t;

static int pnm_token(FILE *fp, unsigned *value) {
  int c;
  unsigned v = 0;
  bool any = false;

  for (;;) {
    c = getc(fp);
    if (c == '#') {
      while (c != '\n' && c != EOF)
        c = getc(fp);
    } else if (!isspace(c)) {
      break;
    }
  }
  while (c != EOF && isdigit(c)) {
    v = v * 10u + (unsigned)(c - '0');
    any = true;
    c = getc(fp);
  }
  if (!any)
    return -1;
  *value = v;
  return 0; /* the single whitespace after the token has been consumed */
}

static int pnm_header(pnm_t *p) {
  int c = getc(p->fp);

  while (c != EOF && isspace(c))
    c = getc(p->fp);
  if (c == EOF)
    return 0;
  if (c != 'P')
    return -1;
  c = getc(p->fp);
  if (c != '4' && c != '5' && c != '6')
    return -1;
  p->kind = c - '0';
  if (pnm_token(p->fp, &p->width) || pnm_token(p->fp, &p->height))
    return -1;
  p->maxval = 1;
  if (p->kind != 4 && pnm_token(p->fp, &p->maxval))
    return -1;
  if (p->width == 0 || p->height == 0 || p->width > 20000 ||
      p->height > 20000 || p->maxval != (p->kind == 4 ? 1u : 255u))
    return -1;
  return 1;
}

static bool read_pnm_line(void *ctx, unsigned char *line) {
  pnm_t *p = ctx;
  size_t n = p->kind == 4   ? (p->width + 7u) / 8u
             : p->kind == 5 ? p->width
                            : 3u * (size_t)p->width;
  return fread(line, 1, n, p->fp) == n;
}

/*
 * Box filter (-P): the grey page (w x h) averaged down to ow x oh; each output
 * pixel is the rounded mean of the page pixels it covers (as the Android
 * app's Scanned text preview, print_jni.c shrink_grey).
 */
static bool shrink_grey(const uint8_t *grey, size_t w, size_t h, uint8_t *dst,
                        size_t ow, size_t oh) {
  uint32_t *sum = malloc(w * sizeof(*sum)); /* column sums of a band */

  if (sum == NULL)
    return false;
  for (size_t oy = 0; oy < oh; oy++) {
    size_t y0 = (size_t)((uint64_t)oy * h / oh);
    size_t y1 = (size_t)((uint64_t)(oy + 1) * h / oh);

    if (y1 <= y0) /* a page smaller than the preview */
      y1 = y0 + 1;
    memset(sum, 0, w * sizeof(*sum));
    for (size_t y = y0; y < y1; y++)
      for (size_t x = 0; x < w; x++)
        sum[x] += grey[y * w + x];
    for (size_t ox = 0; ox < ow; ox++) {
      size_t x0 = (size_t)((uint64_t)ox * w / ow);
      size_t x1 = (size_t)((uint64_t)(ox + 1) * w / ow);
      uint64_t total = 0, n;

      if (x1 <= x0)
        x1 = x0 + 1;
      for (size_t x = x0; x < x1; x++)
        total += sum[x];
      n = (uint64_t)(x1 - x0) * (y1 - y0);
      dst[oy * ow + ox] = (uint8_t)((total + n / 2) / n);
    }
  }
  free(sum);
  return true;
}

/*
 * Preview mode (-G): the page as delivered made grey as render_page makes it
 * for "Scanned text" (vendor weights on RGB, 1-bit black as 0), processed by
 * scantext_page at `level` (0: unchanged; bilevel pages are never processed,
 * as when printing) and written to stdout as a PGM of the same size, or of
 * ow x oh (-P, box filter) when ow > 0. Fed back with -S Off, the full-size
 * grey prints the same dots as the page with -S `level`.
 */
static bool preview_page(pnm_t *p, int xres, int level, size_t ow,
                         size_t oh) {
  size_t w = p->width, h = p->height;
  size_t bpl = p->kind == 4 ? (w + 7u) / 8u : p->kind == 5 ? w : 3u * w;
  unsigned char *line = malloc(bpl);
  uint8_t *grey = malloc(w * h), *out = grey;
  bool ok = false;

  if (line == NULL || grey == NULL) {
    fprintf(stderr, "ERROR: Out of memory for a %zux%zu page.\n", w, h);
    goto done;
  }
  for (size_t y = 0; y < h; y++) {
    uint8_t *g = grey + y * w;

    if (!read_pnm_line(p, line))
      goto done;
    if (p->kind == 4) {
      for (size_t x = 0; x < w; x++)
        g[x] = (line[x >> 3] >> (7u - (x & 7u))) & 1u ? 0 : 255;
    } else if (p->kind == 5) {
      memcpy(g, line, w);
    } else {
      for (size_t x = 0; x < w; x++) {
        const unsigned char *px = line + 3u * x;
        g[x] = (uint8_t)((74u * px[0] + 155u * px[1] + 27u * px[2]) >> 8);
      }
    }
  }
  if (level > 0 && p->kind != 4 &&
      !scantext_page(grey, (unsigned)w, (unsigned)h, w, xres, level)) {
    fprintf(stderr, "ERROR: Out of memory for Scanned text on a %zux%zu "
                    "page.\n", w, h);
    goto done;
  }
  if (ow > 0) {
    out = malloc(ow * oh);
    if (out == NULL || !shrink_grey(grey, w, h, out, ow, oh)) {
      fprintf(stderr, "ERROR: Out of memory for the preview.\n");
      goto done;
    }
  } else {
    ow = w;
    oh = h;
  }
  ok = printf("P5\n%zu %zu\n255\n", ow, oh) > 0 &&
       fwrite(out, 1, ow * oh, stdout) == ow * oh && fflush(stdout) == 0;
  if (!ok)
    fprintf(stderr, "ERROR: Cannot write the preview: %s\n", strerror(errno));

done:
  if (out != grey)
    free(out);
  free(line);
  free(grey);
  return ok;
}

int main(int argc, char *argv[]) {
  render_settings_t s;
  render_t render;
  ddst_out_t out;
  ddst_job_t job = {0};
  spool_t spool;
  pnm_t pnm = {0};
  int xres = 600, opt, status;
  double sheet_w = 0, sheet_h = 0;
  unsigned page_no = 0;
  unsigned preview_w = 0, preview_h = 0;
  bool ok = false, preview = false;

  render_settings_defaults(&s);
  job.username = getenv("USER");
  job.filename = "ddst-encode";
  while ((opt = getopt(argc, argv, "r:s:m:i:h:VNb:c:tS:Bd:n:uU:T:L:GP:")) !=
         -1) {
    bool good = true;
    switch (opt) {
    case 'r':
      xres = atoi(optarg);
      good = xres == 600 || xres == 1200;
      break;
    case 's':
      good = sscanf(optarg, "%lfx%lf", &sheet_w, &sheet_h) == 2;
      break;
    case 'm':
      good = render_set(&s, "MediaType", optarg);
      break;
    case 'i':
      good = render_set(&s, "InputSlot", optarg);
      break;
    case 'h':
      good = render_set(&s, "RicohHalftone", optarg);
      break;
    case 'b':
      good = render_set(&s, "RicohBrightness", optarg);
      break;
    case 'c':
      good = render_set(&s, "RicohContrast", optarg);
      break;
    case 'V':
      s.vendor_screens = true;
      break;
    case 'N':
      s.tone_correction = false;
      break;
    case 't':
      s.toner_save = true;
      break;
    case 'S':
      good = render_set(&s, "RicohScanText", optarg);
      break;
    case 'B':
      s.skip_blank = true;
      break;
    case 'd':
      s.duplex = true;
      s.tumble = !strcmp(optarg, "short");
      good = s.tumble || !strcmp(optarg, "long");
      break;
    case 'n':
      s.copies = atoi(optarg);
      good = s.copies >= 1 && s.copies <= 999;
      break;
    case 'u':
      s.collate = false;
      break;
    case 'L': { /* debug: print the tone curve for contrast,brightness */
      int c = 0, b = 0;
      uint8_t lut[256];
      if (sscanf(optarg, "%d,%d", &c, &b) != 2)
        return 2;
      ht_tone_curve(lut, c, b);
      for (int i = 0; i < 256; i++)
        printf("%d%c", lut[i], i == 255 ? '\n' : ' ');
      return 0;
    }
    case 'U':
      job.username = optarg;
      break;
    case 'T':
      job.filename = optarg;
      break;
    case 'G':
      preview = true;
      break;
    case 'P':
      good = sscanf(optarg, "%ux%u", &preview_w, &preview_h) == 2 &&
             preview_w > 0 && preview_h > 0 && preview_w <= 20000 &&
             preview_h <= 20000;
      break;
    default:
      good = false;
    }
    if (!good) {
      usage(argv[0]);
      return 2;
    }
  }
  pnm.fp = optind < argc ? fopen(argv[optind], "rb") : stdin;
  if (pnm.fp == NULL) {
    fprintf(stderr, "%s: %s\n", argv[optind], strerror(errno));
    return 1;
  }

  if (preview) {
    while ((status = pnm_header(&pnm)) == 1) {
      page_no++;
      if (!preview_page(&pnm, xres, s.scan_text, preview_w, preview_h)) {
        fprintf(stderr, "ddst-encode: page %u failed\n", page_no);
        status = -2;
        break;
      }
      fprintf(stderr, "page %u: %ux%u grey\n", page_no, pnm.width,
              pnm.height);
    }
    if (status == -1)
      fprintf(stderr, "ddst-encode: malformed input after page %u\n",
              page_no);
    else if (status == 0 && page_no == 0)
      fprintf(stderr, "ddst-encode: no pages\n");
    if (pnm.fp != stdin)
      fclose(pnm.fp);
    return status == 0 && page_no > 0 ? 0 : 1;
  }

  ddst_out_init(&out, ddst_stdio_write, stdout);
  job.timestamp = time(NULL);
  spool_init(&spool, &out, &job, s.copies, s.collate, s.duplex, s.skip_blank);
  render_init(&render, &s);

  while ((status = pnm_header(&pnm)) == 1) {
    render_geometry_t g;
    render_format_t format = pnm.kind == 4   ? RENDER_BILEVEL_BLACK1
                             : pnm.kind == 5 ? RENDER_GREY8
                                             : RENDER_RGB24;
    unsigned bpl = pnm.kind == 4   ? (pnm.width + 7u) / 8u
                   : pnm.kind == 5 ? pnm.width
                                   : 3u * pnm.width;
    double wpt = sheet_w > 0 ? sheet_w : pnm.width * 72.0 / xres;
    double hpt = sheet_h > 0 ? sheet_h : pnm.height * 72.0 / 600.0;
    ddst_image_t image;
    ddst_page_t page;

    page_no++;
    if (!render_geometry(wpt, hpt, xres, 600, &g) ||
        !render_page(&render, &g, format, pnm.width, pnm.height, bpl, 0, 0,
                     read_pnm_line, &pnm, spool_next_is_back(&spool), &image,
                     &page)) {
      fprintf(stderr, "ddst-encode: page %u failed\n", page_no);
      goto done;
    }
    if (!spool_add(&spool, &page, &image)) {
      ddst_image_free(&image);
      goto done;
    }
    fprintf(stderr, "page %u: %ux%u %s dots=%u jbig=%zu bytes\n", page_no,
            page.width, page.height, page.paper ? page.paper : "CUSTOM",
            (unsigned)image.dotcount, image.length);
    ddst_image_free(&image);
  }
  if (status < 0) {
    fprintf(stderr, "ddst-encode: malformed input after page %u\n", page_no);
    goto done;
  }
  if (page_no == 0) {
    fprintf(stderr, "ddst-encode: no pages\n");
    goto done;
  }
  ok = spool_finish(&spool) && fflush(stdout) == 0;

done:
  if (!ok)
    spool_abort(&spool);
  render_free(&render);
  spool_free(&spool);
  if (pnm.fp != stdin)
    fclose(pnm.fp);
  return ok ? 0 : 1;
}
