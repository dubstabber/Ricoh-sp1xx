/*
 * Vendor control-request protocol of Ricoh SP 110/111/112 series printers.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "proto.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define TYPE_GET 0xC1 /* vendor, interface, device-to-host */
#define TYPE_SET 0x41 /* vendor, interface, host-to-device */

/*
 * Wire format (re/notes/set-framing-investigation.md, from Microsoft's
 * usbprint.sys): wIndex = (printer bInterfaceNumber << 8) | alternate
 * setting, i.e. 0x0100 on the SU/SF and 0x0000 on the printer-only model.
 * GETs are also accepted with other wIndex values, so they fall back on a
 * STALL; SETs are never retried.
 */
static uint16_t windows_windex(const ricoh_dev_t *dev) {
  return (uint16_t)((dev->iface << 8) | dev->alt);
}

int proto_get(ricoh_dev_t *dev, uint8_t request, uint16_t value, void *buf,
              uint16_t length) {
  const uint16_t tries[] = {windows_windex(dev), (uint16_t)dev->iface, 0};
  const char *env = getenv("RICOH_WINDEX");
  int rc = LIBUSB_ERROR_PIPE;

  memset(buf, 0, length);
  if (env != NULL)
    return ricoh_usb_control(dev, TYPE_GET, request, value,
                             (uint16_t)strtol(env, NULL, 0), buf, length,
                             PROTO_TIMEOUT_MS);
  for (size_t i = 0; i < sizeof(tries) / sizeof(tries[0]); i++) {
    if (i > 0 && tries[i] == tries[i - 1])
      continue;
    rc = ricoh_usb_control(dev, TYPE_GET, request, value, tries[i], buf,
                           length, PROTO_TIMEOUT_MS);
    if (rc != LIBUSB_ERROR_PIPE)
      break;
  }
  return rc;
}

/*
 * SET, framed exactly as usbprint.sys sends Ricoh's IOCTL buffer: the data
 * stage is [bRequest][wValue MSB][wValue LSB][00 00][n LE][payload n] and
 * wLength = n + 7. Any other framing can wedge the firmware's control
 * endpoint until the printer is switched off (2026-11-26, SP 112SU).
 */
unsigned proto_sets_sent;

int proto_set(ricoh_dev_t *dev, uint8_t request, uint16_t value,
              const void *payload, uint16_t length) {
  unsigned char frame[512];
  const char *disable = getenv("RICOH_DISABLE_WRITES");
  int rc;

  /* Verified on an SP 112SU (re/notes/hardware-validation.md). */
  if (disable != NULL && strcmp(disable, "1") == 0)
    return LIBUSB_ERROR_NOT_SUPPORTED;
  if (length > sizeof(frame) - 7)
    return LIBUSB_ERROR_INVALID_PARAM;
  frame[0] = request;
  frame[1] = (unsigned char)(value >> 8);
  frame[2] = (unsigned char)(value & 0xff);
  frame[3] = 0; /* the utility's table wIndex, always 0 */
  frame[4] = 0;
  frame[5] = (unsigned char)(length & 0xff);
  frame[6] = (unsigned char)(length >> 8);
  if (length)
    memcpy(frame + 7, payload, length);
  proto_sets_sent++;
  rc = ricoh_usb_control(dev, TYPE_SET, request, value, windows_windex(dev),
                         frame, (uint16_t)(length + 7), PROTO_SET_TIMEOUT_MS);
  if (rc < 0)
    return rc;
  return rc == length + 7 ? 0 : LIBUSB_ERROR_IO;
}

uint16_t proto_index_value(unsigned index) {
  const char *low = getenv("RICOH_INDEX_LOW");
  if (low != NULL && !strcmp(low, "1"))
    return (uint16_t)index;
  return (uint16_t)((index & 0xff) << 8);
}

static const struct {
  const char *name;
  ricoh_class_t klass;
} pnp_models[] = {
    {"SP 111", CLASS_PLAIN}, {"SP 111SU", CLASS_SU}, {"SP 111SF", CLASS_SF},
    {"SP 112", CLASS_PLAIN}, {"SP 112SU", CLASS_SU}, {"SP 112SF", CLASS_SF},
    {"SP 110", CLASS_PLAIN}, {"SP 110SU", CLASS_SU}, {"SP 110SF", CLASS_SF},
};

