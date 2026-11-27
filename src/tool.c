/*
 * ricoh-sp1xx - status, settings and maintenance for Ricoh SP 110/111/112
 * series printers over USB. Replaces the console side of Ricoh's Smart
 * Organizing Monitor; the ricoh-monitor GUI drives it with --json.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "json.h"
#include "proto.h"
#include "settings.h"
#include "status.h"
#include "toolcmd.h"

#include <ctype.h>
#include <errno.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <time.h>
#include <unistd.h>

#define VERSION "1.0.0"

static bool as_json = false;
static json_t J;

#ifndef RICOH_TOOL_LIBRARY
static void usage(void) {
  fputs(
      "Usage: ricoh-sp1xx [--json] [--serial SERIAL] COMMAND [ARGS]\n"
      "\n"
      "Commands:\n"
      "  list                     connected printers\n"
      "  status                   status, toner, tray paper, total counter\n"
      "  watch [SECONDS]          print status changes until interrupted\n"
      "  info                     model, serial number, firmware versions\n"
      "  counters                 page counters\n"
      "  joblog                   print log stored in the printer (fax log on SF)\n"
      "  get [NAME...]            printer settings\n"
      "  set NAME=VALUE...        change printer settings\n"
      "  schema                   settings with types, ranges and choices\n"
      "  report test|config       print the test or configuration page\n"
      "  report registration      print the registration test sheet\n"
      "  raw-get REQUEST LENGTH   read a vendor request (hex dump, diagnostics)\n"
      "\n"
      "  write-test               check that the printer accepts writes\n"
      "\n"
      "Environment: RICOH_DISABLE_WRITES=1 makes the tool read-only;\n"
      "RICOH_WINDEX and RICOH_INDEX_LOW=1 override GET details.\n",
      stderr);
}

#endif

static int fail(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static int fail(const char *fmt, ...) {
  char msg[512];
  va_list ap;

  va_start(ap, fmt);
  vsnprintf(msg, sizeof(msg), fmt, ap);
  va_end(ap);
  if (as_json) {
    json_begin_object(&J);
    json_kv_string(&J, "error", msg);
    json_end_object(&J);
  } else {
    fprintf(stderr, "ricoh-sp1xx: %s\n", msg);
  }
  return 1;
}

static int usb_fail(int rc, const char *what) {
  if (rc == LIBUSB_ERROR_ACCESS)
    return fail("%s: permission denied (install the udev rule, then replug "
                "the printer)",
                what);
  if (rc == LIBUSB_ERROR_NO_DEVICE)
    return fail("%s: printer not found", what);
  if (rc == LIBUSB_ERROR_TIMEOUT && proto_sets_sent > 0) /* SET timed out */
    return fail("%s: the printer did not answer. Do not repeat the command: "
                "check `ricoh-sp1xx status` after a few seconds and switch "
                "the printer off and on if it stays silent",
                what);
  if (rc == LIBUSB_ERROR_TIMEOUT)
    return fail("%s: the printer did not answer", what);
  if (rc == LIBUSB_ERROR_NOT_SUPPORTED)
    return fail("%s: writing to the printer is disabled "
                "(RICOH_DISABLE_WRITES=1)",
                what);
  return fail("%s: %s", what, libusb_error_name(rc));
}

/* ------------------------------------------------------------------ */

#ifndef RICOH_TOOL_LIBRARY
static int cmd_list(libusb_context *ctx) {
  ricoh_found_t found[16];
  int n = ricoh_usb_find(ctx, found, 16, false);

  if (n < 0)
    return usb_fail(n, "enumeration failed");
  if (as_json) {
    json_begin_object(&J);
    json_key(&J, "printers");
    json_begin_array(&J);
  }
  for (int i = 0; i < n; i++) {
    ricoh_dev_t dev;
    ricoh_identity_t id = {0};
    bool have_id = false;
    char model[128];

    snprintf(model, sizeof(model), "%s", found[i].model);
    if (ricoh_usb_open(ctx, &dev, found[i].serial, false) == 0) {
      have_id = proto_identity(&dev, &id) == 0 && id.pnp_index >= 0;
      ricoh_usb_close(&dev);
    }
    if (have_id)
      snprintf(model, sizeof(model), "%s", id.name);
    if (as_json) {
      json_begin_object(&J);
      json_kv_string(&J, "make", "RICOH");
      json_kv_string(&J, "model", model);
      json_kv_string(&J, "usb_product", found[i].model);
      json_kv_string(&J, "serial", found[i].serial);
      json_kv_int(&J, "pid", found[i].pid);
      json_kv_int(&J, "bus", found[i].bus);
      json_kv_int(&J, "address", found[i].address);
      if (have_id)
        json_kv_string(&J, "destination",
                       proto_destination_name(id.destination));
      json_end_object(&J);
    } else {
      printf("RICOH %-10s serial %-14s usb %03u:%03u (%04x:%04x)\n", model,
             found[i].serial[0] ? found[i].serial : "?", found[i].bus,
             found[i].address, RICOH_VID, found[i].pid);
    }
  }
  if (as_json) {
    json_end_array(&J);
    json_end_object(&J);
  } else if (n == 0) {
    fputs("No Ricoh SP 1xx printer found.\n", stderr);
  }
  return 0;
}

