/*
 * Printing from the Android app: the project's render/halftone/JBIG/spool
 * pipeline (src/render.c, src/spool.c, src/ddst.c) fed with page strips
 * that Kotlin draws into a Bitmap, written to the printer's bulk endpoint.
 *
 * Kotlin drives a job: printBegin, printPage per page, printEnd, printFree.
 * printCancel may be called from any thread until printFree. With a "file"
 * option the stream goes to that file instead (network printing, where the
 * print server sends it on; no USB session is needed then), as it does
 * with "capture" (debug builds). scanPreview reads a page through the same
 * strips for the preview of the Scanned text option (src/scantext.c).
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "ddst.h"
#include "pjlstream.h"
#include "proto.h"
#include "render.h"
#include "scantext.h"
#include "session.h"
#include "spool.h"
#include "status.h"

#include <android/bitmap.h>
#include <errno.h>
#include <jni.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <time.h>

#define WRITE_TIMEOUT_MS 2000

typedef struct {
  session_t *s;
  render_settings_t settings;
  render_t render;
  ddst_out_t out;
  ddst_job_t job;
  spool_t spool;
  char user[64], title[96];
  volatile sig_atomic_t cancel;    /* stop after the current page */
  volatile sig_atomic_t abort_now; /* stop writing at once */
  volatile long long sent;         /* bytes accepted by the printer */
  volatile int pages_sent;         /* pages written (copies included) */
  int usb_error;
  bool claimed;
  bool started;    /* job data went out (s->tracker follows the stream) */
  time_t deadline; /* for ending a cut stream */
  FILE *capture; /* the stream goes to this file instead (file, capture) */
  char capture_path[512];
  char error[256];

  /* the page being rendered (printPage) */
  JNIEnv *env;
  jobject source;
  jmethodID fill;
  unsigned width, height, next_line;
  unsigned band_top, band_rows, band_capacity;
  unsigned char *band; /* RGBA rows of the current strip */
  bool read_failed;
} job_t;

static void set_error(job_t *j, const char *fmt, const char *arg) {
  if (!j->error[0])
    snprintf(j->error, sizeof(j->error), fmt, arg ? arg : "");
}

/*
 * Bulk OUT for a job, waiting while the printer is busy (printing, out of
 * paper) until "stop now"; *sent gets the bytes that reached the printer.
 */
static int job_write(void *ctx, const void *data, size_t length,
                     size_t *sent) {
  job_t *j = ctx;
  const unsigned char *b = data;

  *sent = 0;
  while (*sent < length) {
    size_t done = 0;
    int rc;

    if (j->abort_now)
      return -1; /* "stop now": printEnd ends the stream */
    rc = ricoh_usb_write(&j->s->dev, b + *sent, length - *sent,
                         WRITE_TIMEOUT_MS, &done);
    *sent += done;
    j->sent += (long long)done;
    if (rc == 0 || rc == LIBUSB_ERROR_TIMEOUT)
      continue;
    j->usb_error = rc;
    return -1;
  }
  return 0;
}

/* ddst_out_t sink: the job's stream, followed in the session's tracker. */
static int usb_write(void *ctx, const void *data, size_t length) {
  job_t *j = ctx;
  size_t sent = 0;
  int rc;

  /* An earlier job cut off while the printer took no data must end
   * first, or the printer reads this job as its image data. (Kotlin
   * normally waits for Native.endStream instead.) */
  if (!j->started && pjl_open(&j->s->tracker) &&
      !pjl_finish(&j->s->tracker, job_write, j))
    return -1;
  j->started = true;
  rc = job_write(j, data, length, &sent);
  pjl_track(&j->s->tracker, data, sent);
  return rc;
}

/* pjl_finish sink after "stop now": ignores the cancel flags, gives up at
 * the deadline. */
