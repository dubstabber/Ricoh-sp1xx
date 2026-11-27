/*
 * Shared state of the JNI bridge.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef SP1XX_SESSION_H
#define SP1XX_SESSION_H

#include "pjlstream.h"
#include "ricohusb.h"

#include <jni.h>
#include <pthread.h>

/* One open printer (Native.open). */
typedef struct {
  libusb_context *ctx;
  ricoh_dev_t dev;
  /*
   * Where the printer is in our print stream, across jobs: open after a
   * job was cut off while the printer took no data, until its end goes
   * out (Native.endStream). Bulk writes run one at a time (Kotlin's
   * Printer.printLock), so they need no lock here.
   */
  pjl_tracker_t tracker;
  int idle_errors; /* endStream calls in a row: job log "Error", printer idle */
} session_t;

/*
 * Serialises tool commands (tool.c keeps per-command global state) and
 * claiming/releasing the printer interface. A print job's bulk writes do
 * not take it, so status queries keep working while a job is sent.
 */
extern pthread_mutex_t sp1xx_lock;

void sp1xx_throw_io(JNIEnv *env, const char *msg);

#endif