#endif

static void emit_status(const ricoh_status_t *st, const ricoh_identity_t *id) {
  const char *size = settings_paper_size_name(st->paper_size);
  const char *type = settings_paper_type_name(st->paper_type);
  const char *toner_state = "ok";

  if (st->toner_hidden || st->toner_band < 0)
    toner_state = "unknown";
  else if ((st->reasons & RR_TONER_EMPTY) || st->toner_band == 0)
    toner_state = "empty";
  else if (st->reasons & RR_TONER_LOW)
    toner_state = "low";

  if (!as_json) {
    printf("Printer:  RICOH %s\n", id->name);
    printf("Status:   %s (%06ld)\n", st->title ? st->title : "?", st->code);
    if (st->detail && *st->detail)
      printf("          %s\n", st->detail);
    printf("Toner:    %s\n", st->toner_hidden ? "**"
                             : st->toner_text[0] ? st->toner_text
                                                 : "unknown");
    if (size || type)
      printf("Paper:    %s, %s\n", size ? size : "?", type ? type : "?");
    if (st->total_count >= 0)
      printf("Counter:  %ld pages\n", st->total_count);
    return;
  }
  json_begin_object(&J);
  json_kv_string(&J, "model", id->name);
  json_kv_bool(&J, "online", st->valid);
  json_kv_int(&J, "code", st->code);
  json_kv_string(&J, "severity", ricoh_severity_name(st->severity));
  json_kv_string(&J, "title", st->title);
  json_kv_string(&J, "detail", st->detail);
  json_key(&J, "reasons");
  json_begin_array(&J);
  static const struct {
    unsigned bit;
    const char *name;
  } r[] = {{RR_COVER_OPEN, "cover-open"},
           {RR_MEDIA_EMPTY, "media-empty"},
           {RR_MEDIA_JAM, "media-jam"},
           {RR_TONER_LOW, "toner-low"},
           {RR_TONER_EMPTY, "toner-empty"},
           {RR_CARTRIDGE_MISSING, "cartridge-missing"},
           {RR_MEDIA_MISMATCH, "media-mismatch"},
           {RR_MANUAL_DUPLEX, "turn-stack-over"},
           {RR_SERVICE, "service-call"},
           {RR_MEMORY, "memory"},
           {RR_OUTPUT_COVER, "open-front-cover"},
           {RR_COOLING, "cooling"},
           {RR_OTHER, "other"}};
  for (size_t i = 0; i < sizeof(r) / sizeof(r[0]); i++)
    if (st->reasons & r[i].bit)
      json_string(&J, r[i].name);
  json_end_array(&J);
  json_key(&J, "toner");
  json_begin_object(&J);
  json_kv_int(&J, "band", st->toner_band);
  json_kv_int(&J, "percent", st->toner_hidden ? -1 : st->toner_percent);
  json_kv_string(&J, "text", st->toner_hidden ? "**" : st->toner_text);
  json_kv_string(&J, "state", toner_state);
  json_end_object(&J);
  json_key(&J, "paper");
  json_begin_object(&J);
  json_kv_string(&J, "size", size);
  json_kv_string(&J, "type", type);
  json_end_object(&J);
  json_key(&J, "counters");
  json_begin_object(&J);
  if (st->total_count >= 0)
    json_kv_int(&J, "total", st->total_count);
  else
    json_kv_string(&J, "total", NULL);
  json_end_object(&J);
  json_end_object(&J);
}