static int finish_write(void *ctx, const void *data, size_t length,
                        size_t *sent) {
  job_t *j = ctx;
  const unsigned char *b = data;

  *sent = 0;
  while (*sent < length) {
    size_t done = 0;
    int rc = ricoh_usb_write(&j->s->dev, b + *sent, length - *sent,
                             WRITE_TIMEOUT_MS, &done);
    *sent += done;
    if (rc == 0)
      continue;
    if (rc != LIBUSB_ERROR_TIMEOUT) {
      j->usb_error = rc;
      return -1;
    }
    if (time(NULL) >= j->deadline)
      return -1;
  }
  return 0;
}

/* Why the output stopped taking data. */
static const char *out_failure(const job_t *j) {
  return j->capture != NULL ? "Cannot write the print file (is the storage full?)."
                            : "The printer stopped accepting data.";
}

static void on_page(unsigned number, int copies, void *ctx) {
  job_t *j = ctx;
  (void)number;
  j->pages_sent += copies;
}

static bool option(job_t *j, const char *kv) {
  char key[64];
  const char *eq = strchr(kv, '=');
  const char *value;
  size_t n;

  if (eq == NULL || (n = (size_t)(eq - kv)) == 0 || n >= sizeof(key))
    return false;
  memcpy(key, kv, n);
  key[n] = '\0';
  value = eq + 1;
  if (!strcmp(key, "copies")) {
    long c = strtol(value, NULL, 10);
    j->settings.copies = c < 1 ? 1 : c > 999 ? 999 : (int)c;
    return true;
  }
  if (!strcmp(key, "collate")) {
    j->settings.collate = !strcasecmp(value, "true");
    return true;
  }
  if (!strcmp(key, "file") || !strcmp(key, "capture")) { /* stream to a file */
    snprintf(j->capture_path, sizeof(j->capture_path), "%s", value);
    return true;
  }
  if (!strcmp(key, "duplex")) { /* none | long | short */
    j->settings.duplex = strcasecmp(value, "none") != 0;
    j->settings.tumble = !strcasecmp(value, "short");
    return true;
  }
  return render_set(&j->settings, key, value);
}

JNIEXPORT jlong JNICALL Java_sp1xx_app_Native_printBegin(
    JNIEnv *env, jclass cls, jlong session, jobjectArray options,
    jstring user, jstring title, jstring spool_path) {
  session_t *s = (session_t *)(intptr_t)session;
  job_t *j;
  const char *u, *t, *path;
  jsize n = options != NULL ? (*env)->GetArrayLength(env, options) : 0;
  int rc;

  (void)cls;
  if ((j = calloc(1, sizeof(*j))) == NULL) {
    sp1xx_throw_io(env, "Cannot start the print job.");
    return 0;
  }
  j->s = s; /* NULL for a job written to a file */
  render_settings_defaults(&j->settings);
  for (jsize i = 0; i < n; i++) {
    jstring js = (jstring)(*env)->GetObjectArrayElement(env, options, i);
    const char *kv = js != NULL ? (*env)->GetStringUTFChars(env, js, NULL)
                                : NULL;
    bool ok = kv != NULL && option(j, kv);
    char bad[96];

    snprintf(bad, sizeof(bad), "Unknown print option: %s",
             kv != NULL ? kv : "?");
    if (kv != NULL)
      (*env)->ReleaseStringUTFChars(env, js, kv);
    if (js != NULL)
      (*env)->DeleteLocalRef(env, js);
    if (!ok) {
      free(j);
      sp1xx_throw_io(env, bad);
      return 0;
    }
  }
  u = (*env)->GetStringUTFChars(env, user, NULL);
  t = (*env)->GetStringUTFChars(env, title, NULL);
  snprintf(j->user, sizeof(j->user), "%s", u != NULL ? u : "android");
  snprintf(j->title, sizeof(j->title), "%s", t != NULL ? t : "Android");
  if (u != NULL)
    (*env)->ReleaseStringUTFChars(env, user, u);
  if (t != NULL)
    (*env)->ReleaseStringUTFChars(env, title, t);

  if (j->capture_path[0]) {
    if ((j->capture = fopen(j->capture_path, "wb")) == NULL) {
      free(j);
      sp1xx_throw_io(env, "Cannot create the print file (is the storage full?).");
      return 0;
    }
    rc = 0;
  } else if (s == NULL) {
    free(j);
    sp1xx_throw_io(env, "The printer is not connected.");
    return 0;
  } else {
    pthread_mutex_lock(&sp1xx_lock);
    rc = ricoh_usb_claim(&s->dev);
    pthread_mutex_unlock(&sp1xx_lock);
  }
  if (rc != 0) {
    char msg[128];
    snprintf(msg, sizeof(msg), "Cannot claim the printer interface: %s",
             libusb_error_name(rc));
    free(j);
    sp1xx_throw_io(env, msg);
    return 0;
  }
  j->claimed = j->capture == NULL;

  if (j->capture != NULL)
    ddst_out_init(&j->out, ddst_stdio_write, j->capture);
  else
    ddst_out_init(&j->out, usb_write, j);
  j->job.username = j->user;
  j->job.filename = j->title;
  j->job.timestamp = time(NULL);
  spool_init(&j->spool, &j->out, &j->job, j->settings.copies,
             j->settings.collate, j->settings.duplex, j->settings.skip_blank);
  j->spool.cancel = &j->cancel;
  j->spool.on_page = on_page;
  j->spool.ctx = j;
  /* Bionic's tmpfile() does not work in apps before Android 13. */
  path = (*env)->GetStringUTFChars(env, spool_path, NULL);
  j->spool.file = path != NULL ? fopen(path, "w+b") : NULL;
  if (path != NULL)
    (*env)->ReleaseStringUTFChars(env, spool_path, path);
  render_init(&j->render, &j->settings);
  return (jlong)(intptr_t)j;
}

