/*
 * JNI bridge of the Android app: opens the printer from the file
 * descriptor of an Android UsbDeviceConnection (libusb without device
 * discovery) and runs ricoh-sp1xx commands, returning their JSON.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "session.h"
#include "toolcmd.h"

#include <jni.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

pthread_mutex_t sp1xx_lock = PTHREAD_MUTEX_INITIALIZER;

#define MAX_ARGS 65 /* a command and "set"'s 64 NAME=VALUE pairs */

/* Commands the app may run: the reads, setting changes ("set"), and the
 * printer's own test and configuration pages ("report test|config"); not
 * write-test or raw requests. */
static const char *const allowed[] = {"status", "info",   "counters", "joblog",
                                      "schema", "get",    "set",      "report"};

void sp1xx_throw_io(JNIEnv *env, const char *msg) {
  jclass c = (*env)->FindClass(env, "java/io/IOException");
  if (c != NULL)
    (*env)->ThrowNew(env, c, msg);
}

static jbyteArray bytes(JNIEnv *env, const char *data, size_t length) {
  jbyteArray out = (*env)->NewByteArray(env, (jsize)length);
  if (out != NULL)
    (*env)->SetByteArrayRegion(env, out, 0, (jsize)length,
                               (const jbyte *)data);
  return out;
}

JNIEXPORT jlong JNICALL Java_sp1xx_app_Native_open(JNIEnv *env, jclass cls,
                                                   jint fd) {
  struct libusb_init_option opt = {.option = LIBUSB_OPTION_NO_DEVICE_DISCOVERY};
  session_t *s = calloc(1, sizeof(*s));
  char msg[160];
  int rc;

  (void)cls;
  if (s == NULL) {
    sp1xx_throw_io(env, "out of memory");
    return 0;
  }
  pthread_mutex_lock(&sp1xx_lock);
  rc = libusb_init_context(&s->ctx, &opt, 1);
  if (rc == 0) {
    rc = ricoh_usb_wrap(s->ctx, (intptr_t)fd, &s->dev, false);
    if (rc != 0)
      libusb_exit(s->ctx);
  }
  pthread_mutex_unlock(&sp1xx_lock);
  if (rc != 0) {
    snprintf(msg, sizeof(msg), "Cannot open the printer: %s",
             libusb_error_name(rc));
    free(s);
    sp1xx_throw_io(env, msg);
    return 0;
  }
  return (jlong)(intptr_t)s;
}

JNIEXPORT jbyteArray JNICALL Java_sp1xx_app_Native_run(JNIEnv *env,
                                                       jclass cls,
                                                       jlong handle,
                                                       jobjectArray args) {
  session_t *s = (session_t *)(intptr_t)handle;
  jsize n = args != NULL ? (*env)->GetArrayLength(env, args) : 0;
  char *argv[MAX_ARGS];
  int argc = 0;
  char *buf = NULL;
  size_t len = 0;
  bool permitted = false;
  jbyteArray out;
  FILE *mem;

  (void)cls;
  if (s == NULL || n < 1 || n > MAX_ARGS) {
    sp1xx_throw_io(env, "bad command");
    return NULL;
  }
  for (jsize i = 0; i < n; i++) {
    jstring js = (jstring)(*env)->GetObjectArrayElement(env, args, i);
    const char *c = js != NULL ? (*env)->GetStringUTFChars(env, js, NULL)
                               : NULL;
    argv[argc++] = strdup(c != NULL ? c : "");
    if (c != NULL)
      (*env)->ReleaseStringUTFChars(env, js, c);
    if (js != NULL)
      (*env)->DeleteLocalRef(env, js);
  }
  for (size_t i = 0; i < sizeof(allowed) / sizeof(allowed[0]); i++)
    if (argv[0] != NULL && !strcmp(argv[0], allowed[i]))
      permitted = true;
  if (permitted && !strcmp(argv[0], "report"))
    permitted = argc == 2 && argv[1] != NULL &&
                (!strcmp(argv[1], "test") || !strcmp(argv[1], "config"));

  if (!permitted) {
    static const char refused[] =
        "{\"error\":\"This command is not available in the app yet.\"}";
    out = bytes(env, refused, sizeof(refused) - 1);
  } else {
    pthread_mutex_lock(&sp1xx_lock);
    mem = open_memstream(&buf, &len);
    if (mem != NULL) {
      ricoh_tool_json(&s->dev, mem, argc, argv);
      fclose(mem);
    }
    pthread_mutex_unlock(&sp1xx_lock);
    if (buf == NULL) {
      sp1xx_throw_io(env, "out of memory");
      out = NULL;
    } else {
      /* Bytes, not a jstring: printer strings need not be valid UTF-8. */
      out = bytes(env, buf, len);
    }
    free(buf);
  }
  for (int i = 0; i < argc; i++)
    free(argv[i]);
  return out;
}

JNIEXPORT void JNICALL Java_sp1xx_app_Native_close(JNIEnv *env, jclass cls,
                                                  jlong handle) {
  session_t *s = (session_t *)(intptr_t)handle;

  (void)env;
  (void)cls;
  if (s == NULL)
    return;
  pthread_mutex_lock(&sp1xx_lock);
  ricoh_usb_close(&s->dev);
  libusb_exit(s->ctx);
  pthread_mutex_unlock(&sp1xx_lock);
  free(s);
}
