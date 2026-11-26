/*
 * Printer settings of Ricoh SP 110/111/112 series printers.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "settings.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#define N(a) ((int)(sizeof(a) / sizeof((a)[0])))
#define PLAIN MODEL_BIT(CLASS_PLAIN)
#define SU MODEL_BIT(CLASS_SU)
#define SF MODEL_BIT(CLASS_SF)

/* 0xA4 values written by the vendor tool (dialog 308 order). */
static const setting_choice_t paper_sizes[] = {
    {12, "Letter (8.5 x 11 in)"},  {2, "A4 (210 x 297 mm)"},
    {3, "B5 JIS (182 x 257 mm)"},  {4, "A5 (148 x 210 mm)"},
    {11, "Legal (8.5 x 14 in)"},   {21, "Executive (7.25 x 10.5 in)"},
    {32, "A6 (105 x 148 mm)"},     {19, "B6 JIS (128 x 182 mm)"},
    {46, "5.5 x 8.5 in"},          {42, "8 x 13 in"},
    {43, "8.5 x 13 in"},           {40, "8.25 x 13 in"},
    {51, "16K (197 x 273 mm)"},    {17, "16K (195 x 270 mm)"},
    {52, "16K (184 x 260 mm)"},    {31, "Custom paper size"},
};

/* Codes the printer may report for the same size (orientation pairs). */
static const struct {
  int read, canonical;
} paper_aliases[] = {{14, 12}, {6, 2}, {7, 3}, {34, 3}, {8, 4},
                     {20, 19}, {47, 46}};

static const setting_choice_t paper_types[] = {
    {20, "Thin"}, {0, "Plain"}, {7, "Thick"}, {12, "Recycled"}};

static const setting_choice_t units[] = {{0, "mm"}, {1, "inch"}};

static const setting_choice_t auto_continue[] = {
    {0, "Off"}, {1, "0 sec"}, {2, "10 sec"}, {3, "30 sec"}};

static const setting_choice_t io_timeout[] = {
    {0, "Off"}, {1, "15 sec"}, {2, "60 sec"}, {3, "300 sec"}};

static const setting_choice_t copy_ratios[] = {
    {0, "200%"},
    {1, "155% (Half Letter -> Legal)"},
    {2, "141% (A5 -> A4)"},
    {3, "129% (Half Letter -> Letter)"},
    {4, "122% (A5 -> B5 JIS)"},
    {5, "100%"},
    {6, "93%"},
    {7, "82% (B5 JIS -> A5)"},
    {8, "78% (Legal -> Letter)"},
    {9, "71% (A4 -> A5)"},
    {10, "65% (Letter -> Half Letter)"},
    {11, "50%"},
    {12, "Zoom (use Zoom setting)"},
};

#define BOOL(nm, grp, lbl, req, mdl, rdy, hlp)                                \
  {nm, grp, lbl, NULL, hlp, ST_BOOL, req, 1, 0, 1, 0, 0, 1, NULL, 0, mdl, rdy}
#define ENUM(nm, grp, lbl, req, len, off, w, tab, mdl, hlp)                   \
  {nm, grp, lbl, NULL, hlp, ST_ENUM, req, len, off, w, 0, 0, 0, tab, N(tab), mdl, false}