/* Pixel size of a page as the printer gets it: {width, height}. */
JNIEXPORT jintArray JNICALL Java_sp1xx_app_Native_pageGeometry(
    JNIEnv *env, jclass cls, jdouble width_pt, jdouble height_pt, jint xdpi) {
  render_geometry_t g;
  jint wh[2];
  jintArray out;

  (void)cls;
  if (!render_geometry(width_pt, height_pt, xdpi, 600, &g) || g.landscape) {
    sp1xx_throw_io(env, "This paper size cannot be printed.");
    return NULL;
  }
  wh[0] = (jint)g.width;
  wh[1] = (jint)g.height;
  out = (*env)->NewIntArray(env, 2);
  if (out != NULL)
    (*env)->SetIntArrayRegion(env, out, 0, 2, wh);
  return out;
}

/*
 * source.fillBand(top) of a Strip: the strip's bitmap (a local reference)
 * and its info, checked to hold RGBA rows `width` pixels wide. NULL when
 * Kotlin threw (the exception stays pending; *error NULL) or the strip is
 * wrong (*error says so).
 */
static jobject fill_band(JNIEnv *env, jobject source, jmethodID fill,
                         unsigned top, unsigned width, AndroidBitmapInfo *info,
                         const char **error) {
  jobject bmp = (*env)->CallObjectMethod(env, source, fill, (jint)top);

  *error = NULL;
  if ((*env)->ExceptionCheck(env) || bmp == NULL)
    return NULL;
  if (AndroidBitmap_getInfo(env, bmp, info) != ANDROID_BITMAP_RESULT_SUCCESS ||
      info->format != ANDROID_BITMAP_FORMAT_RGBA_8888 || info->width != width ||
      info->height == 0) {
    (*env)->DeleteLocalRef(env, bmp);
    *error = "Internal error: bad page strip.";
    return NULL;
  }
  return bmp;
}

/* A channel of a premultiplied RGBA pixel with `alpha`, over white paper. */
static inline unsigned char over_white(unsigned c, unsigned alpha) {
  unsigned v = c + (255u - alpha);
  return (unsigned char)(v > 255u ? 255u : v);
}

