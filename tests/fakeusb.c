/*
 * fakeusb - a minimal libusb-1.0 replacement emulating a Ricoh SP 112SU
 * for tests (linked into the build/test programs instead of libusb).
 *
 * Environment:
 *   FAKEUSB_STATE   file holding the device "registers" (persisted)
 *   FAKEUSB_LOG     append a line per control transfer
 *   FAKEUSB_PRINT   append bulk OUT data (print stream)
 *   FAKEUSB_PID     0x0447 / 0x0448 (default) / 0x0449
 *   FAKEUSB_ABSENT  if set, no device is present
 *   FAKEUSB_CODE    status code reply (default 100001)
 *   FAKEUSB_JOB_STATUS  job log status of the job just printed
 *   FAKEUSB_STALL_AFTER  bulk OUT takes no more data after this many bytes
 *   FAKEUSB_HELD_JOB     "file|date": a job the printer still holds, listed
 *                        in the job log before this run's job
 *   FAKEUSB_HELD_STATUS  its job log status (sequence; default 3 processing)
 *   FAKEUSB_GONE    a path: once that file exists, transfers fail with
 *                   LIBUSB_ERROR_NO_DEVICE (unplugged, switched off)
 *                   (both also take a sequence like "102036x3,100013,100001":
 *                   one step per read, the last value stays)
 *   FAKEUSB_DENY    libusb_open fails with LIBUSB_ERROR_ACCESS
 *   FAKEUSB_FAIL_GET  hex vendor request whose GET times out (e.g. "af")
 *
 * The device validates the Windows (usbprint.sys) SET framing described in
 * re/notes/set-framing-investigation.md: [req][wValue BE][00 00][n LE]
 * [payload] with wIndex 0x0100, and times out on anything else.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _GNU_SOURCE /* memmem */

#include <libusb.h>

#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

struct libusb_context {
  int dummy;
};
struct libusb_device {
  int dummy;
};
struct libusb_device_handle {
  int claimed[4];
};

static struct libusb_device the_device;
static unsigned char regs[256][128];
static int reg_len[256];

static uint16_t pid(void) {
  const char *p = getenv("FAKEUSB_PID");
  return p ? (uint16_t)strtol(p, NULL, 0) : 0x0448;
}