static int cmd_status(ricoh_dev_t *dev, const ricoh_identity_t *id) {
  ricoh_status_t st;
  int rc = ricoh_status_query(dev, &st, true, id->klass);

  if (rc < 0 && rc != LIBUSB_ERROR_IO)
    return usb_fail(rc, "status");
  emit_status(&st, id);
  return 0;
}

#ifndef RICOH_TOOL_LIBRARY
static volatile sig_atomic_t stop;
static void on_signal(int s) {
  (void)s;
  stop = 1;
}

static int cmd_watch(ricoh_dev_t *dev, const ricoh_identity_t *id,
                     int seconds) {
  libusb_context *ctx = dev->ctx;
  char serial[sizeof(dev->serial)];
  long last = -2;
  int last_band = -2;

  snprintf(serial, sizeof(serial), "%s", dev->serial);
  signal(SIGINT, on_signal);
  signal(SIGTERM, on_signal);
  while (!stop) {
    ricoh_status_t st;
    int rc = LIBUSB_ERROR_NO_DEVICE;

    if (dev->handle != NULL)
      rc = ricoh_status_query(dev, &st, false, id->klass);
    if (rc == LIBUSB_ERROR_NO_DEVICE || dev->handle == NULL) {
      /* Unplugged or power-cycled: reopen by serial number. */
      ricoh_usb_close(dev);
      if (ricoh_usb_open(ctx, dev, serial[0] ? serial : NULL, false) == 0)
        rc = ricoh_status_query(dev, &st, false, id->klass);
      if (rc < 0) {
        memset(&st, 0, sizeof(st));
        st.code = -1;
        st.toner_band = st.toner_percent = -1;
        st.paper_size = st.paper_type = st.destination = -1;
        st.total_count = -1;
        st.severity = RS_OFFLINE;
        st.title = "Printer not connected";
        st.detail = "";
      }
    }
    if (st.code != last || st.toner_band != last_band) {
      time_t now = time(NULL);
      char ts[16];
      strftime(ts, sizeof(ts), "%H:%M:%S", localtime(&now));
      if (as_json) {
        emit_status(&st, id);
      } else {
        printf("%s  %06ld  %-32s toner %s\n", ts, st.code,
               st.title ? st.title : "?",
               st.toner_hidden ? "**"
               : st.toner_text[0] ? st.toner_text : "?");
      }
      fflush(stdout);
      last = st.code;
      last_band = st.toner_band;
    }
    sleep((unsigned)(seconds > 0 ? seconds : 1));
  }
  return 0;
}

#endif

static int cmd_info(ricoh_dev_t *dev, const ricoh_identity_t *id) {
  ricoh_sysinfo_t info;
  int rc = proto_sysinfo(dev, &info);
  const char *fields[][2] = {
      {"Vendor", "RICOH"},
      {"Model", id->name},
      {"Serial number", info.serial[0] ? info.serial : dev->serial},
      {"Controller firmware", info.controller_fw},
      {"Engine firmware", info.engine_fw},
      {"Destination", proto_destination_name(id->destination)},
      {"USB", NULL},
  };
  char usb[64];

  if (rc < 0)
    return usb_fail(rc, "system information");
  snprintf(usb, sizeof(usb), "%04x:%04x, bus %u device %u, interface %d",
           RICOH_VID, dev->pid, dev->bus, dev->address, dev->iface);
  fields[6][1] = usb;
  if (as_json) {
    json_begin_object(&J);
    json_kv_string(&J, "model", id->name);
    json_kv_string(&J, "serial", fields[2][1]);
    json_kv_string(&J, "controller_fw", info.controller_fw);
    json_kv_string(&J, "engine_fw", info.engine_fw);
    json_key(&J, "fields");
    json_begin_array(&J);
    for (size_t i = 0; i < sizeof(fields) / sizeof(fields[0]); i++) {
      json_begin_array(&J);
      json_string(&J, fields[i][0]);
      json_string(&J, fields[i][1]);
      json_end_array(&J);
    }
    json_end_array(&J);
    json_end_object(&J);
  } else {
    for (size_t i = 0; i < sizeof(fields) / sizeof(fields[0]); i++)
      printf("%-20s %s\n", fields[i][0], fields[i][1]);
  }
  return 0;
}