const char *proto_model_for_pnp(int pnp, ricoh_class_t *klass) {
  if (pnp < 0 || pnp >= (int)(sizeof(pnp_models) / sizeof(pnp_models[0])))
    return NULL;
  if (klass)
    *klass = pnp_models[pnp].klass;
  return pnp_models[pnp].name;
}

const char *proto_destination_name(int d) {
  static const char *names[] = {"JPN",   "NA",     "EU",    "ASIA",
                                "China", "Taiwan", "KOREA", "Other"};
  return d >= 0 && d < 8 ? names[d] : "unknown";
}

int proto_identity(ricoh_dev_t *dev, ricoh_identity_t *id) {
  unsigned char b[6];
  int n;

  memset(id, 0, sizeof(*id));
  id->pnp_index = -1;
  id->destination = -1;
  id->klass = dev->pid == 0x0449 ? CLASS_SF
              : dev->pid == 0x0448 ? CLASS_SU
                                   : CLASS_PLAIN;
  id->name = dev->pid == 0x0449 ? "SP 112SF"
             : dev->pid == 0x0448 ? "SP 112SU"
                                  : "SP 112";
  n = proto_get(dev, 0xC7, 0, b, sizeof(b));
  if (n < 0)
    return n;
  if (n == 0)
    return LIBUSB_ERROR_IO;
  if (n >= 5 && b[3] == 1) {
    ricoh_class_t k;
    const char *name = proto_model_for_pnp(b[4], &k);
    if (name != NULL) {
      id->pnp_index = b[4];
      id->name = name;
      id->klass = k;
    }
  }
  if (n >= 3 && b[2] < 8)
    id->destination = b[2];
  return 0;
}

void proto_wait_ready(ricoh_dev_t *dev) {
  unsigned char b[1024]; /* the vendor tool always asks for 1024 bytes */
  /* 0 = engine asleep (energy saver); the vendor tool waits once, then
     proceeds. Settle as well when the flag cannot be read. */
  if (proto_get(dev, 0xD2, 0, b, sizeof(b)) < 1 || b[0] == 0) {
    struct timespec ts = {1, 0};
    nanosleep(&ts, NULL);
  }
}

/* Copy a fixed-size, possibly unterminated field and trim trailing spaces. */
static void field(char *dst, size_t size, const unsigned char *src,
                  size_t len) {
  size_t n = 0;

  while (n < len && n + 1 < size && src[n] != '\0') {
    unsigned char c = src[n];
    dst[n] = (c >= 32 && c < 127) ? (char)c : '?';
    n++;
  }
  while (n > 0 && dst[n - 1] == ' ')
    n--;
  dst[n] = '\0';
}

int proto_sysinfo(ricoh_dev_t *dev, ricoh_sysinfo_t *info) {
  unsigned char b[127];
  int n = proto_get(dev, 0x05, 0, b, sizeof(b));

  memset(info, 0, sizeof(*info));
  if (n < 0)
    return n;
  if (n == 0)
    return LIBUSB_ERROR_IO; /* the vendor tool treats 0 bytes as failure */
  field(info->serial, sizeof(info->serial), b + 1, 13);
  field(info->controller_fw, sizeof(info->controller_fw), b + 14, 20);
  field(info->engine_fw, sizeof(info->engine_fw), b + 34, 20);
  return 0;
}

int proto_counters(ricoh_dev_t *dev, uint32_t counters[PROTO_COUNTERS]) {
  unsigned char b[64];
  int n = proto_get(dev, 0xC1, 0, b, sizeof(b));

  if (n < 0)
    return n;
  if (n == 0)
    return LIBUSB_ERROR_IO;
  for (int i = 0; i < PROTO_COUNTERS; i++)
    counters[i] = (uint32_t)b[4 * i] | ((uint32_t)b[4 * i + 1] << 8) |
                  ((uint32_t)b[4 * i + 2] << 16) | ((uint32_t)b[4 * i + 3] << 24);
  return 0;
}

