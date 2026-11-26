/*
 * Printer settings of Ricoh SP 110/111/112 series printers (the Smart
 * Organizing Monitor's "Printer Configuration" and "Paper Size / Type"
 * dialogs), see re/notes/status-monitor-protocol.md sections 5.2 and 6.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_SETTINGS_H
#define RICOH_SETTINGS_H

#include "proto.h"

typedef enum { ST_BOOL, ST_INT, ST_ENUM, ST_STRING } setting_type_t;

typedef struct {
  int value;
  const char *label;
} setting_choice_t;

#define MODELS_ALL 7u
#define MODEL_BIT(k) (1u << (k))

typedef struct {
  const char *name, *group, *label, *unit, *help;
  setting_type_t type;
  uint8_t request; /* vendor request (GET and SET) */
  uint8_t length;  /* payload length of the request */
  uint8_t offset;  /* field offset in the payload */
  uint8_t width;   /* 1, 2 (u16 LE) or string size */
  int bias;        /* stored = value + bias */
  int min, max;
  const setting_choice_t *choices;
  int nchoices;
  unsigned models;  /* MODEL_BIT(CLASS_*) */
  bool needs_ready; /* GET 0xD2 first, like the vendor tool */
} setting_t;

typedef struct {
  bool valid;
  long number;
  char text[48];
} setting_value_t;

const setting_t *settings_all(int *count);
const setting_t *settings_find(const char *name);
bool settings_applies(const setting_t *s, ricoh_class_t klass);

/*
 * Effective range/read-only flag for a destination (EU limits; an unknown
 * destination gets the most restrictive limits).
 */
void settings_limits(const setting_t *s, int destination, int *min, int *max,
                     bool *read_only);

/* Whether an enum value is offered for this destination (copy ratios). */
bool settings_choice_allowed(const setting_t *s, int destination, int value);

/* Read every setting that applies to the model. `out` has count entries. */
int settings_read(ricoh_dev_t *dev, ricoh_class_t klass,
                  setting_value_t *out);

#define SETTINGS_EINVAL 1 /* validation failed, message in `err` */

/*
 * Write name=value pairs (values as numbers, booleans or choice labels).
 * Validates everything before sending anything, then writes every register
 * of each affected group in the vendor utility's order. Returns 0,
 * SETTINGS_EINVAL with a message in `err`, or a negative libusb error.
 */
int settings_write(ricoh_dev_t *dev, ricoh_class_t klass, int destination,
                   int n, const char *const *names, const char *const *values,
                   char *err, size_t err_size);

/* Names for the tray paper codes (reads accept the vendor's aliases). */
const char *settings_paper_size_name(int code);
const char *settings_paper_type_name(int code);

#endif
