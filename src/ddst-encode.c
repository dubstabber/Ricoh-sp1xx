/*
 * ddst-encode - encode Netpbm pages (PBM/PGM/PPM, raw) into a Ricoh DDST
 * print stream. Useful for testing and for printing without CUPS:
 *
 *   gs -q -sDEVICE=pgmraw -r600 -o - doc.pdf | ddst-encode -p A4 > /dev/usb/lp0
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "ddst.h"
#include "render.h"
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
          "  -U USER -T TITLE job user name and title\n",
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
  bool ok = false;

  render_settings_defaults(&s);
  job.username = getenv("USER");
  job.filename = "ddst-encode";
  while ((opt = getopt(argc, argv, "r:s:m:i:h:VNb:c:tS:Bd:n:uU:T:L:")) != -1) {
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