static int cmd_counters(ricoh_dev_t *dev, const ricoh_identity_t *id) {
  uint32_t c[PROTO_COUNTERS];
  int rc = proto_counters(dev, c);

  if (rc < 0)
    return usb_fail(rc, "counters");
  if (as_json) {
    json_begin_object(&J);
    json_key(&J, "counters");
    json_begin_array(&J);
  }
  for (int i = 0; i < PROTO_COUNTERS; i++) {
    const char *label = proto_counter_label(i, id->klass);
    if (label == NULL)
      continue;
    if (as_json) {
      json_begin_object(&J);
      json_kv_int(&J, "index", i);
      json_kv_string(&J, "label", label);
      json_kv_int(&J, "value", (long)c[i]);
      json_end_object(&J);
    } else {
      printf("%-22s %u\n", label, c[i]);
    }
  }
  if (as_json) {
    json_end_array(&J);
    json_end_object(&J);
  }
  return 0;
}

static int cmd_joblog(ricoh_dev_t *dev, const ricoh_identity_t *id) {
  ricoh_job_t jobs[64];
  ricoh_fax_t faxes[64];
  int n = proto_job_log(dev, jobs, 64), m = 0;

  if (n < 0)
    return usb_fail(n, "job log");
  if (id->klass == CLASS_SF && (m = proto_fax_log(dev, faxes, 64)) < 0)
    m = 0;
  if (!as_json) {
    printf("%-4s %-20s %-40s %5s %-20s %s\n", "No.", "User", "File", "Pages",
           "Start", "Status");
    for (int i = 0; i < n; i++)
      printf("%-4d %-20s %-40.40s %5d %-20s %s\n", i + 1, jobs[i].user,
             jobs[i].file, jobs[i].pages, jobs[i].date,
             proto_job_status_name(jobs[i].status));
    for (int i = 0; i < m; i++)
      printf("FAX %-4d %-20s %-6s %-5s %-30s %3d %s\n", faxes[i].number,
             faxes[i].date,
             faxes[i].type == 0 ? "TX" : faxes[i].type == 1 ? "RX" : "PCFAX",
             faxes[i].time, faxes[i].destination, faxes[i].pages,
             faxes[i].ok ? "OK" : "NG");
    return 0;
  }
  json_begin_object(&J);
  json_key(&J, "jobs");
  json_begin_array(&J);
  for (int i = 0; i < n; i++) {
    json_begin_object(&J);
    json_kv_int(&J, "number", i + 1);
    json_kv_string(&J, "user", jobs[i].user);
    json_kv_string(&J, "file", jobs[i].file);
    json_kv_int(&J, "pages", jobs[i].pages);
    json_kv_string(&J, "date", jobs[i].date);
    json_kv_string(&J, "status", proto_job_status_name(jobs[i].status));
    json_end_object(&J);
  }
  json_end_array(&J);
  json_key(&J, "faxes");
  json_begin_array(&J);
  for (int i = 0; i < m; i++) {
    json_begin_object(&J);
    json_kv_int(&J, "number", faxes[i].number);
    json_kv_string(&J, "date", faxes[i].date);
    json_kv_string(&J, "time", faxes[i].time);
    json_kv_string(&J, "type", faxes[i].type == 0   ? "TX"
                               : faxes[i].type == 1 ? "RX"
                                                    : "PC FAX");
    json_kv_string(&J, "destination", faxes[i].destination);
    json_kv_int(&J, "pages", faxes[i].pages);
    json_kv_string(&J, "result", faxes[i].ok ? "OK" : "NG");
    json_end_object(&J);
  }
  json_end_array(&J);
  json_end_object(&J);
  return 0;
}

