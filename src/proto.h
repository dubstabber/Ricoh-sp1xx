/*
 * Vendor control-request protocol of Ricoh SP 110/111/112 series printers,
 * as used by Ricoh's Smart Organizing Monitor
 * (re/notes/status-monitor-protocol.md).
 *
 * Only user-level features are implemented. Service mode, firmware update,
 * factory default and identity/serial writes are deliberately absent.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_PROTO_H
#define RICOH_PROTO_H

#include "ricohusb.h"

#define PROTO_TIMEOUT_MS 5000      /* GET, as usbprint.sys */
#define PROTO_SET_TIMEOUT_MS 10000 /* SET may commit to NVRAM */

typedef enum { CLASS_PLAIN = 0, CLASS_SU = 1, CLASS_SF = 2 } ricoh_class_t;

/* Exact model, from GET 0xC7 byte 4 (PnP index) or the USB PID. */
typedef struct {
  int pnp_index;       /* 0..8, -1 if unknown */
  const char *name;    /* "SP 112SU" */
  ricoh_class_t klass; /* plain / SU / SF */
  int destination;     /* 0 JPN 1 NA 2 EU 3 ASIA 4 China 5 Taiwan 6 KOREA 7 Other, -1 */
} ricoh_identity_t;

/* GET: bmRequestType 0xC1. Returns bytes received or negative libusb error. */
int proto_get(ricoh_dev_t *dev, uint8_t request, uint16_t value, void *buf,
              uint16_t length);

/* SET transfers started by proto_set (sent or not, never retried). */
extern unsigned proto_sets_sent;

/*
 * SET: bmRequestType 0x41, framed as Windows sends it:
 * data [bRequest][wValue BE][00 00][len LE][payload], wLength = len + 7,
 * wIndex = interface << 8. Never retried. RICOH_DISABLE_WRITES=1 refuses.
 */
int proto_set(ricoh_dev_t *dev, uint8_t request, uint16_t value,
              const void *payload, uint16_t length);

/* Record index -> wValue (index in the high byte; RICOH_INDEX_LOW=1 flips). */
uint16_t proto_index_value(unsigned index);

int proto_identity(ricoh_dev_t *dev, ricoh_identity_t *id);
const char *proto_destination_name(int destination);
const char *proto_model_for_pnp(int pnp, ricoh_class_t *klass);

/* Engine-affecting writes are preceded by GET 0xD2 like the vendor tool. */
void proto_wait_ready(ricoh_dev_t *dev);

typedef struct {
  char serial[16];
  char controller_fw[24];
  char engine_fw[24];
} ricoh_sysinfo_t;
int proto_sysinfo(ricoh_dev_t *dev, ricoh_sysinfo_t *info);

/* Counters (GET 0xC1, 16 x u32). */
#define PROTO_COUNTERS 16
int proto_counters(ricoh_dev_t *dev, uint32_t counters[PROTO_COUNTERS]);
const char *proto_counter_label(int index, ricoh_class_t klass);

/* Print log (GET 0xA9 count, 0xC3 records). */
typedef struct {
  char user[21];
  char file[81];
  int pages;
  char date[21];
  int status; /* 0 completed 1 cancelled 2 error 3 processing */
} ricoh_job_t;
int proto_job_log(ricoh_dev_t *dev, ricoh_job_t *jobs, int max);
/* Whether a job-log entry is the job sent with these PJL FILENAME and
 * TIMESTAMP values, compared as the printer keeps them (80 bytes of
 * printable ASCII, trailing spaces trimmed). */
bool proto_job_is(const ricoh_job_t *j, const char *file, const char *date);
const char *proto_job_status_name(int status);

/* Fax log (SF: GET 0xB7 count, 0xC4 records). */
typedef struct {
  int number;
  char date[21];
  int type; /* 0 TX 1 RX 2 PC FAX */
  char time[6];
  char destination[41];
  int pages;
  int ok;
} ricoh_fax_t;
int proto_fax_log(ricoh_dev_t *dev, ricoh_fax_t *faxes, int max);

/* List / test print: 0 test page, 1 configuration page, 2-4 fax lists. */
int proto_print_report(ricoh_dev_t *dev, int index);

/* Registration test sheet (SET 0xBB). */
int proto_print_registration_sheet(ricoh_dev_t *dev);

/* Liveness: GET 0xA4 (1 byte). */
bool proto_ping(ricoh_dev_t *dev);

#endif