static const setting_t settings[] = {
    ENUM("paper_size", "Paper", "Paper size", 0xA4, 1, 0, 1, paper_sizes,
         MODELS_ALL, "Size of the paper loaded in the tray."),
    ENUM("paper_type", "Paper", "Paper type", 0xA5, 1, 0, 1, paper_types,
         MODELS_ALL, "Type of the paper loaded in the tray."),

    ENUM("custom_unit", "System", "Custom size unit", 0xA6, 5, 0, 1, units,
         MODELS_ALL, NULL),
    {"custom_width", "System", "Custom size width", "mm or 1/100 in",
     "90-216 mm, or 354-850 (3.54-8.50 in) when the unit is inch.", ST_INT,
     0xA6, 5, 1, 2, 0, 90, 850, NULL, 0, MODELS_ALL, false},
    {"custom_length", "System", "Custom size length", "mm or 1/100 in",
     "148-356 mm, or 583-1402 (5.83-14.02 in) when the unit is inch.", ST_INT,
     0xA6, 5, 3, 2, 0, 148, 1402, NULL, 0, MODELS_ALL, false},
    {"registration_horizontal", "System", "Registration: horizontal", NULL,
     "Shifts the print position (-6..+6); print a test sheet to check.",
     ST_INT, 0xBC, 4, 0, 1, 6, -6, 6, NULL, 0, MODELS_ALL, true},
    {"registration_vertical", "System", "Registration: vertical", NULL, NULL,
     ST_INT, 0xBC, 4, 1, 1, 6, -6, 6, NULL, 0, MODELS_ALL, true},
    BOOL("energy_saver_1", "System", "Energy Saver Mode 1", 0xAB, MODELS_ALL,
         false, NULL),
    BOOL("energy_saver_2", "System", "Energy Saver Mode 2", 0xAC, MODELS_ALL,
         false, NULL),
    {"energy_saver_2_timer", "System", "Energy Saver Mode 2 timer", "min",
     NULL, ST_INT, 0xAD, 1, 0, 1, 0, 1, 240, NULL, 0, MODELS_ALL, false},
    BOOL("low_humidity", "System", "Low Humidity Mode", 0xBD, MODELS_ALL, true,
         "Improves printing in dry conditions."),
    {"image_density", "System", "Image density", NULL,
     "Printer-side density adjustment, -3 (light) .. +3 (dark).", ST_INT, 0xBE,
     1, 0, 1, 3, -3, 3, NULL, 0, MODELS_ALL, true},
    BOOL("fixed_usb_port", "System", "Fixed USB Port", 0xAF, MODELS_ALL, false,
         "Keep the same USB identity on every computer."),

    BOOL("sub_paper_size", "Printer", "Sub Paper Size", 0xB4, PLAIN | SU,
         false, "Accept Letter for A4 jobs and vice versa."),
    ENUM("auto_continue", "Printer", "Auto Continue", 0xB5, 1, 0, 1,
         auto_continue, PLAIN | SU,
         "Continue automatically after a paper size/type mismatch."),
    ENUM("io_timeout", "Printer", "I/O Time Out", 0xB6, 2, 0, 2, io_timeout,
         PLAIN | SU, "How long the printer waits for the rest of a job."),

    BOOL("copy_toner_save", "Copy", "Toner Save (copies)", 0xB2, SU, false,
         NULL),
    ENUM("copy_ratio", "Copy", "Reduce / Enlarge", 0xA8, 1, 0, 1, copy_ratios,
         SU, NULL),
    {"copy_zoom", "Copy", "Zoom", "%", "25-400 %, used when Reduce / Enlarge "
     "is set to Zoom.", ST_INT, 0xBA, 2, 0, 2, 0, 25, 400, NULL, 0, SU, false},

    {"fax_own_name", "Fax", "Own name", NULL, "Up to 20 characters.",
     ST_STRING, 0xBF, 21, 0, 21, 0, 0, 20, NULL, 0, SF, false},
    {"fax_own_number", "Fax", "Own fax number", NULL, "Up to 20 characters.",
     ST_STRING, 0xC0, 21, 0, 21, 0, 0, 20, NULL, 0, SF, false},
};

const setting_t *settings_all(int *count) {
  *count = N(settings);
  return settings;
}

const setting_t *settings_find(const char *name) {
  for (int i = 0; i < N(settings); i++)
    if (!strcmp(settings[i].name, name))
      return &settings[i];
  return NULL;
}

bool settings_applies(const setting_t *s, ricoh_class_t k) {
  return (s->models & MODEL_BIT(k)) != 0;
}

