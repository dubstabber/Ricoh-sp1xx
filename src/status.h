/*
 * Printer status and supplies for Ricoh SP 110/111/112 series printers
 * (re/notes/status-monitor-protocol.md, sections 4 and 5).
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_STATUS_H
#define RICOH_STATUS_H

#include "proto.h"

#include <stdio.h>

typedef enum {
  RS_OK,      /* ready / energy saver */
  RS_BUSY,    /* printing, warming up, copying ... */
  RS_INFO,    /* status the driver does not know */
  RS_WARNING, /* toner low, overheat pause */
  RS_ERROR,   /* needs user action */
  RS_SERVICE, /* service call (SCnnn) */
  RS_OFFLINE, /* no answer */
} ricoh_severity_t;

/* CUPS printer-state-reasons this driver may set (bit mask). */
enum {
  RR_COVER_OPEN = 1u << 0,
  RR_MEDIA_EMPTY = 1u << 1, /* out of paper or misfeed */
  RR_MEDIA_JAM = 1u << 2,   /* ADF misfeed */
  RR_TONER_LOW = 1u << 3,
  RR_TONER_EMPTY = 1u << 4,
  RR_CARTRIDGE_MISSING = 1u << 5,
  RR_MEDIA_MISMATCH = 1u << 6,
  RR_MANUAL_DUPLEX = 1u << 7, /* waiting for the stack to be turned over */
  RR_SERVICE = 1u << 8,
  RR_MEMORY = 1u << 9,
  RR_OTHER = 1u << 10,
  RR_OUTPUT_COVER = 1u << 11,
  RR_COOLING = 1u << 12,
};

typedef struct {
  long code;
  ricoh_severity_t severity;
  unsigned reasons;
  const char *title;
  const char *detail;
} ricoh_code_t;

typedef struct {
  bool valid;         /* a status code was read */
  long code;          /* six-digit status code, -1 if unknown */
  ricoh_severity_t severity;
  const char *title;  /* English UI text */
  const char *detail; /* English explanation, may be "" */
  unsigned reasons;   /* RR_* */

  int toner_band;      /* raw band 0..10, -1 when unread */
  int toner_percent;   /* midpoint percentage, -1 unknown */
  bool toner_hidden;   /* the vendor tool would show "**" */
  char toner_text[32]; /* e.g. "31-40%" */

  /* Filled by a full query only (-1 when unread). */
  int paper_size; /* raw 0xA4 code */
  int paper_type; /* raw 0xA5 code */
  long total_count;
  int destination;
} ricoh_status_t;

/* Description of a status code (NULL if unknown). */
const ricoh_code_t *ricoh_status_describe(long code);

/*
 * Read the status code and toner level. With `full`, also the tray paper
 * settings, total counter and the vendor toner-gauge rules (needs the
 * model class). Returns 0 or a negative libusb error.
 */
int ricoh_status_query(ricoh_dev_t *dev, ricoh_status_t *st, bool full,
                       ricoh_class_t klass);

/* Decode a "CODE=nnnnnn" reply; -1 if absent or malformed. */
long ricoh_status_parse_code(const char *reply, size_t length);

/* Map a toner band to percent/text. */
void ricoh_status_toner(int band, ricoh_status_t *st);

/*
 * Emit CUPS STATE:/ATTR: lines for a status (NULL = could not read) when it
 * differs from *prev, then update *prev.
 */
void ricoh_status_report_cups(const ricoh_status_t *st, ricoh_status_t *prev,
                              FILE *out);

const char *ricoh_severity_name(ricoh_severity_t s);

#endif
