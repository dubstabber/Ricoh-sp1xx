/*
 * Printer status and supplies for Ricoh SP 110/111/112 series printers.
 *
 * Status codes come from the 94 status records of the vendor monitor
 * (RXEG_STMON.exe 0x431690); the texts here are our own wording.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "status.h"

#include <ctype.h>
#include <stdlib.h>
#include <string.h>

#define D_PAPER                                                               \
  "Load paper if the tray is empty. For a misfeed, check the paper tray, "    \
  "open the indicated cover and remove any jammed paper, then press Start."
#define D_STOP_START                                                          \
  "Press Stop (Job Reset) to cancel the job or Start to continue printing."
#define D_TONER_EMPTY                                                         \
  "Open the indicated cover and replace the print cartridge."
#define D_SERVICE                                                             \
  "The printer reports a fault. Switch it off and on again; if the error "    \
  "comes back, contact service."
#define D_WAIT_FW "Do not switch the printer off."

static const ricoh_code_t codes[] = {
    /* idle */
    {100001, RS_OK, 0, "Ready", ""},
    {100035, RS_OK, 0, "Ready", ""},
    {100010, RS_OK, 0, "Energy Saver Mode 1", "Standing by in energy saver mode."},
    {100011, RS_OK, 0, "Energy Saver Mode 2", "Standing by in energy saver mode."},
    /* busy */
    {100003, RS_BUSY, 0, "Warming up...", ""},
    {100006, RS_BUSY, 0, "Cancelling job...", ""},
    {100013, RS_BUSY, 0, "Printing...", ""},
    {100014, RS_BUSY, 0, "Printing report...", ""},
    {100015, RS_BUSY, 0, "Printing fax...", ""},
    {100017, RS_BUSY, 0, "Transmitting fax...", ""},
    {100018, RS_BUSY, 0, "Scanning...", ""},
    {100019, RS_BUSY, 0, "Dialing...", ""},
    {100021, RS_BUSY, 0, "On hook", ""},
    {100022, RS_BUSY, 0, "Telephone in use", ""},
    {100023, RS_BUSY, 0, "Receiving fax...", ""},
    {100026, RS_BUSY, 0, "Initializing...", ""},
    {100028, RS_BUSY, 0, "Scanning...", ""},
    {100029, RS_BUSY, 0, "Copying...", ""},
    {100031, RS_BUSY, 0, "Waiting to redial...", ""},
    {100040, RS_BUSY, 0, "Downloading controller firmware...", D_WAIT_FW},
    {100041, RS_BUSY, 0, "Updating controller firmware...", D_WAIT_FW},
    {100042, RS_WARNING, RR_OTHER, "Controller firmware updated",
     "Switch the printer off and on again."},
    {100043, RS_ERROR, RR_OTHER, "Controller firmware update failed",
     "Update the controller firmware again."},
    {100044, RS_BUSY, 0, "Downloading engine firmware...", D_WAIT_FW},
    {100045, RS_BUSY, 0, "Updating engine firmware...", D_WAIT_FW},
    {100046, RS_WARNING, RR_OTHER, "Engine firmware updated",
     "Switch the printer off and on again."},
    {100047, RS_ERROR, RR_OTHER, "Engine firmware update failed",
     "Update the engine firmware again."},
    /* paper */
    {101012, RS_ERROR, RR_MEDIA_MISMATCH, "Paper size mismatch", D_STOP_START},
    {101013, RS_ERROR, RR_MEDIA_MISMATCH, "Paper size error",
     "Load paper of the correct size, then press Start."},
    {101015, RS_ERROR, RR_MEDIA_EMPTY, "Out of paper / misfeed", D_PAPER},
    {101016, RS_ERROR, RR_MEDIA_MISMATCH, "Paper type mismatch", D_STOP_START},
    {101018, RS_ERROR, RR_MEDIA_JAM, "Misfeed in the ADF",
     "Open the indicated cover and remove the paper."},
    {101019, RS_ERROR, RR_MEDIA_EMPTY, "Out of paper / misfeed", D_PAPER},
    {101020, RS_ERROR, RR_MEDIA_JAM, "Misfeed in the ADF",
     "Open the indicated cover and remove the paper."},
    /* covers, toner, cartridge */
    {102003, RS_ERROR, RR_COVER_OPEN, "Cover open",
     "Close the indicated cover."},
    {102012, RS_WARNING, RR_TONER_LOW, "Toner almost empty",
     "Prepare a new print cartridge."},
    {102016, RS_ERROR, RR_TONER_EMPTY, "Out of toner", D_TONER_EMPTY},
    {102037, RS_ERROR, RR_TONER_EMPTY, "Out of toner", D_TONER_EMPTY},
    {102035, RS_ERROR, RR_CARTRIDGE_MISSING, "Print cartridge not detected",
     "Open the indicated cover and check that the print cartridge is "
     "installed correctly."},
    /*
     * Ricoh only says "turn it over ... in the appropriate direction with the
     * blank side facing up". What matters: the same edge must lead in both
     * passes (back sides are not rotated for long-edge binding), the last
     * sheet goes back too (odd page counts get a blank back), and nothing
     * else may be fed first. Verified with a sheet turned like a book page.
     */
    {102036, RS_WARNING, RR_MANUAL_DUPLEX, "Turn the paper over",
     "Front sides are printed. Take out all printed sheets in the order they "
     "came out (the last one too), turn the stack over like a page of a book "
     "so the blank sides "
     "face up, and put it back in the paper tray with the edge that came out "
     "first going in first, with no other paper in the tray. Then press "
     "Start."},
    {102038, RS_ERROR, RR_OUTPUT_COVER, "Open the front cover",
     "Open the indicated cover."},
    /* fax and other job errors */
    {102039, RS_ERROR, RR_MEDIA_MISMATCH, "Cannot print fax",
     "Change the paper size."},
    {102040, RS_ERROR, RR_MEDIA_MISMATCH, "Cannot print report",
     "Change the paper size."},
    {102041, RS_ERROR, RR_OTHER, "Fax: failed to connect", ""},
    {102042, RS_ERROR, RR_OTHER, "Fax: dial failed", ""},
    {102043, RS_ERROR, RR_OTHER, "Fax: transmission error", ""},
    {102044, RS_ERROR, RR_OTHER, "Fax: reception error", ""},
    {102045, RS_ERROR, RR_MEMORY, "Fax memory overflow", ""},
    {102046, RS_ERROR, RR_MEMORY, "Fax reception memory overflow", ""},
    {102048, RS_ERROR, RR_OTHER, "Printing cancelled", "I/O timeout."},
    {102052, RS_ERROR, RR_OTHER, "Scanner disconnected", ""},
    {102084, RS_WARNING, RR_COOLING, "Engine cooling down",
     "Printing continues in a while."},
    /* memory */
    {104028, RS_ERROR, RR_MEMORY, "Memory overflow",
     "The printer ran out of memory and cancelled the job."},
    {104029, RS_ERROR, RR_MEMORY, "Memory full", D_STOP_START},
    /* service calls 104030..104050 */
    {104030, RS_SERVICE, RR_SERVICE, "Service call SC202", D_SERVICE},
    {104031, RS_SERVICE, RR_SERVICE, "Service call SC203", D_SERVICE},
    {104032, RS_SERVICE, RR_SERVICE, "Service call SC204", D_SERVICE},
    {104033, RS_SERVICE, RR_SERVICE, "Service call SC220", D_SERVICE},
    {104034, RS_SERVICE, RR_SERVICE, "Service call SC491", D_SERVICE},
    {104035, RS_SERVICE, RR_SERVICE, "Service call SC500", D_SERVICE},
    {104036, RS_SERVICE, RR_SERVICE, "Service call SC541", D_SERVICE},
    {104037, RS_SERVICE, RR_SERVICE, "Service call SC542", D_SERVICE},
    {104038, RS_SERVICE, RR_SERVICE, "Service call SC543", D_SERVICE},
    {104039, RS_SERVICE, RR_SERVICE, "Service call SC544", D_SERVICE},
    {104040, RS_SERVICE, RR_SERVICE, "Service call SC545", D_SERVICE},
    {104041, RS_SERVICE, RR_SERVICE, "Service call SC559", D_SERVICE},
    {104042, RS_SERVICE, RR_SERVICE, "Service call SC688", D_SERVICE},
    {104043, RS_SERVICE, RR_SERVICE, "Service call SC669", D_SERVICE},
    {104044, RS_SERVICE, RR_SERVICE, "Service call SC101", D_SERVICE},
    {104045, RS_SERVICE, RR_SERVICE, "Service call SC650", D_SERVICE},
    {104046, RS_SERVICE, RR_SERVICE, "Service call SC871", D_SERVICE},
    {104047, RS_SERVICE, RR_SERVICE, "Service call SC828", D_SERVICE},
    {104048, RS_SERVICE, RR_SERVICE, "Service call SC670", D_SERVICE},
    {104049, RS_SERVICE, RR_SERVICE, "Service call SC587", D_SERVICE},
    {104050, RS_SERVICE, RR_SERVICE, "Service call SC560", D_SERVICE},
};