const char *proto_counter_label(int i, ricoh_class_t k) {
  /* Labels and model applicability from the service-mode counter page. */
  static const struct {
    const char *label;
    unsigned classes; /* bit 0 plain, 1 SU, 2 SF */
  } labels[PROTO_COUNTERS] = {
      {"Print total", 7},          {"Scan total", 6},
      {"Scan: full colour", 6},    {"Scan: black", 6},
      {"ADF scan", 4},             {"ADF jam", 4},
      {"Printer", 7},              {"Copier", 6},
      {"Scanner", 6},              {"Scanner: full colour", 6},
      {"Scanner: black", 6},       {"Fax", 4},
      {"Fax transmission", 4},     {"Fax reception", 4},
      {"Jam total", 7},            {"Total", 7},
  };
  if (i < 0 || i >= PROTO_COUNTERS || !(labels[i].classes & (1u << k)))
    return NULL;
  return labels[i].label;
}

static int s16(const unsigned char *p) { return (int16_t)(p[0] | (p[1] << 8)); }

bool proto_job_is(const ricoh_job_t *j, const char *file, const char *date) {
  char f[sizeof(j->file)], d[sizeof(j->date)];

  field(f, sizeof(f), (const unsigned char *)file, 80);
  field(d, sizeof(d), (const unsigned char *)date, 20);
  return d[0] != '\0' && !strcmp(j->date, d) && !strcmp(j->file, f);
}

int proto_job_log(ricoh_dev_t *dev, ricoh_job_t *jobs, int max) {
  unsigned char count, rec[123], first[123];
  int n = proto_get(dev, 0xA9, 0, &count, 1), out = 0;

  if (n < 0)
    return n;
  if (n < 1)
    return 0;
  for (unsigned i = 0; i < count && out < max; i++) {
    n = proto_get(dev, 0xC3, proto_index_value(i), rec, sizeof(rec));
    if (n < 0)
      return n;
    if (i == 0)
      memcpy(first, rec, sizeof(rec));
    else if (i == 1 && !memcmp(first, rec, sizeof(rec)) &&
             getenv("RICOH_INDEX_LOW") == NULL)
      fprintf(stderr, "warning: job-log records 0 and 1 are identical; the "
                      "record index may need RICOH_INDEX_LOW=1\n");
    if (rec[20] == '\0')
      continue; /* the vendor tool skips rows without a file name */
    ricoh_job_t *j = &jobs[out++];
    field(j->user, sizeof(j->user), rec, 20);
    field(j->file, sizeof(j->file), rec + 20, 80);
    j->pages = s16(rec + 100);
    field(j->date, sizeof(j->date), rec + 102, 20);
    j->status = rec[122];
  }
  return out;
}

const char *proto_job_status_name(int s) {
  switch (s) {
  case 0:
    return "Completed";
  case 1:
    return "Cancelled";
  case 2:
    return "Error";
  case 3:
    return "Processing";
  default:
    return "Unknown";
  }
}

int proto_fax_log(ricoh_dev_t *dev, ricoh_fax_t *faxes, int max) {
  unsigned char count, rec[71];
  int n = proto_get(dev, 0xB7, 0, &count, 1), out = 0;

  if (n < 0)
    return n;
  if (n < 1)
    return 0;
  /* The vendor tool shows these newest first: index count-1 down to 0. */
  for (int i = (int)count - 1; i >= 0 && out < max; i--) {
    n = proto_get(dev, 0xC4, proto_index_value((unsigned)i), rec, sizeof(rec));
    if (n < 0)
      return n;
    if (rec[2] == '\0')
      continue;
    ricoh_fax_t *f = &faxes[out++];
    f->number = s16(rec);
    field(f->date, sizeof(f->date), rec + 2, 20);
    f->type = rec[22];
    field(f->time, sizeof(f->time), rec + 23, 5);
    field(f->destination, sizeof(f->destination), rec + 28, 40);
    f->pages = s16(rec + 68);
    f->ok = rec[70];
  }
  return out;
}

int proto_print_report(ricoh_dev_t *dev, int index) {
  unsigned char b = (unsigned char)index;
  if (index < 0 || index > 4)
    return LIBUSB_ERROR_INVALID_PARAM;
  return proto_set(dev, 0xA2, 0, &b, 1);
}

int proto_print_registration_sheet(ricoh_dev_t *dev) {
  return proto_set(dev, 0xBB, 0, NULL, 0);
}

bool proto_ping(ricoh_dev_t *dev) {
  unsigned char b[1];
  return proto_get(dev, 0xA4, 0, b, 1) >= 1;
}