static bool load_band(job_t *j, unsigned top) {
  JNIEnv *env = j->env;
  AndroidBitmapInfo info;
  const char *error;
  jobject bmp;
  void *pixels;
  unsigned rows;

  bmp = fill_band(env, j->source, j->fill, top, j->width, &info, &error);
  if (bmp == NULL) {
    if (error != NULL)
      set_error(j, "%s", error);
    return false;
  }
  rows = info.height;
  if (top + rows > j->height)
    rows = j->height - top;
  if (rows > j->band_capacity) {
    unsigned char *grown = realloc(j->band, (size_t)rows * j->width * 4);
    if (grown == NULL) {
      (*env)->DeleteLocalRef(env, bmp);
      set_error(j, "Out of memory.%s", NULL);
      return false;
    }
    j->band = grown;
    j->band_capacity = rows;
  }
  if (AndroidBitmap_lockPixels(env, bmp, &pixels) != ANDROID_BITMAP_RESULT_SUCCESS) {
    (*env)->DeleteLocalRef(env, bmp);
    set_error(j, "Internal error: cannot read the page strip.%s", NULL);
    return false;
  }
  for (unsigned r = 0; r < rows; r++)
    memcpy(j->band + (size_t)r * j->width * 4,
           (const unsigned char *)pixels + (size_t)r * info.stride,
           (size_t)j->width * 4);
  AndroidBitmap_unlockPixels(env, bmp);
  (*env)->DeleteLocalRef(env, bmp);
  j->band_top = top;
  j->band_rows = rows;
  return true;
}

/* render_read_fn: one RGB line (255 = white) from the current strip. */
static bool read_line(void *ctx, unsigned char *line) {
  job_t *j = ctx;
  unsigned y = j->next_line++;
  const unsigned char *src;

  if (j->read_failed || j->abort_now)
    return false;
  if (y < j->band_top || y >= j->band_top + j->band_rows) {
    if (!load_band(j, y)) {
      j->read_failed = true;
      return false;
    }
  }
  src = j->band + (size_t)(y - j->band_top) * j->width * 4;
  for (unsigned x = 0; x < j->width; x++, src += 4) {
    line[3 * x] = over_white(src[0], src[3]);
    line[3 * x + 1] = over_white(src[1], src[3]);
    line[3 * x + 2] = over_white(src[2], src[3]);
  }
  return true;
}

JNIEXPORT jboolean JNICALL Java_sp1xx_app_Native_printPage(
    JNIEnv *env, jclass cls, jlong handle, jdouble width_pt, jdouble height_pt,
    jint xdpi, jobject source) {
  job_t *j = (job_t *)(intptr_t)handle;
  render_geometry_t g;
  ddst_image_t image = {0};
  ddst_page_t page;
  jclass sc;
  bool ok;

  (void)cls;
  if (j == NULL || j->cancel || j->abort_now)
    return JNI_FALSE;
  if (!render_geometry(width_pt, height_pt, xdpi, 600, &g) || g.landscape) {
    set_error(j, "This paper size cannot be printed.%s", NULL);
    return JNI_FALSE;
  }
  sc = (*env)->GetObjectClass(env, source);
  j->fill = (*env)->GetMethodID(env, sc, "fillBand", "(I)Landroid/graphics/Bitmap;");
  (*env)->DeleteLocalRef(env, sc);
  if (j->fill == NULL)
    return JNI_FALSE; /* NoSuchMethodError pending */
  j->env = env;
  j->source = source;
  j->width = g.width;
  j->height = g.height;
  j->next_line = 0;
  j->band_top = j->band_rows = 0;
  j->read_failed = false;

  ok = render_page(&j->render, &g, RENDER_RGB24, g.width, g.height,
                   g.width * 3, 0, 0, read_line, j,
                   spool_next_is_back(&j->spool), &image, &page) &&
       !j->read_failed;
  if (ok && !spool_add(&j->spool, &page, &image)) {
    ok = false;
    if (!j->abort_now) /* "stop now" cut the write: not an error */
      set_error(j, "%s", j->out.failed ? out_failure(j)
                                       : "Cannot store the page.");
  }
  /* render_page fails only for memory here (no vendor screens on Android);
     Scanned text needs the most */
  if (!ok && !j->read_failed && !j->abort_now && !j->error[0])
    set_error(j, j->settings.scan_text > 0
                     ? "Not enough memory to print this page with Scanned "
                       "text: try it off.%s"
                     : "Cannot render the page.%s",
              NULL);
  ddst_image_free(&image);
  j->env = NULL;
  j->source = NULL;
  return ok ? JNI_TRUE : JNI_FALSE;
}

