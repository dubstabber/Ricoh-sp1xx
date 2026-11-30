/*
 * rastertoricohddst - CUPS raster filter for Ricoh SP 110/111/112 series
 * (DDST, "image/Meihua") printers.
 *
 * Re-implements the Windows driver's print path (re/notes/print-stream.md):
 * vendor tone curve, halftone screens, toner save, real dot counts,
 * blank-page skipping, printer-assisted manual duplex and hardware copies.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "ddst.h"
#include "halftone.h"
#include "render.h"
#include "spool.h"

#include <cups/cups.h>
#include <cups/ppd.h>
#include <cups/raster.h>

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <unistd.h>

static volatile sig_atomic_t canceled = 0;

static void on_cancel(int sig) {
  (void)sig;
  canceled = 1;
}

static ppd_file_t *ppd;
static int num_options;
static cups_option_t *options;

/* Effective value of an option: job option, else marked PPD choice. */
static const char *option(const char *name, const char *fallback) {
  const char *value = cupsGetOption(name, num_options, options);
  ppd_choice_t *choice;

  if (value != NULL && *value != '\0')
    return value;
  if (ppd != NULL && (choice = ppdFindMarkedChoice(ppd, name)) != NULL)
    return choice->choice;
  return fallback;
}

static void read_settings(render_settings_t *s, const char *copies_arg) {
  const char *sides = cupsGetOption("sides", num_options, options);
  const char *collate = cupsGetOption("collate", num_options, options);
  const char *mdh =
      cupsGetOption("multiple-document-handling", num_options, options);
  const char *duplex = option("Duplex", "None");
  char *end;
  long copies;

  render_settings_defaults(s);
  render_set(s, "RicohHalftone", option("RicohHalftone", NULL));
  render_set(s, "RicohVendorScreens", option("RicohVendorScreens", NULL));
  render_set(s, "RicohTonerSave", option("RicohTonerSave", NULL));
  render_set(s, "RicohSkipBlankPages", option("RicohSkipBlankPages", NULL));
  render_set(s, "RicohBrightness", option("RicohBrightness", NULL));
  render_set(s, "RicohContrast", option("RicohContrast", NULL));
  render_set(s, "RicohToneCorrection", option("RicohToneCorrection", NULL));
  render_set(s, "RicohScanText", option("RicohScanText", NULL));
  if (!render_set(s, "MediaType", option("MediaType", NULL)))
    fprintf(stderr, "WARNING: Unknown media type, using plain/recycled.\n");
  render_set(s, "InputSlot", option("InputSlot", NULL));

  if (sides != NULL && *sides) {
    s->duplex = !strncmp(sides, "two-sided", 9);
    s->tumble = !strcmp(sides, "two-sided-short-edge");
  } else {
    s->duplex = !strcasecmp(duplex, "DuplexNoTumble") ||
                !strcasecmp(duplex, "DuplexTumble");
    s->tumble = !strcasecmp(duplex, "DuplexTumble");
  }
  /*
   * Same precedence as pdftopdf: an explicit collate option, then
   * sheet-collate, then multiple-document-handling, then the PPD choice
   * (which cupsMarkOptions already derives from the IPP attributes).
   */
  if (collate == NULL || *collate == '\0') {
    const char *sheet =
        cupsGetOption("sheet-collate", num_options, options);
    if (sheet != NULL && *sheet)
      collate = strcmp(sheet, "uncollated") ? "true" : "false";
    else if (mdh != NULL && *mdh)
      collate = strstr(mdh, "uncollated") ? "false" : "true";
    else
      collate = option("Collate", "True");
  }
  s->collate = strcasecmp(collate, "false") && strcasecmp(collate, "no") &&
               strcasecmp(collate, "off") && strcmp(collate, "0");

  errno = 0;
  copies = strtol(copies_arg, &end, 10);
  s->copies = (errno || end == copies_arg || *end || copies < 1) ? 1
              : copies > 999                                     ? 999
                                                                 : (int)copies;
}

static void report_page(unsigned number, int copies, void *ctx) {
  (void)ctx;
  fprintf(stderr, "PAGE: %u %d\n", number, copies);
}

/* Geometry from a CUPS raster page header. */
static bool header_geometry(const cups_page_header2_t *h, render_geometry_t *g) {
  double wpt = h->cupsPageSize[0] > 0 ? h->cupsPageSize[0] : h->PageSize[0];
  double hpt = h->cupsPageSize[1] > 0 ? h->cupsPageSize[1] : h->PageSize[1];

  if (wpt <= 0 || hpt <= 0) {
    wpt = h->cupsWidth * 72.0 / (h->HWResolution[0] ? h->HWResolution[0] : 600);
    hpt = h->cupsHeight * 72.0 / (h->HWResolution[1] ? h->HWResolution[1] : 600);
  }
  return render_geometry(wpt, hpt, (int)h->HWResolution[0],
                         (int)h->HWResolution[1], g);
}