static void emit_setting_schema(const setting_t *s, int destination) {
  int min, max;
  bool ro;
  static const char *types[] = {"bool", "int", "enum", "string"};

  settings_limits(s, destination, &min, &max, &ro);
  json_begin_object(&J);
  json_kv_string(&J, "name", s->name);
  json_kv_string(&J, "group", s->group);
  json_kv_string(&J, "label", s->label);
  json_kv_string(&J, "type", types[s->type]);
  if (s->unit)
    json_kv_string(&J, "unit", s->unit);
  if (s->help)
    json_kv_string(&J, "help", s->help);
  if (s->type == ST_INT || s->type == ST_STRING) {
    json_kv_int(&J, "min", min);
    json_kv_int(&J, "max", max);
  }
  if (ro)
    json_kv_bool(&J, "readonly", true);
  if (s->type == ST_ENUM) {
    json_key(&J, "choices");
    json_begin_array(&J);
    for (int c = 0; c < s->nchoices; c++) {
      if (!settings_choice_allowed(s, destination, s->choices[c].value))
        continue;
      json_begin_array(&J);
      json_int(&J, s->choices[c].value);
      json_string(&J, s->choices[c].label);
      json_end_array(&J);
    }
    json_end_array(&J);
  }
  json_key(&J, "models");
  json_begin_array(&J);
  static const char *names[] = {"plain", "SU", "SF"};
  for (int k = 0; k < 3; k++)
    if (s->models & MODEL_BIT(k))
      json_string(&J, names[k]);
  json_end_array(&J);
  json_end_object(&J);
}

static int cmd_schema(ricoh_dev_t *dev, const ricoh_identity_t *id) {
  int count;
  const setting_t *all = settings_all(&count);
  int destination = id ? id->destination : -1;

  if (!as_json) {
    for (int i = 0; i < count; i++) {
      int min, max;
      bool ro;
      if (id != NULL && !settings_applies(&all[i], id->klass))
        continue;
      settings_limits(&all[i], destination, &min, &max, &ro);
      printf("%-26s %-8s %s", all[i].name, all[i].group, all[i].label);
      if (all[i].type == ST_INT)
        printf(" [%d..%d%s%s]", min, max, all[i].unit ? " " : "",
               all[i].unit ? all[i].unit : "");
      else if (all[i].type == ST_BOOL)
        printf(" [on|off]");
      else if (all[i].type == ST_STRING)
        printf(" [text, max %d]", max);
      printf("%s\n", ro ? " (read-only here)" : "");
      for (int c = 0; c < all[i].nchoices; c++)
        if (settings_choice_allowed(&all[i], destination,
                                    all[i].choices[c].value))
          printf("%30d = %s\n", all[i].choices[c].value,
                 all[i].choices[c].label);
    }
    return 0;
  }
  (void)dev;
  json_begin_object(&J);
  {
    const char *w = getenv("RICOH_DISABLE_WRITES");
    json_kv_bool(&J, "writes_enabled", w == NULL || strcmp(w, "1") != 0);
  }
  json_key(&J, "settings");
  json_begin_array(&J);
  for (int i = 0; i < count; i++)
    if (id == NULL || settings_applies(&all[i], id->klass))
      emit_setting_schema(&all[i], destination);
  json_end_array(&J);
  json_end_object(&J);
  return 0;
}

static int cmd_get(ricoh_dev_t *dev, const ricoh_identity_t *id, int argc,
                   char **argv) {
  int count;
  const setting_t *all = settings_all(&count);
  setting_value_t values[64];
  int rc = settings_read(dev, id->klass, values);

  if (rc < 0)
    return usb_fail(rc, "reading settings");
  for (int a = 0; a < argc; a++)
    if (settings_find(argv[a]) == NULL)
      return fail("unknown setting \"%s\"", argv[a]);
  if (as_json) {
    json_begin_object(&J);
    json_key(&J, "values");
    json_begin_object(&J);
  }
  for (int i = 0; i < count; i++) {
    bool wanted = argc == 0;
    for (int a = 0; a < argc; a++)
      wanted |= !strcmp(argv[a], all[i].name);
    if (!wanted || !settings_applies(&all[i], id->klass))
      continue;
    if (as_json) {
      json_key(&J, all[i].name);
      if (!values[i].valid)
        json_null(&J);
      else if (all[i].type == ST_STRING)
        json_string(&J, values[i].text);
      else
        json_int(&J, values[i].number);
      continue;
    }
    printf("%-26s ", all[i].name);
    if (!values[i].valid) {
      printf("(not available)\n");
    } else if (all[i].type == ST_STRING) {
      printf("\"%s\"\n", values[i].text);
    } else if (all[i].type == ST_BOOL) {
      printf("%s\n", values[i].number ? "on" : "off");
    } else if (all[i].type == ST_ENUM) {
      const char *label = NULL;
      for (int c = 0; c < all[i].nchoices; c++)
        if (all[i].choices[c].value == values[i].number)
          label = all[i].choices[c].label;
      printf("%ld (%s)\n", values[i].number, label ? label : "?");
    } else {
      printf("%ld%s%s\n", values[i].number, all[i].unit ? " " : "",
             all[i].unit ? all[i].unit : "");
    }
  }
  if (as_json) {
    json_end_object(&J);
    json_end_object(&J);
  }
  return 0;
}