static void logf_(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void logf_(const char *fmt, ...) {
  const char *path = getenv("FAKEUSB_LOG");
  FILE *f;
  va_list ap;

  if (path == NULL || (f = fopen(path, "a")) == NULL)
    return;
  va_start(ap, fmt);
  vfprintf(f, fmt, ap);
  va_end(ap);
  fputc('\n', f);
  fclose(f);
}

static void set_reg(int r, const void *data, int len) {
  memcpy(regs[r], data, (size_t)len);
  reg_len[r] = len;
}

static void defaults(void) {
  static const unsigned char c7[6] = {0, 20, 1, 1, 4, 0}; /* NA, SP 112SU */
  unsigned char sysinfo[127] = {0}, counters[64] = {0}, toner[8] = {0};
  unsigned char reg4[4] = {6, 7, 0, 0};          /* registration 0, +1 */
  unsigned char custom[5] = {0, 210 & 255, 0, 297 & 255, 297 >> 8};
  unsigned char io[2] = {2, 0};                  /* 60 s */
  unsigned char zoom[2] = {100, 0};
  unsigned char count = 2;

  memcpy(sysinfo + 1, "X000T000000", 11);
  memcpy(sysinfo + 14, "1.07", 4);
  memcpy(sysinfo + 34, "1.03", 4);
  counters[0] = 0x39; counters[1] = 0x05;   /* print total 1337 */
  counters[24] = 0x30; counters[25] = 0x05; /* printer 1328 */
  counters[60] = 0x39; counters[61] = 0x05; /* total 1337 */
  toner[6] = 4;                             /* 31-40 % */

  set_reg(0xC7, c7, 6);
  set_reg(0x05, sysinfo, sizeof(sysinfo));
  set_reg(0xC1, counters, 64);
  set_reg(0x95, toner, 8);
  set_reg(0xA4, (unsigned char[]){2}, 1);  /* A4 */
  set_reg(0xA5, (unsigned char[]){12}, 1); /* recycled */
  set_reg(0xCF, (unsigned char[]){1}, 1);  /* NA */
  set_reg(0xCD, (unsigned char[]){0}, 1);
  set_reg(0xD3, (unsigned char[]){1}, 1);
  set_reg(0xD2, (unsigned char[]){1}, 1);
  set_reg(0xA6, custom, 5);
  set_reg(0xBC, reg4, 4);
  set_reg(0xAB, (unsigned char[]){1}, 1);
  set_reg(0xAC, (unsigned char[]){1}, 1);
  set_reg(0xAD, (unsigned char[]){5}, 1);
  set_reg(0xBD, (unsigned char[]){0}, 1);
  set_reg(0xBE, (unsigned char[]){3}, 1); /* density 0 */
  set_reg(0xAF, (unsigned char[]){0}, 1);
  set_reg(0xB4, (unsigned char[]){0}, 1);
  set_reg(0xB5, (unsigned char[]){1}, 1);
  set_reg(0xB6, io, 2);
  set_reg(0xA7, (unsigned char[]){1}, 1);
  set_reg(0xB2, (unsigned char[]){0}, 1);
  set_reg(0xA8, (unsigned char[]){5}, 1);
  set_reg(0xBA, zoom, 2);
  set_reg(0xA9, &count, 1);
}

static void load_state(void) {
  const char *path = getenv("FAKEUSB_STATE");
  FILE *f;

  defaults();
  if (path && (f = fopen(path, "rb")) != NULL) {
    if (fread(regs, sizeof(regs), 1, f) != 1 ||
        fread(reg_len, sizeof(reg_len), 1, f) != 1)
      defaults();
    fclose(f);
  }
}

static void save_state(void) {
  const char *path = getenv("FAKEUSB_STATE");
  FILE *f;

  if (path && (f = fopen(path, "wb")) != NULL) {
    fwrite(regs, sizeof(regs), 1, f);
    fwrite(reg_len, sizeof(reg_len), 1, f);
    fclose(f);
  }
}

int LIBUSB_CALL libusb_init(libusb_context **ctx) {
  static struct libusb_context c;
  *ctx = &c;
  load_state();
  return 0;
}

void LIBUSB_CALL libusb_exit(libusb_context *ctx) { (void)ctx; }

int LIBUSB_CALLV libusb_set_option(libusb_context *ctx,
                                   enum libusb_option option, ...) {
  (void)ctx;
  (void)option;
  return 0;
}

const char *LIBUSB_CALL libusb_error_name(int code) {
  switch (code) {
  case LIBUSB_ERROR_NO_DEVICE:
    return "LIBUSB_ERROR_NO_DEVICE";
  case LIBUSB_ERROR_PIPE:
    return "LIBUSB_ERROR_PIPE";
  case LIBUSB_ERROR_TIMEOUT:
    return "LIBUSB_ERROR_TIMEOUT";
  default:
    return "LIBUSB_ERROR";
  }
}

ssize_t LIBUSB_CALL libusb_get_device_list(libusb_context *ctx,
                                           libusb_device ***list) {
  (void)ctx;
  *list = calloc(2, sizeof(**list));
  if (getenv("FAKEUSB_ABSENT"))
    return 0;
  (*list)[0] = &the_device;
  return 1;
}

void LIBUSB_CALL libusb_free_device_list(libusb_device **list, int unref) {
  (void)unref;
  free(list);
}

int LIBUSB_CALL libusb_get_device_descriptor(
    libusb_device *dev, struct libusb_device_descriptor *d) {
  (void)dev;
  memset(d, 0, sizeof(*d));
  d->idVendor = 0x05ca;
  d->idProduct = pid();
  d->iManufacturer = 1;
  d->iProduct = 2;
  d->iSerialNumber = 3;
  d->bNumConfigurations = 1;
  return 0;
}

static struct libusb_endpoint_descriptor printer_eps[2] = {
    {.bEndpointAddress = 0x02, .bmAttributes = LIBUSB_TRANSFER_TYPE_BULK},
    {.bEndpointAddress = 0x81, .bmAttributes = LIBUSB_TRANSFER_TYPE_BULK}};
static struct libusb_endpoint_descriptor scanner_eps[2] = {
    {.bEndpointAddress = 0x03, .bmAttributes = LIBUSB_TRANSFER_TYPE_BULK},
    {.bEndpointAddress = 0x84, .bmAttributes = LIBUSB_TRANSFER_TYPE_BULK}};

static int build_config(struct libusb_config_descriptor **out) {
  struct libusb_config_descriptor *c = calloc(1, sizeof(*c));
  struct libusb_interface *itf = calloc(2, sizeof(*itf));
  struct libusb_interface_descriptor *alt = calloc(2, sizeof(*alt));
  bool composite = pid() != 0x0447;
  int n = 0;

  if (composite) {
    alt[n].bInterfaceNumber = 0;
    alt[n].bInterfaceClass = 0xff;
    alt[n].bNumEndpoints = 2;
    alt[n].endpoint = scanner_eps;
    itf[n].altsetting = &alt[n];
    itf[n].num_altsetting = 1;
    n++;
  }
  alt[n].bInterfaceNumber = (uint8_t)n;
  alt[n].bInterfaceClass = LIBUSB_CLASS_PRINTER;
  alt[n].bInterfaceSubClass = 1;
  alt[n].bInterfaceProtocol = 2;
  alt[n].bNumEndpoints = 2;
  alt[n].endpoint = printer_eps;
  itf[n].altsetting = &alt[n];
  itf[n].num_altsetting = 1;
  n++;
  c->bNumInterfaces = (uint8_t)n;
  c->bConfigurationValue = 1;
  c->interface = itf;
  *out = c;
  return 0;
}

int LIBUSB_CALL libusb_get_active_config_descriptor(
    libusb_device *dev, struct libusb_config_descriptor **config) {
  (void)dev;
  return build_config(config);
}

int LIBUSB_CALL libusb_get_config_descriptor(
    libusb_device *dev, uint8_t index,
    struct libusb_config_descriptor **config) {
  (void)dev;
  (void)index;
  return build_config(config);
}

void LIBUSB_CALL libusb_free_config_descriptor(
    struct libusb_config_descriptor *config) {
  if (config == NULL)
    return;
  free((void *)config->interface[0].altsetting);
  free((void *)config->interface);
  free(config);
}

int LIBUSB_CALL libusb_open(libusb_device *dev, libusb_device_handle **h) {
  (void)dev;
  if (getenv("FAKEUSB_DENY"))
    return LIBUSB_ERROR_ACCESS;
  *h = calloc(1, sizeof(**h));
  return 0;
}

void LIBUSB_CALL libusb_close(libusb_device_handle *h) { free(h); }

/* Android-style opening from a usbfs fd (ricoh_usb_wrap). */
int LIBUSB_CALL libusb_wrap_sys_device(libusb_context *ctx, intptr_t sys_dev,
                                       libusb_device_handle **h) {
  (void)ctx;
  logf_("WRAP %ld", (long)sys_dev);
  if (getenv("FAKEUSB_ABSENT"))
    return LIBUSB_ERROR_NO_DEVICE;
  if (getenv("FAKEUSB_DENY"))
    return LIBUSB_ERROR_ACCESS;
  *h = calloc(1, sizeof(**h));
  return 0;
}

libusb_device *LIBUSB_CALL libusb_get_device(libusb_device_handle *h) {
  (void)h;
  return &the_device;
}

uint8_t LIBUSB_CALL libusb_get_bus_number(libusb_device *dev) {
  (void)dev;
  return 1;
}

uint8_t LIBUSB_CALL libusb_get_device_address(libusb_device *dev) {
  (void)dev;
  return 5;
}

int LIBUSB_CALL libusb_get_string_descriptor_ascii(libusb_device_handle *h,
                                                   uint8_t index,
                                                   unsigned char *data,
                                                   int length) {
  const char *s = index == 1   ? "RICOH"
                  : index == 2 ? (pid() == 0x0447   ? "SP 112 DDST"
                                  : pid() == 0x0449 ? "SP 112SF DDST"
                                                    : "SP 112SU DDST")
                               : "X000T000000";
  (void)h;
  snprintf((char *)data, (size_t)length, "%s", s);
  return (int)strlen((char *)data);
}

int LIBUSB_CALL libusb_set_auto_detach_kernel_driver(libusb_device_handle *h,
                                                     int enable) {
  (void)h;
  (void)enable;
  return 0;
}

int LIBUSB_CALL libusb_claim_interface(libusb_device_handle *h, int iface) {
  logf_("CLAIM %d", iface);
  if (iface >= 0 && iface < 4)
    h->claimed[iface] = 1;
  return 0;
}

int LIBUSB_CALL libusb_release_interface(libusb_device_handle *h, int iface) {
  if (iface >= 0 && iface < 4)
    h->claimed[iface] = 0;
  return 0;
}

int LIBUSB_CALL libusb_kernel_driver_active(libusb_device_handle *h,
                                            int iface) {
  (void)h;
  (void)iface;
  return 0;
}

int LIBUSB_CALL libusb_detach_kernel_driver(libusb_device_handle *h,
                                            int iface) {
  (void)h;
  (void)iface;
  return 0;
}

int LIBUSB_CALL libusb_set_interface_alt_setting(libusb_device_handle *h,
                                                 int iface, int alt) {
  (void)h;
  (void)iface;
  (void)alt;
  return 0;
}

/* The newest job-log entry follows the PJL of the data printed. */
static char last_file[81], last_stamp[21];

static void scan_pjl(const unsigned char *data, int length) {
  static const char *keys[2] = {"@PJL SET FILENAME=", "@PJL SET TIMESTAMP="};
  char *dst[2] = {last_file, last_stamp};
  size_t cap[2] = {sizeof(last_file), sizeof(last_stamp)};

  for (int k = 0; k < 2; k++) {
    const unsigned char *p =
        memmem(data, (size_t)length, keys[k], strlen(keys[k]));
    if (p != NULL) {
      const unsigned char *v = p + strlen(keys[k]);
      size_t n = 0;
      while (v + n < data + length && v[n] != '\r' && n + 1 < cap[k])
        n++;
      memcpy(dst[k], v, n);
      dst[k][n] = '\0';
    }
  }
}

/* Next value of a "v1xN,v2,..." sequence in env `name` (one per call). */
static long seq_next(const char *name, long dflt) {
  static struct {
    const char *name;
    long calls;
  } counters[4];
  const char *s = getenv(name);
  long call, k = 0, last = dflt;
  int i;

  if (s == NULL || !*s)
    return dflt;
  for (i = 0; i < 4 && counters[i].name && strcmp(counters[i].name, name); i++)
    ;
  if (i == 4)
    return atol(s);
  counters[i].name = name;
  call = counters[i].calls++;
  while (*s) {
    char *end;
    long v = strtol(s, &end, 10), times = 1;
    if (*end == 'x')
      times = strtol(end + 1, &end, 10);
    last = v;
    if (call < k + times)
      return v;
    k += times;
    s = *end == ',' ? end + 1 : end;
    if (end == s && *s != ',' && *s)
      break;
  }
  return last;
}

/* FAKEUSB_GONE names a file: once it exists, the device is unplugged. */
static bool gone(void) {
  const char *path = getenv("FAKEUSB_GONE");
  FILE *f = path != NULL ? fopen(path, "r") : NULL;

  if (f != NULL)
    fclose(f);
  return f != NULL;
}

static const unsigned char *job_record(int index) {
  static unsigned char rec[123];
  const char *held = getenv("FAKEUSB_HELD_JOB");
  const char *bar = held != NULL ? strchr(held, '|') : NULL;

  memset(rec, 0, sizeof(rec));
  if (bar != NULL && index == (last_stamp[0] ? 1 : 0)) {
    size_t n = (size_t)(bar - held);
    memcpy(rec, "user", 4);
    memcpy(rec + 20, held, n < 80 ? n : 79);
    memcpy(rec + 102, bar + 1, strlen(bar + 1) < 20 ? strlen(bar + 1) : 19);
    rec[122] = (unsigned char)seq_next("FAKEUSB_HELD_STATUS", 3);
  } else if (index == 0 && last_stamp[0]) {
    long st = seq_next("FAKEUSB_JOB_STATUS", 0);
    memcpy(rec, "user", 4);
    memcpy(rec + 20, last_file, strlen(last_file));
    rec[100] = 1;
    memcpy(rec + 102, last_stamp, strlen(last_stamp));
    rec[122] = (unsigned char)st;
  } else if (index == 0 || (index == 1 && last_stamp[0])) {
    memcpy(rec, "user", 4);
    memcpy(rec + 20, "testpage.pdf", 12);
    rec[100] = 3;
    memcpy(rec + 102, "2026/01/02 10:00", 16);
    rec[122] = 0;
  } else {
    memcpy(rec, "alice", 5);
    memcpy(rec + 20, "Report Q3", 9);
    rec[100] = 12;
    memcpy(rec + 102, "2026/11/25 09:10", 16);
    rec[122] = 1;
  }
  return rec;
}

int LIBUSB_CALL libusb_control_transfer(libusb_device_handle *h,
                                        uint8_t type, uint8_t request,
                                        uint16_t value, uint16_t index,
                                        unsigned char *data, uint16_t length,
                                        unsigned int timeout) {
  if (gone())
    return LIBUSB_ERROR_NO_DEVICE;
  (void)h;
  (void)timeout;
  logf_("CTRL %02x %02x %04x %04x %u", type, request, value, index, length);

  if (type == 0xA1 && request == 0) { /* GET_DEVICE_ID */
    const char *id = "MFG:RICOH;CMD:PJL,DDST;MDL:SP 112SU DDST;CLS:PRINTER;"
                     "DES:RICOH SP 112SU DDST;";
    int n = (int)strlen(id) + 2;
    if (n > length)
      n = length;
    data[0] = (unsigned char)(n >> 8);
    data[1] = (unsigned char)n;
    memcpy(data + 2, id, (size_t)n - 2);
    return n;
  }
  if (type == 0xC1) {
    int n;
    const char *fail = getenv("FAKEUSB_FAIL_GET");
    if (fail != NULL && strtol(fail, NULL, 16) == request)
      return LIBUSB_ERROR_TIMEOUT;
    if (request == 0x09) {
      char reply[64];
      n = snprintf(reply, sizeof(reply), "CODE=%ld\r\nREADY\r\n",
                   seq_next("FAKEUSB_CODE", 100001));
      if (n > length)
        n = length;
      memcpy(data, reply, (size_t)n);
      return n;
    }
    if (request == 0xC3) {
      int i = value >> 8;
      if ((value & 0xff) != 0 || i >= regs[0xA9][0])
        return LIBUSB_ERROR_PIPE;
      n = length < 123 ? length : 123;
      memcpy(data, job_record(i), (size_t)n);
      return n;
    }
    if (reg_len[request] == 0)
      return LIBUSB_ERROR_PIPE; /* unsupported request: STALL */
    n = reg_len[request] < length ? reg_len[request] : length;
    memcpy(data, regs[request], (size_t)n);
    return n;
  }
  if (type == 0x41) {
    int n;
    uint16_t want_index = pid() == 0x0447 ? 0x0000 : 0x0100;
    /* Windows (usbprint.sys) framing: [req][wValue BE][00 00][n LE][data] */
    if (length < 7 || data[0] != request || data[1] != (value >> 8) ||
        data[2] != (value & 0xff) || data[3] != 0 || data[4] != 0 ||
        (data[5] | (data[6] << 8)) != length - 7 || index != want_index) {
      logf_("BAD-FRAMING %02x", request);
      return LIBUSB_ERROR_TIMEOUT; /* what the real firmware does */
    }
    n = length - 7;
    if (request == 0xA2 || request == 0xBB || request == 0xC2) {
      logf_("ACTION %02x %d", request, n ? data[7] : -1);
      return length;
    }
    if (reg_len[request] == 0 || n != reg_len[request]) {
      logf_("BAD-SET %02x len %d", request, n);
      return LIBUSB_ERROR_PIPE;
    }
    memcpy(regs[request], data + 7, (size_t)n);
    save_state();
    logf_("SET %02x ok", request);
    return length;
  }
  return LIBUSB_ERROR_PIPE;
}

int LIBUSB_CALL libusb_bulk_transfer(libusb_device_handle *h,
                                     unsigned char endpoint,
                                     unsigned char *data, int length,
                                     int *transferred, unsigned int timeout) {
  if (gone())
    return LIBUSB_ERROR_NO_DEVICE;
  const char *path = getenv("FAKEUSB_PRINT");
  const char *stall = getenv("FAKEUSB_STALL_AFTER");
  static long sent; /* bulk OUT bytes taken by this process */
  int rc = 0;
  FILE *f;

  (void)h;
  if (!(endpoint & 0x80) && stall != NULL && sent + length > atol(stall)) {
    struct timespec pause = {0, 20 * 1000000L}; /* (timeout, shortened) */
    length = sent < atol(stall) ? (int)(atol(stall) - sent) : 0;
    rc = LIBUSB_ERROR_TIMEOUT;
    (void)timeout;
    nanosleep(&pause, NULL);
  }
  if (!(endpoint & 0x80)) {
    sent += length;
    scan_pjl(data, length);
  }
  if (!(endpoint & 0x80) && path && (f = fopen(path, "ab")) != NULL) {
    fwrite(data, 1, (size_t)length, f);
    fclose(f);
  }
  *transferred = (endpoint & 0x80) ? 0 : length;
  return rc;
}
