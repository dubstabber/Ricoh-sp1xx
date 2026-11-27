/*
 * Scanning from the Android app: the flatbed of the SP 111SU/112SU on USB
 * interface 0, with the protocol of SANE's ricoh2 backend
 * (sane-backends backend/ricoh2.c, GPL-2.0-or-later, by Stanislav
 * Yuzvinsky): 64-byte commands on bulk OUT 0x03, replies and image data on
 * bulk IN 0x85, image data in 61440-byte chunks of whole lines.
 *
 * Unlike the SANE backend this does not reset the USB device before a scan.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "session.h"

#include <jni.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define SCAN_IFACE 0
#define EP_OUT 0x03
#define EP_IN 0x85
#define CMD_SIZE 64
#define CHUNK (240 * 256) /* 61440 */
#define TIMEOUT_MS 20000
#define PIXELS_300 2550   /* per line at 300 dpi */
#define LINE_300 2560     /* bytes per colour plane and line at 300 dpi */
#define LINES_300 3508    /* announced lines at 300 dpi */

typedef struct {
  session_t *s;
  bool color;
  int factor;          /* 1 at 300 dpi, 2 at 600 dpi */
  unsigned pixels;     /* per line */
  unsigned plane;      /* bytes per plane and line, info bytes included */
  unsigned line_bytes; /* bytes per line in a chunk */
  unsigned char *chunk;
  unsigned have, used; /* bytes in chunk, bytes consumed */
  bool claimed, started, finished;
  volatile sig_atomic_t cancel;
  char error[256];
} scan_t;

static int send_cmd(scan_t *sc, const unsigned char *cmd, size_t n,
                    unsigned char *reply, int reply_len) {
  unsigned char buf[CMD_SIZE];
  int done = 0, rc;

  memset(buf, 0, sizeof(buf));
  memcpy(buf, cmd, n);
  rc = libusb_bulk_transfer(sc->s->dev.handle, EP_OUT, buf, CMD_SIZE, &done,
                            TIMEOUT_MS);
  if (rc != 0)
    return rc;
  if (reply_len > 0) {
    rc = libusb_bulk_transfer(sc->s->dev.handle, EP_IN, reply, reply_len,
                              &done, TIMEOUT_MS);
    if (rc != 0)
      return rc;
    if (done != reply_len)
      return LIBUSB_ERROR_IO;
  }
  return 0;
}

static void teardown(scan_t *sc) {
  static const unsigned char cancel_cmd[] = {0x03, 0x0a};
  static const unsigned char end_cmd[] = {0x03, 0x09, 0x01};
  unsigned char reply[1];

  if (!sc->started)
    return;
  send_cmd(sc, cancel_cmd, sizeof(cancel_cmd), NULL, 0);
  send_cmd(sc, end_cmd, sizeof(end_cmd), reply, 1);
  sc->started = false;
}

static void release(scan_t *sc) {
  if (sc->claimed) {
    pthread_mutex_lock(&sp1xx_lock);
    libusb_release_interface(sc->s->dev.handle, SCAN_IFACE);
    pthread_mutex_unlock(&sp1xx_lock);
    sc->claimed = false;
  }
}

static void fail(JNIEnv *env, scan_t *sc, const char *what, int rc) {
  char msg[200];

  snprintf(msg, sizeof(msg), "%s: %s", what, libusb_error_name(rc));
  teardown(sc);
  release(sc);
  free(sc->chunk);
  free(sc);
  sp1xx_throw_io(env, msg);
}

JNIEXPORT jlong JNICALL Java_sp1xx_app_Native_scanBegin(JNIEnv *env, jclass cls,
                                                       jlong session,
                                                       jboolean color,
                                                       jint dpi) {
  session_t *s = (session_t *)(intptr_t)session;
  scan_t *sc;
  unsigned char reply[11];
  unsigned char init[] = {0x03, 0x09, 0x01};
  unsigned char magic0[] = {0x03, 0x0d, 0x0b};
  unsigned char magic1[] = {0x03, 0x0c, 0x11, 0x00, 0x00, 0x00,
                            0x01, 0x02, 0x05, 0xff, 0x00, 0x00,
                            0x00, 0x00, 0xec, 0x13, 0x6c, 0x1b};
  unsigned char magic2[] = {0x03, 0x0b, 0x08};
  unsigned char magic3[] = {0x03, 0x08, 0x04, 0x00, 0x00, 0x00,
                            0x00, 0x50, 0x6d, 0x06, 0x01};
  int rc;

  (void)cls;
  if (s == NULL || (dpi != 300 && dpi != 600) ||
      (sc = calloc(1, sizeof(*sc))) == NULL) {
    sp1xx_throw_io(env, "Cannot start the scan.");
    return 0;
  }
  sc->s = s;
  sc->color = color;
  sc->factor = dpi == 600 ? 2 : 1;
  sc->pixels = PIXELS_300 * (unsigned)sc->factor;
  sc->plane = LINE_300 * (unsigned)sc->factor;
  sc->line_bytes = sc->plane * (color ? 3u : 1u);
  if ((sc->chunk = malloc(CHUNK)) == NULL) {
    free(sc);
    sp1xx_throw_io(env, "Out of memory.");
    return 0;
  }
  pthread_mutex_lock(&sp1xx_lock);
  rc = libusb_claim_interface(s->dev.handle, SCAN_IFACE);
  pthread_mutex_unlock(&sp1xx_lock);
  if (rc != 0) {
    fail(env, sc, "Cannot use the scanner", rc);
    return 0;
  }
  sc->claimed = true;

  if (dpi == 600)
    magic1[6] = 0x02;
  if (color)
    magic1[7] = 0x03;
  sc->started = true; /* from here on, end with the cancel/end commands */
  if ((rc = send_cmd(sc, init, sizeof(init), reply, 1)) != 0 ||
      (rc = send_cmd(sc, magic0, sizeof(magic0), reply, 11)) != 0 ||
      (rc = send_cmd(sc, magic1, sizeof(magic1), NULL, 0)) != 0 ||
      (rc = send_cmd(sc, magic2, sizeof(magic2), reply, 8)) != 0 ||
      (rc = send_cmd(sc, magic3, sizeof(magic3), NULL, 0)) != 0) {
    fail(env, sc, "The scanner did not start", rc);
    return 0;
  }
  return (jlong)(intptr_t)sc;
}