bool settings_choice_allowed(const setting_t *s, int destination, int value) {
  /* Reduce/Enlarge lists: metric everywhere except NA (inch). */
  static const int metric[] = {0, 2, 4, 5, 6, 7, 9, 11, 12};
  static const int inch[] = {0, 1, 3, 5, 6, 8, 10, 11, 12};
  const int *list;
  int n;

  if (strcmp(s->name, "copy_ratio") != 0)
    return true;
  if (destination < 0) { /* unknown: only what both lists offer */
    for (int i = 0; i < N(metric); i++)
      for (int k = 0; k < N(inch); k++)
        if (metric[i] == value && inch[k] == value)
          return true;
    return false;
  }
  list = destination == 1 ? inch : metric;
  n = destination == 1 ? N(inch) : N(metric);
  for (int i = 0; i < n; i++)
    if (list[i] == value)
      return true;
  return false;
}

void settings_limits(const setting_t *s, int destination, int *min, int *max,
                     bool *read_only) {
  *min = s->min;
  *max = s->max;
  *read_only = false;
  if (destination == 2 || destination < 0) {
    /* EU: ES2 forced on, timer 1-30 min (also when unknown) */
    if (!strcmp(s->name, "energy_saver_2"))
      *read_only = true;
    if (!strcmp(s->name, "energy_saver_2_timer"))
      *max = 30;
  }
}

static const char *choice_label(const setting_choice_t *c, int n, int v) {
  for (int i = 0; i < n; i++)
    if (c[i].value == v)
      return c[i].label;
  return NULL;
}

static int paper_canonical(int code) {
  for (int i = 0; i < N(paper_aliases); i++)
    if (paper_aliases[i].read == code)
      return paper_aliases[i].canonical;
  return code;
}

const char *settings_paper_size_name(int code) {
  return choice_label(paper_sizes, N(paper_sizes), paper_canonical(code));
}

const char *settings_paper_type_name(int code) {
  if (code == 10)
    return "Paper type 10";
  return choice_label(paper_types, N(paper_types), code);
}

/* Write groups of the vendor utility, in its order (protocol notes 3.4). */
static const struct {
  uint8_t req[8], len[8];
  int n;
} groups[] = {
    {{0xA4, 0xA5}, {1, 1}, 2},                                 /* Paper */
    {{0xA6, 0xBC, 0xAB, 0xAC, 0xAD, 0xBD, 0xBE, 0xAF},
     {5, 4, 1, 1, 1, 1, 1, 1}, 8},                             /* System */
    {{0xB4, 0xB5, 0xB6}, {1, 1, 2}, 3},                        /* Printer */
    {{0xA7, 0xB2, 0xA8, 0xBA}, {1, 1, 1, 2}, 4},               /* Copy */
    {{0xBF, 0xC0}, {21, 21}, 2},                               /* Fax */
};

/* --- payload cache ---------------------------------------------------- */

typedef struct {
  uint8_t request;
  uint8_t length;
  bool loaded, dirty, needs_ready;
  int err; /* cached failure of the GET */
  unsigned char data[32];
} payload_t;

static payload_t *payload_for(payload_t *cache, int *count, uint8_t request,
                              uint8_t length) {
  for (int i = 0; i < *count; i++)
    if (cache[i].request == request)
      return &cache[i];
  memset(&cache[*count], 0, sizeof(cache[0]));
  cache[*count].request = request;
  cache[*count].length = length;
  /* registration, low humidity, density: the vendor checks 0xD2 first */
  cache[*count].needs_ready =
      request == 0xBC || request == 0xBD || request == 0xBE;
  return &cache[(*count)++];
}

static int load(ricoh_dev_t *dev, payload_t *p) {
  int n;

  if (p->loaded)
    return 0;
  if (p->err)
    return p->err;
  n = proto_get(dev, p->request, 0, p->data, p->length);
  if (n < 0)
    return p->err = n;
  if (n == 0)
    return p->err = LIBUSB_ERROR_IO;
  p->loaded = true;
  return 0;
}