const ricoh_code_t *ricoh_status_describe(long code) {
  for (size_t i = 0; i < sizeof(codes) / sizeof(codes[0]); i++)
    if (codes[i].code == code)
      return &codes[i];
  return NULL;
}

const char *ricoh_severity_name(ricoh_severity_t s) {
  static const char *names[] = {"ok",    "busy",    "info",   "warning",
                                "error", "service", "offline"};
  return (unsigned)s < sizeof(names) / sizeof(names[0]) ? names[s] : "offline";
}

long ricoh_status_parse_code(const char *reply, size_t length) {
  long code = -1;

  for (size_t i = 0; i + 11 <= length; i++) {
    long v = 0;
    size_t k;

    if (memcmp(reply + i, "CODE=", 5) != 0)
      continue;
    if (i > 0 && isalnum((unsigned char)reply[i - 1]))
      continue;
    for (k = 0; k < 6; k++) {
      unsigned char c = (unsigned char)reply[i + 5 + k];
      if (!isdigit(c))
        break;
      v = v * 10 + (c - '0');
    }
    if (k != 6 || (i + 11 < length && isdigit((unsigned char)reply[i + 11])))
      return -1; /* truncated or malformed */
    if (code >= 0 && code != v)
      return -1; /* conflicting codes */
    code = v;
  }
  return code;
}