/*
 * The vendor utility's gating (status-monitor-protocol.md 4.3): no writes
 * while the printer prints, copies, receives a fax or updates firmware, and
 * none when its status cannot be read. `print` adds the List/Test print rules.
 */
static int require_writable(ricoh_dev_t *dev, const ricoh_identity_t *id,
                            bool print) {
  ricoh_status_t st;
  long c;
  bool blocked;
  int rc = ricoh_status_query(dev, &st, false, id->klass);

  if (rc < 0 || !st.valid)
    return fail("the printer did not report its status; nothing was sent");
  c = st.code;
  blocked = c == 100013 || c == 100014 || c == 100015 || c == 100029 ||
            (c >= 100040 && c <= 100047);
  if (print)
    blocked = blocked || c == 100018 || c == 100035 || c == 102084 ||
              c == 102016 ||
              (c >= 104000 && c <= 104999 && c != 104028 && c != 104029);
  if (blocked)
    return fail("the printer is busy (%06ld %s); try again when it is ready",
                c, st.title ? st.title : "");
  return 0;
}

static int cmd_set(ricoh_dev_t *dev, const ricoh_identity_t *id, int argc,
                   char **argv) {
  const char *names[64], *values[64];
  char err[256];
  int rc;

  if (argc == 0 || argc > 64)
    return fail("usage: set NAME=VALUE...");
  for (int i = 0; i < argc; i++) {
    char *eq = strchr(argv[i], '=');
    if (eq == NULL)
      return fail("expected NAME=VALUE, got \"%s\"", argv[i]);
    *eq = '\0';
    names[i] = argv[i];
    values[i] = eq + 1;
  }
  if ((rc = require_writable(dev, id, false)) != 0)
    return rc;
  err[0] = '\0';
  rc = settings_write(dev, id->klass, id->destination, argc, names, values,
                      err, sizeof(err));
  if (rc == SETTINGS_EINVAL)
    return fail("%s", err);
  if (rc < 0)
    return usb_fail(rc, "writing settings");
  if (as_json) {
    json_begin_object(&J);
    json_kv_bool(&J, "ok", true);
    json_end_object(&J);
  } else {
    printf("Settings written.\n");
  }
  return 0;
}

static int cmd_report(ricoh_dev_t *dev, const ricoh_identity_t *id,
                      const char *kind) {
  int rc;

  if ((rc = require_writable(dev, id, true)) != 0)
    return rc;
  if (!strcmp(kind, "test"))
    rc = proto_print_report(dev, 0);
  else if (!strcmp(kind, "config") || !strcmp(kind, "configuration"))
    rc = proto_print_report(dev, 1);
  else if (!strcmp(kind, "registration"))
    rc = proto_print_registration_sheet(dev);
  else if (id->klass == CLASS_SF && !strcmp(kind, "speed-dial"))
    rc = proto_print_report(dev, 2);
  else if (id->klass == CLASS_SF && !strcmp(kind, "fax-journal"))
    rc = proto_print_report(dev, 3);
  else if (id->klass == CLASS_SF && !strcmp(kind, "fax-standby"))
    rc = proto_print_report(dev, 4);
  else
    return fail("unknown report \"%s\" (test, config, registration)", kind);
  if (rc < 0)
    return usb_fail(rc, "print request");
  if (as_json) {
    json_begin_object(&J);
    json_kv_bool(&J, "ok", true);
    json_end_object(&J);
  } else {
    printf("Sent.\n");
  }
  return 0;
}

/* Liveness after a SET: GET 0xA4 (1 byte) and the status text. */
static bool alive(ricoh_dev_t *dev, long *code) {
  ricoh_status_t st;
  unsigned char b[1];

  if (proto_get(dev, 0xA4, 0, b, 1) < 1)
    return false;
  if (ricoh_status_query(dev, &st, false, CLASS_SU) < 0)
    return false;
  *code = st.code;
  return true;
}

/*
 * First hardware check of the SET framing with the least invasive write
 * there is: the "monitor attach" flag Ricoh's utility sets at every start
 * (0xC2 [1]) and clears at exit (0xC2 [0]). No stored setting changes.
 */