/*
 * Where the raster's top-left corner sits on the sheet. Ghostscript's cups
 * device renders only the imageable area (cupsImagingBBox, from the PPD's
 * margins); other filters may send the whole page.
 */
static void raster_offset(const cups_page_header2_t *h, unsigned *ox,
                          unsigned *oy) {
  double left = h->cupsImagingBBox[0], top = h->cupsImagingBBox[3];
  double right = h->cupsImagingBBox[2], bottom = h->cupsImagingBBox[1];
  double page_h = h->cupsPageSize[1] > 0 ? h->cupsPageSize[1] : h->PageSize[1];
  double xres = h->HWResolution[0], yres = h->HWResolution[1];
  double expect_w, expect_h;

  *ox = *oy = 0;
  if (right <= left || top <= bottom) {
    left = h->ImagingBoundingBox[0];
    bottom = h->ImagingBoundingBox[1];
    right = h->ImagingBoundingBox[2];
    top = h->ImagingBoundingBox[3];
  }
  if (right <= left || top <= bottom || xres <= 0 || yres <= 0 || page_h <= 0)
    return;
  /* Only offset when the bitmap really is the imaging box. */
  expect_w = (right - left) * xres / 72.0;
  expect_h = (top - bottom) * yres / 72.0;
  if (h->cupsWidth > expect_w + 4 || h->cupsWidth + 4 < expect_w ||
      h->cupsHeight > expect_h + 4 || h->cupsHeight + 4 < expect_h)
    return;
  *ox = (unsigned)(left * xres / 72.0 + 0.5);
  *oy = (unsigned)((page_h - top) * yres / 72.0 + 0.5);
}

static render_format_t header_format(const cups_page_header2_t *h) {
  if (h->cupsColorOrder != CUPS_ORDER_CHUNKED)
    return RENDER_UNSUPPORTED;
  if (h->cupsBitsPerColor == 1 && h->cupsBitsPerPixel == 1) {
    if (h->cupsColorSpace == CUPS_CSPACE_K)
      return RENDER_BILEVEL_BLACK1;
    if (h->cupsColorSpace == CUPS_CSPACE_W ||
        h->cupsColorSpace == CUPS_CSPACE_SW)
      return RENDER_BILEVEL_WHITE1;
  }
  if (h->cupsBitsPerColor == 8 && h->cupsBitsPerPixel == 8) {
    if (h->cupsColorSpace == CUPS_CSPACE_K)
      return RENDER_INK8;
    if (h->cupsColorSpace == CUPS_CSPACE_W ||
        h->cupsColorSpace == CUPS_CSPACE_SW)
      return RENDER_GREY8;
  }
  if (h->cupsBitsPerColor == 8 && h->cupsBitsPerPixel == 24 &&
      (h->cupsColorSpace == CUPS_CSPACE_RGB ||
       h->cupsColorSpace == CUPS_CSPACE_SRGB ||
       h->cupsColorSpace == CUPS_CSPACE_ADOBERGB))
    return RENDER_RGB24;
  return RENDER_UNSUPPORTED;
}

typedef struct {
  cups_raster_t *raster;
  unsigned bytes_per_line;
} raster_source_t;

static bool read_line(void *ctx, unsigned char *line) {
  raster_source_t *src = ctx;

  if (canceled)
    return false;
  return cupsRasterReadPixels(src->raster, line, src->bytes_per_line) ==
         src->bytes_per_line;
}