/*
 * Ends the job: copies, back sides (duplex) and the job end; after
 * "stop now" the cut stream is ended at a valid point. `complete`: every
 * page of the document was handed to printPage. Returns 0 when everything
 * was printed, 1 when a cancel held something back, -1 on failure.
 */
JNIEXPORT jint JNICALL Java_sp1xx_app_Native_printEnd(JNIEnv *env, jclass cls,
                                                      jlong handle, jboolean pages_ok,
                                                      jboolean complete) {
  job_t *j = (job_t *)(intptr_t)handle;
  bool ok = pages_ok, spool_failed = false;

  (void)env;
  (void)cls;
  if (j == NULL)
    return -1;
  if (!j->abort_now) {
    if (ok || j->cancel) {
      if (!spool_finish(&j->spool)) { /* copies, back sides, job end */
        ok = false;
        spool_failed = true;
        if (!j->abort_now)
          spool_abort(&j->spool); /* no-op once the output failed */
      }
    } else {
      spool_abort(&j->spool); /* end the job cleanly after a failed page */
    }
  }
  /* "stop now", also when it came while copies were being sent. When
   * the printer takes no data, the stream stays open in the session and
   * Kotlin sends its end later (Native.endStream). */
  if (j->abort_now && j->capture == NULL && j->usb_error == 0) {
    j->deadline = time(NULL) + 20;
    if (!pjl_finish(&j->s->tracker, finish_write, j) && j->usb_error == 0) {
      j->error[0] = '\0';
      set_error(j, "The printer took no more data, so part of the job is "
                   "still on the printer.%s", NULL);
    }
  }
  if (j->claimed) {
    pthread_mutex_lock(&sp1xx_lock);
    ricoh_usb_release(&j->s->dev);
    pthread_mutex_unlock(&sp1xx_lock);
    j->claimed = false;
  }
  if (j->usb_error != 0) {
    int e = j->usb_error;
    j->error[0] = '\0';
    if (e == LIBUSB_ERROR_NO_DEVICE || e == LIBUSB_ERROR_IO || e == LIBUSB_ERROR_PIPE)
      set_error(j, "The printer was disconnected.%s", NULL);
    else
      set_error(j, "USB error: %s", libusb_error_name(e));
    return -1;
  }
  if (j->abort_now)
    return 1;
  /* The last buffered part of a file holds the job end: a stream that
   * did not reach the file whole must not count as printed. */
  if (j->capture != NULL && fflush(j->capture) != 0)
    j->out.failed = true;
  if (!ok || j->out.failed) {
    if (!j->error[0] && (spool_failed || j->out.failed))
      set_error(j, "%s", j->out.failed ? out_failure(j)
                                       : "Cannot read the spooled pages.");
    return -1; /* a page error: Kotlin keeps its own message */
  }
  if (j->cancel && (j->spool.skipped > 0 || !complete))
    return 1;
  return 0;
}

JNIEXPORT void JNICALL Java_sp1xx_app_Native_printCancel(JNIEnv *env, jclass cls,
                                                        jlong handle, jboolean now) {
  job_t *j = (job_t *)(intptr_t)handle;

  (void)env;
  (void)cls;
  if (j == NULL)
    return;
  j->cancel = 1;
  if (now)
    j->abort_now = 1;
}