/* Progress text: stdout normally, stderr with --json. */
static void say(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void say(const char *fmt, ...) {
  va_list ap;
  FILE *f = as_json ? stderr : stdout;

  va_start(ap, fmt);
  vfprintf(f, fmt, ap);
  va_end(ap);
  fflush(f);
}

static int cmd_write_test(ricoh_dev_t *dev, const ricoh_identity_t *id) {
  static const unsigned char on = 1, off = 0;
  long code = 0;
  int rc, step = 0;

  if ((rc = require_writable(dev, id, false)) != 0)
    return rc;
  say("1. SET 0xC2 [01] (monitor attach), frame C2 00 00 00 00 01 00 01, "
      "wIndex 0x%04x ... ", (dev->iface << 8) | dev->alt);
  step = 1;
  rc = proto_set(dev, 0xC2, 0, &on, 1);
  say("%s\n", rc == 0 ? "ok" : libusb_error_name(rc));
  if (rc == LIBUSB_ERROR_NOT_SUPPORTED)
    return fail("writes are disabled (RICOH_DISABLE_WRITES=1)");
  if (rc < 0)
    goto wedged;
  say("2. printer still answers ... ");
  step = 2;
  if (!alive(dev, &code))
    goto wedged;
  say("ok (%06ld)\n", code);
  say("3. SET 0xC2 [00] (monitor detach) ... ");
  step = 3;
  rc = proto_set(dev, 0xC2, 0, &off, 1);
  say("%s\n", rc == 0 ? "ok" : libusb_error_name(rc));
  if (rc < 0)
    goto wedged;
  say("4. printer still answers ... ");
  step = 4;
  if (!alive(dev, &code))
    goto wedged;
  say("ok (%06ld)\nPASS: the printer accepts Windows-framed SET requests.\n",
      code);
  if (as_json) {
    json_begin_object(&J);
    json_kv_bool(&J, "ok", true);
    json_end_object(&J);
  }
  return 0;

wedged:
  say("FAILED\n\nStop here. Wait 10 seconds and run `ricoh-sp1xx status`.\n"
      "If it does not answer, switch the printer off, wait 10 seconds and "
      "switch it on again. Do not retry the write.\n");
  if (as_json) {
    json_begin_object(&J);
    json_kv_bool(&J, "ok", false);
    json_kv_int(&J, "failed_step", step);
    json_kv_string(&J, "error", "the printer stopped answering after a write");
    json_end_object(&J);
  }
  return 1;
}

static int cmd_raw_get(ricoh_dev_t *dev, const char *req, const char *len) {
  unsigned char buf[1024];
  long r = strtol(req, NULL, 0), l = strtol(len, NULL, 0);
  int n;

  /*
   * Only requests the vendor utility itself reads (GET or RW entries of its
   * table plus its direct GETs). Write-only and service commands such as
   * 0xCC (factory default) or 0xC8 (fuser reset) are never sent, in case the
   * firmware dispatches on bRequest regardless of direction.
   */
  static const unsigned char readable[] = {
      0x05, 0x09, 0x95, 0xA4, 0xA5, 0xA6, 0xA7, 0xA8, 0xA9, 0xAB, 0xAC,
      0xAD, 0xAF, 0xB2, 0xB4, 0xB5, 0xB6, 0xB7, 0xB9, 0xBA, 0xBC, 0xBD,
      0xBE, 0xBF, 0xC0, 0xC1, 0xC3, 0xC4, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA,
      0xCD, 0xCE, 0xCF, 0xD1, 0xD2, 0xD3, 0xE6, 0xEA, 0xED};

  if (r < 0 || r > 255 || l < 1 || l > 1024)
    return fail("raw-get REQUEST(0-255) LENGTH(1-1024)");
  if (memchr(readable, (int)r, sizeof(readable)) == NULL)
    return fail("request 0x%02lx is not a known read request", r);
  n = proto_get(dev, (uint8_t)r, 0, buf, (uint16_t)l);
  if (n < 0)
    return usb_fail(n, "raw-get");
  if (as_json) {
    char hex[2 * 1024 + 1];
    for (int i = 0; i < n; i++)
      snprintf(hex + 2 * i, 3, "%02x", buf[i]);
    hex[2 * n] = '\0';
    json_begin_object(&J);
    json_kv_int(&J, "request", r);
    json_kv_int(&J, "length", n);
    json_kv_string(&J, "hex", hex);
    json_end_object(&J);
    return 0;
  }
  for (int i = 0; i < n; i += 16) {
    printf("%04x ", i);
    for (int k = 0; k < 16; k++)
      printf(i + k < n ? " %02x" : "   ", buf[i + k]);
    printf("  ");
    for (int k = 0; k < 16 && i + k < n; k++)
      putchar(isprint(buf[i + k]) ? buf[i + k] : '.');
    putchar('\n');
  }
  return 0;
}

/* Commands that work on an open printer; 2 = unknown command/arguments. */
static int run(ricoh_dev_t *dev, const ricoh_identity_t *id, const char *cmd,
               int argc, char **argv) {
  if (!strcmp(cmd, "status"))
    return cmd_status(dev, id);
  if (!strcmp(cmd, "info"))
    return cmd_info(dev, id);
  if (!strcmp(cmd, "counters"))
    return cmd_counters(dev, id);
  if (!strcmp(cmd, "joblog"))
    return cmd_joblog(dev, id);
  if (!strcmp(cmd, "schema"))
    return cmd_schema(dev, id);
  if (!strcmp(cmd, "get"))
    return cmd_get(dev, id, argc, argv);
  if (!strcmp(cmd, "set"))
    return cmd_set(dev, id, argc, argv);
  if (!strcmp(cmd, "report") && argc > 0)
    return cmd_report(dev, id, argv[0]);
  if (!strcmp(cmd, "write-test"))
    return cmd_write_test(dev, id);
  if (!strcmp(cmd, "raw-get") && argc > 1)
    return cmd_raw_get(dev, argv[0], argv[1]);
  return 2;
}

#ifdef RICOH_TOOL_LIBRARY
int ricoh_tool_json(ricoh_dev_t *dev, FILE *out, int argc, char **argv) {
  ricoh_identity_t id;
  int rc;

  as_json = true;
  json_init(&J, out);
  proto_sets_sent = 0; /* per command: the "do not repeat" advice */
  if (argc < 1)
    return fail("no command");
  proto_identity(dev, &id);
  rc = run(dev, &id, argv[0], argc - 1, argv + 1);
  if (rc == 2)
    return fail("unknown command or missing arguments: %s", argv[0]);
  return rc;
}
#else
int main(int argc, char *argv[]) {
  const char *serial = NULL;
  libusb_context *ctx;
  ricoh_dev_t dev;
  ricoh_identity_t id;
  const char *cmd;
  int i = 1, rc;

  for (; i < argc && argv[i][0] == '-'; i++) {
    if (!strcmp(argv[i], "--json"))
      as_json = true;
    else if (!strcmp(argv[i], "--serial") && i + 1 < argc)
      serial = argv[++i];
    else if (!strcmp(argv[i], "--version")) {
      printf("ricoh-sp1xx %s\n", VERSION);
      return 0;
    } else {
      usage();
      return 2;
    }
  }
  if (i >= argc) {
    usage();
    return 2;
  }
  json_init(&J, stdout);
  cmd = argv[i++];

  if (ricoh_usb_init(&ctx) != 0) {
    if (!strcmp(cmd, "schema") && serial == NULL)
      return cmd_schema(NULL, NULL); /* the full schema */
    return fail("cannot initialise libusb");
  }
  if (!strcmp(cmd, "list")) {
    rc = cmd_list(ctx);
    libusb_exit(ctx);
    return rc;
  }

  rc = ricoh_usb_open(ctx, &dev, serial, false);
  if (rc != 0 && !strcmp(cmd, "schema") && serial == NULL) {
    libusb_exit(ctx); /* no printer: the full schema */
    return cmd_schema(NULL, NULL);
  }
  if (rc != 0) {
    rc = usb_fail(rc, serial ? serial : "no printer");
    libusb_exit(ctx);
    return rc;
  }
  proto_identity(&dev, &id);

  if (!strcmp(cmd, "watch"))
    rc = cmd_watch(&dev, &id, i < argc ? atoi(argv[i]) : 1);
  else if ((rc = run(&dev, &id, cmd, argc - i, argv + i)) == 2)
    usage();
  ricoh_usb_close(&dev);
  libusb_exit(ctx);
  return rc;
}
#endif