static long field_get(const setting_t *s, const unsigned char *d) {
  long raw = s->width == 2 ? (long)(d[s->offset] | (d[s->offset + 1] << 8))
                           : (long)d[s->offset];
  return raw - s->bias;
}

static void field_set(const setting_t *s, unsigned char *d, long v) {
  long raw = v + s->bias;
  d[s->offset] = (unsigned char)(raw & 0xff);
  if (s->width == 2)
    d[s->offset + 1] = (unsigned char)((raw >> 8) & 0xff);
}

int settings_read(ricoh_dev_t *dev, ricoh_class_t klass,
                  setting_value_t *out) {
  payload_t cache[N(settings)];
  int cached = 0;

  for (int i = 0; i < N(settings); i++) {
    const setting_t *s = &settings[i];
    payload_t *p;
    int rc;

    memset(&out[i], 0, sizeof(out[i]));
    if (!settings_applies(s, klass))
      continue;
    p = payload_for(cache, &cached, s->request, s->length);
    if ((rc = load(dev, p)) < 0) {
      if (rc != LIBUSB_ERROR_PIPE && rc != LIBUSB_ERROR_IO)
        return rc; /* timeout, device gone: not "unsupported" */
      continue;    /* STALL / empty reply: unsupported, leave invalid */
    }
    out[i].valid = true;
    if (s->type == ST_STRING) {
      size_t n = 0;
      while (n < s->width && n + 1 < sizeof(out[i].text) &&
             p->data[s->offset + n] != '\0') {
        unsigned char c = p->data[s->offset + n];
        out[i].text[n++] = (c >= 32 && c < 127) ? (char)c : '?';
      }
      out[i].text[n] = '\0';
    } else {
      out[i].number = field_get(s, p->data);
      if (!strcmp(s->name, "paper_size"))
        out[i].number = paper_canonical((int)out[i].number);
    }
  }
  return 0;
}

static bool parse_value(const setting_t *s, const char *text, long *v) {
  char *end;

  if (s->type == ST_BOOL) {
    if (!strcasecmp(text, "1") || !strcasecmp(text, "true") ||
        !strcasecmp(text, "on") || !strcasecmp(text, "yes")) {
      *v = 1;
      return true;
    }
    if (!strcasecmp(text, "0") || !strcasecmp(text, "false") ||
        !strcasecmp(text, "off") || !strcasecmp(text, "no")) {
      *v = 0;
      return true;
    }
    return false;
  }
  errno = 0;
  *v = strtol(text, &end, 10); /* "075" is 75, not octal */
  if (!errno && end != text && *end == '\0' &&
      (s->type != ST_ENUM || choice_label(s->choices, s->nchoices, (int)*v)))
    return true;
  if (s->type == ST_ENUM) /* accept a label: "A4", "A4 (210 x 297 mm)", "300" */
    for (int i = 0; i < s->nchoices; i++) {
      size_t n = strlen(text);
      if (!strcasecmp(s->choices[i].label, text) ||
          (!strncasecmp(s->choices[i].label, text, n) &&
           (s->choices[i].label[n] == ' ' || s->choices[i].label[n] == '('))) {
        *v = s->choices[i].value;
        return true;
      }
    }
  return false;
}