/* {bytes sent, pages sent} */
JNIEXPORT jlongArray JNICALL Java_sp1xx_app_Native_printProgress(JNIEnv *env, jclass cls,
                                                                jlong handle) {
  job_t *j = (job_t *)(intptr_t)handle;
  jlong v[2] = {0, 0};
  jlongArray out;

  (void)cls;
  if (j != NULL) {
    v[0] = (jlong)j->sent;
    v[1] = (jlong)j->pages_sent;
  }
  out = (*env)->NewLongArray(env, 2);
  if (out != NULL)
    (*env)->SetLongArrayRegion(env, out, 0, 2, v);
  return out;
}

JNIEXPORT jstring JNICALL Java_sp1xx_app_Native_printError(JNIEnv *env, jclass cls,
                                                          jlong handle) {
  job_t *j = (job_t *)(intptr_t)handle;

  (void)cls;
  return (*env)->NewStringUTF(env, j != NULL ? j->error : "");
}

/* The PJL TIMESTAMP of the job, as the printer's job log shows it. */
JNIEXPORT jstring JNICALL Java_sp1xx_app_Native_printStamp(JNIEnv *env, jclass cls,
                                                          jlong handle) {
  job_t *j = (job_t *)(intptr_t)handle;
  char stamp[32] = "";
  struct tm tm;

  (void)cls;
  if (j != NULL && localtime_r(&j->job.timestamp, &tm) != NULL)
    strftime(stamp, sizeof(stamp), "%Y/%m/%d %H:%M:%S", &tm);
  return (*env)->NewStringUTF(env, stamp);
}

JNIEXPORT void JNICALL Java_sp1xx_app_Native_printFree(JNIEnv *env, jclass cls,
                                                      jlong handle) {
  job_t *j = (job_t *)(intptr_t)handle;

  (void)env;
  (void)cls;
  if (j == NULL)
    return;
  if (j->claimed) {
    pthread_mutex_lock(&sp1xx_lock);
    ricoh_usb_release(&j->s->dev);
    pthread_mutex_unlock(&sp1xx_lock);
  }
  render_free(&j->render);
  spool_free(&j->spool);
  if (j->capture != NULL)
    fclose(j->capture);
  free(j->band);
  free(j);
}

/* ------------------------------------------------ Scanned text preview */

/*
 * Reads the page (w x h) from a Strip band by band, as printPage does, into
 * grey (255 = white): premultiplied RGBA over white paper, then the vendor
 * weights, as render_page makes RGB lines grey for Scanned text.
 */
static bool read_grey_page(JNIEnv *env, jobject source, jmethodID fill,
                           uint8_t *grey, unsigned w, unsigned h) {
  for (unsigned top = 0; top < h;) {
    AndroidBitmapInfo info;
    const char *error;
    void *pixels;
    unsigned rows;
    jobject bmp = fill_band(env, source, fill, top, w, &info, &error);

    if (bmp == NULL)
      return false; /* a bad strip, or Kotlin threw (left pending) */
    rows = info.height < h - top ? info.height : h - top;
    if (AndroidBitmap_lockPixels(env, bmp, &pixels) != ANDROID_BITMAP_RESULT_SUCCESS) {
      (*env)->DeleteLocalRef(env, bmp);
      return false;
    }
    for (unsigned r = 0; r < rows; r++) {
      const unsigned char *src = (const unsigned char *)pixels + (size_t)r * info.stride;
      uint8_t *dst = grey + (size_t)(top + r) * w;
      for (unsigned x = 0; x < w; x++, src += 4)
        dst[x] = (uint8_t)((74u * over_white(src[0], src[3]) +
                            155u * over_white(src[1], src[3]) +
                            27u * over_white(src[2], src[3])) >> 8);
    }
    AndroidBitmap_unlockPixels(env, bmp);
    (*env)->DeleteLocalRef(env, bmp);
    top += rows;
  }
  return true;
}

/*
 * Box filter: the grey page (w x h) averaged down into opaque grey RGBA
 * pixels (ow x oh, stride bytes per row); each output pixel is the mean of
 * the page pixels it covers.
 */