/* Lines a full scan announces (the scanner sends a few less). */
JNIEXPORT jint JNICALL Java_sp1xx_app_Native_scanMaxLines(JNIEnv *env, jclass cls,
                                                         jint dpi) {
  (void)env;
  (void)cls;
  return LINES_300 * (dpi == 600 ? 2 : 1);
}

/*
 * Reads lines into `dst` (a direct ByteBuffer, 1 or 3 bytes per pixel,
 * rows of scanPixels() pixels) starting at row `row`, at most `max_rows`.
 * Returns the number of lines read, 0 at the end of the scan, -1 on error.
 */
JNIEXPORT jint JNICALL Java_sp1xx_app_Native_scanRead(JNIEnv *env, jclass cls,
                                                     jlong handle, jobject dst,
                                                     jint row, jint max_rows) {
  scan_t *sc = (scan_t *)(intptr_t)handle;
  unsigned char *out = (*env)->GetDirectBufferAddress(env, dst);
  jlong capacity = (*env)->GetDirectBufferCapacity(env, dst);
  unsigned bpp, rows = 0;

  (void)cls;
  if (sc == NULL || out == NULL || row < 0 || max_rows <= 0)
    return -1;
  bpp = sc->color ? 3u : 1u;
  while (rows < (unsigned)max_rows) {
    unsigned char *line;
    size_t at = ((size_t)row + rows) * sc->pixels * bpp;

    if (sc->finished || sc->cancel)
      break;
    if (at + (size_t)sc->pixels * bpp > (size_t)capacity)
      break;
    if (sc->used + sc->line_bytes > sc->have) {
      static const unsigned char next[] = {0x03, 0x0e, 0x04, 0, 0, 0, 0,
                                           CHUNK / 256};
      int done = 0, rc;

      if (rows > 0)
        break; /* deliver what we have before blocking again */
      rc = send_cmd(sc, next, sizeof(next), NULL, 0);
      if (rc == 0)
        rc = libusb_bulk_transfer(sc->s->dev.handle, EP_IN, sc->chunk, CHUNK,
                                  &done, TIMEOUT_MS);
      if (rc != 0) {
        snprintf(sc->error, sizeof(sc->error), "Scanner error: %s",
                 libusb_error_name(rc));
        return -1;
      }
      sc->have = (unsigned)done;
      sc->used = 0;
      if (done < (int)sc->line_bytes) { /* zero-length read: the end */
        sc->finished = true;
        break;
      }
    }
    line = sc->chunk + sc->used;
    if (sc->color) {
      unsigned char *o = out + at;
      for (unsigned x = 0; x < sc->pixels; x++) {
        *o++ = line[x];
        *o++ = line[sc->plane + x];
        *o++ = line[2 * sc->plane + x];
      }
    } else {
      memcpy(out + at, line, sc->pixels);
    }
    sc->used += sc->line_bytes;
    rows++;
  }
  return (jint)rows;
}

JNIEXPORT jint JNICALL Java_sp1xx_app_Native_scanPixels(JNIEnv *env, jclass cls,
                                                       jint dpi) {
  (void)env;
  (void)cls;
  return PIXELS_300 * (dpi == 600 ? 2 : 1);
}

JNIEXPORT void JNICALL Java_sp1xx_app_Native_scanCancel(JNIEnv *env, jclass cls,
                                                       jlong handle) {
  scan_t *sc = (scan_t *)(intptr_t)handle;

  (void)env;
  (void)cls;
  if (sc != NULL)
    sc->cancel = 1;
}

JNIEXPORT jstring JNICALL Java_sp1xx_app_Native_scanError(JNIEnv *env, jclass cls,
                                                         jlong handle) {
  scan_t *sc = (scan_t *)(intptr_t)handle;

  (void)cls;
  return (*env)->NewStringUTF(env, sc != NULL ? sc->error : "");
}

/* Ends the scan (cancel/end commands), releases the scanner, frees. */
JNIEXPORT void JNICALL Java_sp1xx_app_Native_scanEnd(JNIEnv *env, jclass cls,
                                                    jlong handle) {
  scan_t *sc = (scan_t *)(intptr_t)handle;

  (void)env;
  (void)cls;
  if (sc == NULL)
    return;
  teardown(sc);
  release(sc);
  free(sc->chunk);
  free(sc);
}