void ricoh_status_toner(int band, ricoh_status_t *st) {
  st->toner_band = band;
  st->toner_percent = -1;
  st->toner_text[0] = '\0';
  if (band >= 2 && band <= 10) {
    int lo = band * 10 - 9, hi = band * 10;
    st->toner_percent = (lo - 1 + hi) / 2; /* 2 -> 15, 10 -> 95 */
    snprintf(st->toner_text, sizeof(st->toner_text), "%d-%d%%", lo, hi);
  } else if (band == 1) {
    st->toner_percent = 5; /* 1-10 %: lets CUPS raise its low warning */
    snprintf(st->toner_text, sizeof(st->toner_text), "Almost empty");
  } else if (band == 0) {
    /* The vendor tool shows "Empty"; confirmed only with a toner code. */
    snprintf(st->toner_text, sizeof(st->toner_text), "Empty");
  }
}

static int get_byte(ricoh_dev_t *dev, uint8_t request) {
  unsigned char b[1];
  return proto_get(dev, request, 0, b, 1) >= 1 ? b[0] : -1;
}

int ricoh_status_query(ricoh_dev_t *dev, ricoh_status_t *st, bool full,
                       ricoh_class_t klass) {
  char reply[1024];
  unsigned char toner[8];
  const ricoh_code_t *d;
  int n;

  memset(st, 0, sizeof(*st));
  st->code = -1;
  st->toner_band = st->toner_percent = -1;
  st->paper_size = st->paper_type = st->destination = -1;
  st->total_count = -1;

  n = proto_get(dev, 0x09, 0, reply, sizeof(reply));
  if (n <= 0) {
    st->severity = RS_OFFLINE;
    st->title = "Printer not responding";
    st->detail = "Check that the printer is switched on and the USB cable "
                 "is connected.";
    return n < 0 ? n : LIBUSB_ERROR_IO;
  }
  st->code = ricoh_status_parse_code(reply, (size_t)n);
  if (st->code < 0 && n >= 11) {
    /* The vendor tool simply takes bytes 5..10. */
    char digits[7];
    memcpy(digits, reply + 5, 6);
    digits[6] = '\0';
    if (strspn(digits, "0123456789") == 6)
      st->code = strtol(digits, NULL, 10);
  }

  if (proto_get(dev, 0x95, 0, toner, sizeof(toner)) >= 8)
    ricoh_status_toner((int16_t)(toner[6] | (toner[7] << 8)), st);

  /*
   * Vendor gauge rules for every caller (CUPS markers, watch, status): SF
   * hides the gauge when 0xCD = 1, the others when 0xD3 = 0, and nothing is
   * shown while the paper-size register (0xA4) reads 0.
   */
  st->paper_size = get_byte(dev, 0xA4);
  if (klass == CLASS_SF)
    st->toner_hidden = get_byte(dev, 0xCD) == 1;
  else
    st->toner_hidden = get_byte(dev, 0xD3) == 0;
  if (st->paper_size == 0)
    st->toner_hidden = true;

  if (full) {
    unsigned char counters[64];
    st->paper_type = get_byte(dev, 0xA5);
    st->destination = get_byte(dev, 0xCF);
    if (proto_get(dev, 0xC1, 0, counters, sizeof(counters)) >= 64)
      st->total_count = (long)((uint32_t)counters[60] |
                               ((uint32_t)counters[61] << 8) |
                               ((uint32_t)counters[62] << 16) |
                               ((uint32_t)counters[63] << 24));
  }

  st->valid = st->code >= 0 && st->code != 100007;
  if ((d = ricoh_status_describe(st->code)) != NULL) {
    st->severity = d->severity;
    st->title = d->title;
    st->detail = d->detail;
    st->reasons = d->reasons;
  } else if (!st->valid) {
    st->severity = RS_OFFLINE;
    st->title = "Status unavailable";
    st->detail = "";
  } else {
    st->severity = RS_INFO;
    st->title = "Unknown printer status";
    st->detail = "";
  }
  if (st->code == 102035)
    st->toner_hidden = true;
  if (st->reasons & RR_TONER_EMPTY) {
    st->toner_percent = 0;
    snprintf(st->toner_text, sizeof(st->toner_text), "Empty");
  }
  if (st->toner_band == 1 && !st->toner_hidden)
    st->reasons |= RR_TONER_LOW;
  return 0;
}