static bool shrink_grey(const uint8_t *grey, unsigned w, unsigned h,
                        unsigned char *dst, unsigned ow, unsigned oh,
                        size_t stride) {
  uint32_t *sum = malloc((size_t)w * sizeof(*sum)); /* column sums of a band */

  if (sum == NULL)
    return false;
  for (unsigned oy = 0; oy < oh; oy++) {
    unsigned y0 = (unsigned)((uint64_t)oy * h / oh);
    unsigned y1 = (unsigned)((uint64_t)(oy + 1) * h / oh);
    unsigned char *out = dst + (size_t)oy * stride;

    if (y1 <= y0) /* a page smaller than the preview */
      y1 = y0 + 1;
    memset(sum, 0, (size_t)w * sizeof(*sum));
    for (unsigned y = y0; y < y1; y++) {
      const uint8_t *row = grey + (size_t)y * w;
      for (unsigned x = 0; x < w; x++)
        sum[x] += row[x];
    }
    for (unsigned ox = 0; ox < ow; ox++) {
      unsigned x0 = (unsigned)((uint64_t)ox * w / ow);
      unsigned x1 = (unsigned)((uint64_t)(ox + 1) * w / ow);
      uint64_t s = 0, n;
      unsigned char v;

      if (x1 <= x0)
        x1 = x0 + 1;
      for (unsigned x = x0; x < x1; x++)
        s += sum[x];
      n = (uint64_t)(x1 - x0) * (y1 - y0);
      v = (unsigned char)((s + n / 2) / n);
      out[4 * ox] = out[4 * ox + 1] = out[4 * ox + 2] = v;
      out[4 * ox + 3] = 255;
    }
  }
  free(sum);
  return true;
}

/*
 * The preview of a page with Scanned text at `level` (1..3): the page from
 * `source` (a Strip, width x height pixels at 600 dpi) made grey as it
 * prints, processed by scantext_page and averaged down into `out` (an
 * ARGB_8888 Bitmap of any size). False when it cannot be made (out of
 * memory; an exception thrown by the Strip stays pending). The page takes
 * width x height bytes (35 MB for A4) plus the step's maps, freed before
 * returning. Call it off the main thread.
 */
JNIEXPORT jboolean JNICALL Java_sp1xx_app_Native_scanPreview(
    JNIEnv *env, jclass cls, jobject source, jint width, jint height,
    jint level, jobject out) {
  unsigned w = (unsigned)width, h = (unsigned)height;
  AndroidBitmapInfo info;
  void *pixels;
  jmethodID fill;
  jclass sc;
  uint8_t *grey;
  bool ok = false;

  (void)cls;
  if (source == NULL || out == NULL || width <= 0 || height <= 0 ||
      level < 1 || level > 3)
    return JNI_FALSE;
  if (AndroidBitmap_getInfo(env, out, &info) != ANDROID_BITMAP_RESULT_SUCCESS ||
      info.format != ANDROID_BITMAP_FORMAT_RGBA_8888 || info.width == 0 ||
      info.height == 0)
    return JNI_FALSE;
  sc = (*env)->GetObjectClass(env, source);
  fill = (*env)->GetMethodID(env, sc, "fillBand", "(I)Landroid/graphics/Bitmap;");
  (*env)->DeleteLocalRef(env, sc);
  if (fill == NULL)
    return JNI_FALSE; /* NoSuchMethodError pending */
  if ((grey = malloc((size_t)w * h)) == NULL)
    return JNI_FALSE;
  if (read_grey_page(env, source, fill, grey, w, h) &&
      scantext_page(grey, w, h, w, 600, level) && /* false: out of memory */
      AndroidBitmap_lockPixels(env, out, &pixels) == ANDROID_BITMAP_RESULT_SUCCESS) {
    ok = shrink_grey(grey, w, h, pixels, info.width, info.height, info.stride);
    AndroidBitmap_unlockPixels(env, out);
  }
  free(grey);
  return ok ? JNI_TRUE : JNI_FALSE;
}

/* ------------------------------------------------ a cut stream's end */