int main(int argc, char *argv[]) {
  render_settings_t settings;
  render_t render;
  cups_raster_t *raster;
  cups_page_header2_t header;
  ddst_out_t out;
  ddst_job_t job = {0};
  spool_t spool;
  unsigned page_no = 0;
  int fd = STDIN_FILENO;
  bool ok = false, raster_job;
  struct sigaction sa;

  if (argc != 6 && argc != 7) {
    fprintf(stderr, "Usage: %s job-id user title copies options [file]\n",
            argv[0]);
    return 1;
  }

  memset(&sa, 0, sizeof(sa));
  sigemptyset(&sa.sa_mask);
  sa.sa_handler = on_cancel;
  sa.sa_flags = SA_RESTART; /* a cancel must not cut a page in half */
  sigaction(SIGTERM, &sa, NULL);
  signal(SIGPIPE, SIG_IGN);

  num_options = cupsParseOptions(argv[5], 0, &options);
  if (getenv("PPD") != NULL && (ppd = ppdOpenFile(getenv("PPD"))) != NULL) {
    ppdMarkDefaults(ppd);
    cupsMarkOptions(ppd, num_options, options);
  }
  read_settings(&settings, argv[4]);
  /* A raster document comes straight to us: argv[4] holds its copies. */
  raster_job = getenv("CONTENT_TYPE") != NULL &&
               !strcasecmp(getenv("CONTENT_TYPE"), "application/vnd.cups-raster");

  if (argc == 7 && (fd = open(argv[6], O_RDONLY)) < 0) {
    fprintf(stderr, "ERROR: Unable to open raster file: %s\n", strerror(errno));
    return 1;
  }
  raster = cupsRasterOpen(fd, CUPS_RASTER_READ);
  if (raster == NULL) {
    fprintf(stderr, "ERROR: Unable to open raster stream.\n");
    return 1;
  }

  ddst_out_init(&out, ddst_stdio_write, stdout);
  job.username = argv[2];
  job.filename = argv[3];
  job.timestamp = time(NULL);
  spool_init(&spool, &out, &job, settings.copies, settings.collate,
             settings.duplex, settings.skip_blank);
  spool.on_page = report_page;
  spool.cancel = &canceled;
  render_init(&render, &settings);

  while (!canceled && cupsRasterReadHeader2(raster, &header)) {
    render_geometry_t g;
    render_format_t format = header_format(&header);
    raster_source_t src = {raster, header.cupsBytesPerLine};
    ddst_image_t image = {0};
    ddst_page_t page;
    unsigned ox = 0, oy = 0;

    page_no++;
    if (page_no == 1 && header.NumCopies > 0 && !raster_job) {
      /*
       * With *cupsManualCopies False the copies left for the printer are in
       * NumCopies (1 when pdftopdf already made collated copies itself);
       * argv[4] still carries the job's total, so it must not be reused.
       */
      spool.copies = header.NumCopies > 999 ? 999 : (int)header.NumCopies;
      /*
       * Ghostscript leaves Collate at 0 and pwgtoraster copies the PPD default
       * even for sheet-collate=uncollated: the options decide (read_settings
       * already falls back to the PPD choice).
       */
      spool.collate = spool.copies > 1 && settings.collate;
    }
    if (format == RENDER_UNSUPPORTED || header.cupsWidth == 0 ||
        header.cupsHeight == 0 || header.cupsWidth > 20000 ||
        header.cupsHeight > 20000) {
      fprintf(stderr,
              "ERROR: Unsupported raster page %u: %ux%u, %u bits/colour, %u "
              "bits/pixel, colour space %d.\n",
              page_no, header.cupsWidth, header.cupsHeight,
              header.cupsBitsPerColor, header.cupsBitsPerPixel,
              header.cupsColorSpace);
      goto fail;
    }
    if (!header_geometry(&header, &g))
      goto fail;

    raster_offset(&header, &ox, &oy);
    fprintf(stderr, "INFO: Rendering page %u.\n", page_no);
    fprintf(stderr, "DEBUG: raster %ux%u at +%u+%u on a %ux%u sheet (%s)\n",
            header.cupsWidth, header.cupsHeight, ox, oy, g.width, g.height,
            g.paper ? g.paper : "CUSTOM");
    if (!render_page(&render, &g, format, header.cupsWidth, header.cupsHeight,
                     header.cupsBytesPerLine, ox, oy, read_line, &src,
                     spool_next_is_back(&spool), &image, &page)) {
      if (canceled)
        break;
      fprintf(stderr, "ERROR: Unable to render page %u.\n", page_no);
      goto fail;
    }
    if (!spool_add(&spool, &page, &image)) {
      ddst_image_free(&image);
      goto write_fail;
    }
    ddst_image_free(&image);
  }

  if (canceled) {
    fprintf(stderr, "INFO: Job canceled.\n");
    spool_abort(&spool);
    fflush(stdout);
    ok = true;
    goto cleanup;
  }
  if (page_no == 0) {
    fprintf(stderr, "ERROR: No pages found in raster stream.\n");
    goto fail;
  }
  if (settings.duplex && page_no > 1)
    fprintf(stderr, "INFO: Two-sided: after the front sides the printer "
                    "waits. Put all printed sheets back, turned over like a "
                    "book page, and press Start.\n");
  if (!spool_finish(&spool) || fflush(stdout) != 0)
    goto write_fail;
  if (canceled)
    fprintf(stderr, "INFO: Job canceled.\n");
  if (!spool.started)
    fprintf(stderr, "INFO: All pages were blank; nothing was printed.\n");
  ok = true;
  goto cleanup;

write_fail:
  fprintf(stderr, "ERROR: Unable to write print data: %s\n", strerror(errno));
fail:
  spool_abort(&spool);
  fflush(stdout);

cleanup:
  render_free(&render);
  spool_free(&spool);
  cupsRasterClose(raster);
  if (fd != STDIN_FILENO)
    close(fd);
  cupsFreeOptions(num_options, options);
  if (ppd)
    ppdClose(ppd);
  return ok ? 0 : 1;
}