static const struct {
  unsigned bit;
  const char *keyword;
} reason_names[] = {
    {RR_COVER_OPEN, "cover-open-error"},
    {RR_MEDIA_EMPTY, "media-empty-error"},
    {RR_MEDIA_JAM, "media-jam-error"},
    {RR_TONER_LOW, "toner-low-warning"},
    {RR_TONER_EMPTY, "toner-empty-error"},
    {RR_CARTRIDGE_MISSING, "marker-supply-missing-error"},
    {RR_MEDIA_MISMATCH, "media-needed-error"},
    {RR_MANUAL_DUPLEX, "com.ricoh-flip-stack-report"},
    {RR_SERVICE, "com.ricoh-service-call-error"},
    {RR_MEMORY, "com.ricoh-memory-error"},
    {RR_OTHER, "other-error"},
    {RR_OUTPUT_COVER, "com.ricoh-open-front-cover-error"},
    {RR_COOLING, "com.ricoh-cooling-report"},
};

void ricoh_status_report_cups(const ricoh_status_t *st, ricoh_status_t *prev,
                              FILE *out) {
  int pct, band;

  if (st == NULL || !st->valid) {
    /* Unknown readings keep the previous fault reasons. */
    if (prev->toner_percent != -1 || prev->toner_band != -1)
      fprintf(out, "ATTR: marker-colors=#000000 marker-names=Toner "
                   "marker-types=toner marker-levels=-1 "
                   "marker-message=\"Toner level unavailable\"\n");
    prev->toner_percent = -1;
    prev->toner_band = -1;
    return;
  }
  /* The vendor rules hide the gauge, e.g. without a cartridge. */
  pct = st->toner_hidden ? -1 : st->toner_percent;
  band = st->toner_hidden ? -1 : st->toner_band;
  if (pct != prev->toner_percent || band != prev->toner_band) {
    if (pct < 0 && band < 0)
      fprintf(out, "ATTR: marker-colors=#000000 marker-names=Toner "
                   "marker-types=toner marker-levels=-1 "
                   "marker-message=\"Toner level unavailable\"\n");
    else
      fprintf(out,
              "ATTR: marker-colors=#000000 marker-names=Toner "
              "marker-types=toner marker-low-levels=10 "
              "marker-high-levels=100 marker-levels=%d "
              "marker-message=\"%s\"\n",
              pct, st->toner_text[0] ? st->toner_text : "Toner level unknown");
  }
  for (size_t i = 0; i < sizeof(reason_names) / sizeof(reason_names[0]); i++) {
    unsigned bit = reason_names[i].bit;
    bool now = st->reasons & bit, before = prev->reasons & bit;
    if (now != before || !prev->valid)
      fprintf(out, "STATE: %c%s\n", now ? '+' : '-', reason_names[i].keyword);
  }
  if (!prev->valid || st->code != prev->code) {
    bool alert = st->severity >= RS_WARNING && st->severity <= RS_SERVICE;
    bool was_alert = prev->valid && prev->severity >= RS_WARNING &&
                     prev->severity <= RS_SERVICE;
    if (alert)
      fprintf(out, "INFO: %s\n", st->title);
    else if (was_alert) /* replace the stale error text */
      fprintf(out, "INFO: %s\n", st->severity == RS_BUSY
                                     ? "Sending data to printer."
                                     : st->title);
    fprintf(out, "DEBUG: Printer status CODE=%06ld (%s)\n", st->code,
            st->title);
  }
  *prev = *st;
  prev->toner_percent = pct; /* what CUPS was told */
  prev->toner_band = band;
}