/* True while the printer holds a job of ours whose end did not go out. */
JNIEXPORT jboolean JNICALL Java_sp1xx_app_Native_streamOpen(JNIEnv *env,
                                                           jclass cls,
                                                           jlong session) {
  session_t *s = (session_t *)(intptr_t)session;

  (void)env;
  (void)cls;
  return s != NULL && pjl_open(&s->tracker) ? JNI_TRUE : JNI_FALSE;
}

typedef struct {
  session_t *s;
  unsigned timeout_ms;
  int error;
} try_t;

/* pjl_finish sink: goes on while the printer takes data, gives up when it
 * took none within the timeout. */
static int try_write(void *ctx, const void *data, size_t length,
                     size_t *sent) {
  try_t *t = ctx;
  const unsigned char *b = data;

  *sent = 0;
  while (*sent < length) {
    size_t done = 0;
    int rc = ricoh_usb_write(&t->s->dev, b + *sent, length - *sent,
                             t->timeout_ms, &done);
    *sent += done;
    if (rc == 0 || (rc == LIBUSB_ERROR_TIMEOUT && done > 0))
      continue;
    if (rc != LIBUSB_ERROR_TIMEOUT)
      t->error = rc;
    return -1;
  }
  return 0;
}

/*
 * Tries to send the rest of a cut stream: 0 it went out, 2 the printer
 * ended the job itself (its job log says Completed or Cancelled, as after
 * Stop and Start on the printer, or Error with the printer idle: the end
 * must not be sent into the next job), 1 the printer took no data within
 * timeout_ms (try again), -1 a USB error. Call it every few seconds and
 * only while no job or scan runs (Printer.printLock).
 */
JNIEXPORT jint JNICALL Java_sp1xx_app_Native_endStream(JNIEnv *env, jclass cls,
                                                      jlong session,
                                                      jint timeout_ms) {
  session_t *s = (session_t *)(intptr_t)session;
  ricoh_job_t jobs[4];
  try_t t = {s, timeout_ms > 0 ? (unsigned)timeout_ms : 1000u, 0};
  int n, rc;
  bool ended;

  (void)env;
  (void)cls;
  if (s == NULL)
    return -1;
  if (!pjl_open(&s->tracker))
    return 0;
  pthread_mutex_lock(&sp1xx_lock);
  n = proto_job_log(&s->dev, jobs, 4);
  pthread_mutex_unlock(&sp1xx_lock);
  for (int i = 0; i < n; i++)
    if (proto_job_is(&jobs[i], s->tracker.filename, s->tracker.timestamp)) {
      int st = jobs[i].status;
      if (st == 2) {
        /* The SP 112SU logs "Error" on a misfeed and still holds the job
         * (it goes on once the paper is fixed): it counts only with the
         * printer idle on two calls in a row, as in the backend's
         * wait_for_job. */
        ricoh_status_t ps;
        bool idle;
        pthread_mutex_lock(&sp1xx_lock);
        idle = ricoh_status_query(&s->dev, &ps, false, CLASS_PLAIN) == 0 &&
               ps.valid && ps.severity == RS_OK;
        pthread_mutex_unlock(&sp1xx_lock);
        if (!idle) {
          s->idle_errors = 0;
          st = 3; /* a misfeed: the printer still holds the job */
        } else if (++s->idle_errors < 2) {
          return 1; /* look again on the next call before trusting it */
        }
      } else {
        s->idle_errors = 0;
      }
      if (st != 3) { /* the printer has ended the job */
        memset(&s->tracker, 0, sizeof(s->tracker));
        s->idle_errors = 0;
        return 2;
      }
      break;
    }
  pthread_mutex_lock(&sp1xx_lock);
  rc = ricoh_usb_claim(&s->dev);
  pthread_mutex_unlock(&sp1xx_lock);
  if (rc != 0)
    return -1;
  ended = pjl_finish(&s->tracker, try_write, &t);
  pthread_mutex_lock(&sp1xx_lock);
  ricoh_usb_release(&s->dev);
  pthread_mutex_unlock(&sp1xx_lock);
  return ended ? 0 : t.error != 0 ? -1 : 1;
}