int settings_write(ricoh_dev_t *dev, ricoh_class_t klass, int destination,
                   int n, const char *const *names, const char *const *values,
                   char *err, size_t err_size) {
  payload_t cache[N(settings) + 8];
  int cached = 0, rc;

  /* Pass 1: validate and stage every change before touching the device. */
  for (int i = 0; i < n; i++) {
    const setting_t *s = settings_find(names[i]);
    payload_t *p;
    int min, max;
    bool ro;
    long v = 0;

    if (s == NULL) {
      snprintf(err, err_size, "unknown setting \"%s\"", names[i]);
      return SETTINGS_EINVAL;
    }
    if (!settings_applies(s, klass)) {
      snprintf(err, err_size, "\"%s\" is not available on this model",
               names[i]);
      return SETTINGS_EINVAL;
    }
    settings_limits(s, destination, &min, &max, &ro);
    if (ro) {
      snprintf(err, err_size, "\"%s\" cannot be changed on this printer",
               names[i]);
      return SETTINGS_EINVAL;
    }
    p = payload_for(cache, &cached, s->request, s->length);
    if ((rc = load(dev, p)) < 0)
      return rc;
    if (s->type == ST_STRING) {
      size_t len = strlen(values[i]);
      if (len > (size_t)max) {
        snprintf(err, err_size, "\"%s\" is limited to %d characters", names[i],
                 max);
        return SETTINGS_EINVAL;
      }
      for (size_t k = 0; k < len; k++)
        if ((unsigned char)values[i][k] < 32 ||
            (unsigned char)values[i][k] > 126) {
          snprintf(err, err_size, "\"%s\" must be plain ASCII", names[i]);
          return SETTINGS_EINVAL;
        }
      memset(p->data + s->offset, 0, s->width);
      memcpy(p->data + s->offset, values[i], len);
    } else {
      if (!parse_value(s, values[i], &v)) {
        snprintf(err, err_size, "invalid value \"%s\" for %s", values[i],
                 names[i]);
        return SETTINGS_EINVAL;
      }
      if (s->type == ST_ENUM
              ? (choice_label(s->choices, s->nchoices, (int)v) == NULL ||
                 !settings_choice_allowed(s, destination, (int)v))
              : (v < min || v > max)) {
        snprintf(err, err_size, "value %ld out of range for %s", v, names[i]);
        return SETTINGS_EINVAL;
      }
      field_set(s, p->data, v);
    }
    p->dirty = true;
  }

  /* Custom size limits depend on the unit, which may change in the batch. */
  for (int i = 0; i < cached; i++) {
    if (cache[i].request != 0xA6 || !cache[i].dirty)
      continue;
    const unsigned char *d = cache[i].data;
    int w = d[1] | (d[2] << 8), l = d[3] | (d[4] << 8);
    bool inch = d[0] == 1;
    if (d[0] > 1 || w < (inch ? 354 : 90) || w > (inch ? 850 : 216) ||
        l < (inch ? 583 : 148) || l > (inch ? 1402 : 356)) {
      snprintf(err, err_size,
               "custom size must be 90-216 x 148-356 mm or 3.54-8.50 x "
               "5.83-14.02 in (values in 1/100 in)");
      return SETTINGS_EINVAL;
    }
  }

  /*
   * Pass 2: like the vendor utility, rewrite every register of each
   * affected group, in its order (unchanged registers get the values just
   * read back). Everything is read first, so a failing read sends nothing.
   */
  bool dirty[N(groups)], ready_needed[N(groups)];
  for (int g = 0; g < N(groups); g++) {
    dirty[g] = ready_needed[g] = false;
    for (int k = 0; k < groups[g].n; k++)
      for (int i = 0; i < cached; i++)
        if (cache[i].request == groups[g].req[k] && cache[i].dirty) {
          dirty[g] = true;
          /* the vendor checks 0xD2 only when these were edited */
          ready_needed[g] |= cache[i].needs_ready;
        }
    if (!dirty[g])
      continue;
    for (int k = 0; k < groups[g].n; k++)
      if ((rc = load(dev, payload_for(cache, &cached, groups[g].req[k],
                                      groups[g].len[k]))) < 0)
        return rc; /* nothing has been written */
  }
  for (int g = 0; g < N(groups); g++) {
    if (!dirty[g])
      continue;
    if (ready_needed[g])
      proto_wait_ready(dev);
    for (int k = 0; k < groups[g].n; k++) {
      payload_t *p = payload_for(cache, &cached, groups[g].req[k],
                                 groups[g].len[k]);
      if ((rc = proto_set(dev, p->request, 0, p->data, p->length)) < 0)
        return rc;
    }
  }
  return 0;
}
