/*
 * ricohsp - CUPS backend for Ricoh SP 110/111/112 series USB printers.
 *
 * Sends the print stream over USB (libusb) and, in the same process,
 * polls the printer's vendor status so CUPS shows toner level and
 * printer errors (cover open, out of paper, toner empty, ...).
 *
 *   ricohsp                       discovery
 *   ricohsp job user title copies options [file]
 *
 * Device URI: ricohsp://RICOH/SP%20112SU?serial=XXXX
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "pjlstream.h"
#include "ricohusb.h"
#include "status.h"

#include <cups/backend.h>
#include <cups/cups.h>
#include <cups/sidechannel.h>

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define WRITE_TIMEOUT_MS 5000
#define STATUS_INTERVAL_S 3
#ifndef JOB_POLL_MS
#define JOB_POLL_MS 2000 /* following a job after the data is sent */
#endif
/*
 * After a cancel (counted from the SIGTERM): the filter's output is cut at
 * the latest this many seconds later (at once when the printer takes no
 * data), and the stream must be ended or saved by CANCEL_END_S: CUPS kills
 * a canceled backend after its JobKillDelay (30 s). Writes while ending it
 * are shortened to the time left.
 */
#ifndef CANCEL_CUT_S
#define CANCEL_CUT_S 10
#endif
#ifndef CANCEL_END_S
#define CANCEL_END_S 22
#endif

static volatile sig_atomic_t canceled = 0;
static volatile time_t canceled_at; /* when SIGTERM came (CUPS counts from it) */

static void on_term(int sig) {
  (void)sig;
  if (!canceled)
    canceled_at = time(NULL); /* async-signal-safe */
  canceled = 1;
}

static void url_encode(const char *in, char *out, size_t size) {
  static const char hex[] = "0123456789ABCDEF";
  size_t o = 0;

  for (; *in && o + 4 < size; in++) {
    unsigned char c = (unsigned char)*in;
    if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
        (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.') {
      out[o++] = (char)c;
    } else {
      out[o++] = '%';
      out[o++] = hex[c >> 4];
      out[o++] = hex[c & 15];
    }
  }
  out[o] = '\0';
}

static void uri_serial(const char *uri, char *serial, size_t size) {
  const char *p = uri ? strstr(uri, "serial=") : NULL;
  size_t n, o = 0;

  serial[0] = '\0';
  if (p == NULL)
    return;
  p += 7;
  n = strcspn(p, "&");
  for (size_t i = 0; i < n && o + 1 < size; i++) {
    if (p[i] == '%' && i + 2 < n) {
      char h[3] = {p[i + 1], p[i + 2], 0};
      serial[o++] = (char)strtol(h, NULL, 16);
      i += 2;
    } else {
      serial[o++] = p[i];
    }
  }
  serial[o] = '\0';
}

static int discover(void) {
  libusb_context *ctx;
  ricoh_found_t found[16];
  int n;

  if (ricoh_usb_init(&ctx) != 0)
    return CUPS_BACKEND_OK;
  n = ricoh_usb_find(ctx, found, 16, true);
  for (int i = 0; i < n; i++) {
    char model[160], make_model[256], serial[160];
    const char *mdl = found[i].model;
    char shortm[128];

    /* "SP 112SU DDST" -> "SP 112SU" for the queue name and URI. */
    snprintf(shortm, sizeof(shortm), "%s", mdl);
    if (strlen(shortm) > 5 && !strcmp(shortm + strlen(shortm) - 5, " DDST"))
      shortm[strlen(shortm) - 5] = '\0';
    url_encode(shortm, model, sizeof(model));
    url_encode(found[i].serial, serial, sizeof(serial));
    snprintf(make_model, sizeof(make_model), "%s %s", found[i].make, shortm);
    printf("direct ricohsp://RICOH/%s?serial=%s \"%s\" \"%s (ricoh-sp1xx)\" "
           "\"%s\" \"\"\n",
           model, serial, make_model, make_model,
           found[i].device_id[0] ? found[i].device_id : "MFG:RICOH;");
  }
  libusb_exit(ctx);
  return CUPS_BACKEND_OK;
}

/* Answer the CUPS side channel (filters may ask for the device ID). */
static void side_channel(ricoh_dev_t *dev) {
  cups_sc_command_t command;
  cups_sc_status_t status;
  char data[2048];
  int datalen = sizeof(data);

  if (cupsSideChannelRead(&command, &status, data, &datalen, 0.0) != 0)
    return;
  switch (command) {
  case CUPS_SC_CMD_GET_DEVICE_ID:
    datalen = (int)strlen(dev->device_id);
    cupsSideChannelWrite(command, CUPS_SC_STATUS_OK, dev->device_id, datalen,
                         1.0);
    break;
  case CUPS_SC_CMD_GET_BIDI:
    data[0] = CUPS_SC_BIDI_NOT_SUPPORTED;
    cupsSideChannelWrite(command, CUPS_SC_STATUS_OK, data, 1, 1.0);
    break;
  case CUPS_SC_CMD_GET_STATE:
    data[0] = CUPS_SC_STATE_ONLINE;
    cupsSideChannelWrite(command, CUPS_SC_STATUS_OK, data, 1, 1.0);
    break;
  case CUPS_SC_CMD_DRAIN_OUTPUT:
  case CUPS_SC_CMD_SOFT_RESET:
    cupsSideChannelWrite(command, CUPS_SC_STATUS_OK, NULL, 0, 1.0);
    break;
  default:
    cupsSideChannelWrite(command, CUPS_SC_STATUS_NOT_IMPLEMENTED, NULL, 0,
                         1.0);
  }
}

/*
 * Follows the DDST framing of the data sent so far, so a canceled raw-file
 * job can be ended at a valid point (inside an IMAGELEN chunk the printer
 * would read our PJL as image data).
 */
typedef pjl_tracker_t tracker_t; /* src/pjlstream.c */
#define track pjl_track

/*
 * Write p, retrying printer-busy timeouts until the deadline; *sent gets
 * the bytes that reached the printer. 0 when all of them did.
 */
static int write_some(ricoh_dev_t *dev, const void *p, size_t n,
                      time_t deadline, size_t *sent) {
  const unsigned char *b = p;

  *sent = 0;
  while (*sent < n) {
    size_t done = 0;
    long left_ms = ((long)deadline - (long)time(NULL)) * 1000;
    int rc;

    if (left_ms <= 0)
      return -1;
    rc = ricoh_usb_write(dev, b + *sent, n - *sent,
                         left_ms < WRITE_TIMEOUT_MS ? (unsigned)left_ms
                                                    : WRITE_TIMEOUT_MS,
                         &done);
    *sent += done;
    if (rc == 0)
      continue;
    if (rc != LIBUSB_ERROR_TIMEOUT)
      return -1;
  }
  return 0;
}

/*
 * End a canceled raw stream at a valid point: finish a partial PJL line,
 * complete the open image chunk with zeros, then close page and job.
 * Bounded so the backend exits before CUPS kills it (JobKillDelay 30 s).
 */
typedef struct {
  ricoh_dev_t *dev;
  time_t deadline;
} finish_ctx_t;

static int finish_write(void *ctx, const void *data, size_t n, size_t *done) {
  finish_ctx_t *f = ctx;
  return write_some(f->dev, data, n, f->deadline, done);
}

/* End a cut stream by the deadline; false if the printer took no data. */
static bool finish_stream(ricoh_dev_t *dev, tracker_t *t, time_t deadline) {
  finish_ctx_t f = {dev, deadline};

  return pjl_finish(t, finish_write, &f);
}

/*
 * A stream the printer took no more data of stays open in the printer: its
 * next job would be read as the cut page's image data. The tracker is kept
 * in CUPS's cache directory, one file per printer, so that the next run
 * sends the stream's end first (end_earlier_job).
 */
static void cut_file(const ricoh_dev_t *dev, char *out, size_t size) {
  const char *dir = getenv("CUPS_CACHEDIR");
  char name[64];
  size_t o = 0;

  for (const char *p = dev->serial; *p && o + 1 < sizeof(name); p++)
    name[o++] = isalnum((unsigned char)*p) || *p == '-' ? *p : '_';
  name[o] = '\0';
  snprintf(out, size, "%s/ricohsp-%s.cut",
           dir != NULL && *dir ? dir : "/var/cache/cups", o ? name : "printer");
}

/*
 * The cache directory is writable by the lp group while the backend runs
 * as root: the temporary file is created afresh (never through an existing
 * name or link), and rename() replaces a link without following it.
 */
static bool save_cut(const char *path, const tracker_t *t) {
  char tmp[4200];
  int fd;
  FILE *f;
  bool ok;

  snprintf(tmp, sizeof(tmp), "%s.new", path);
  unlink(tmp);
  if ((fd = open(tmp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC,
                 0600)) < 0 ||
      (f = fdopen(fd, "w")) == NULL) {
    fprintf(stderr, "WARNING: Cannot write %s: %s\n", tmp, strerror(errno));
    if (fd >= 0)
      close(fd);
    return false;
  }
  ok = pjl_save(t, f);
  ok = fflush(f) == 0 && fsync(fd) == 0 && ok;
  ok = fclose(f) == 0 && ok && rename(tmp, path) == 0;
  if (!ok) {
    fprintf(stderr, "WARNING: Cannot save %s: %s\n", path, strerror(errno));
    unlink(tmp);
  }
  return ok;
}

/* Loads a cut file this backend wrote (a regular file of its own user);
 * anything else is removed. */
static bool load_cut(const char *path, tracker_t *t) {
  struct stat sb;
  int fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
  FILE *f;
  bool ok;

  if (fd < 0) {
    if (errno != ENOENT)
      unlink(path); /* e.g. a link */
    return false;
  }
  if (fstat(fd, &sb) != 0 || !S_ISREG(sb.st_mode) || sb.st_uid != geteuid() ||
      sb.st_nlink != 1 || (f = fdopen(fd, "r")) == NULL) {
    close(fd);
    fprintf(stderr, "WARNING: Ignoring %s: not written by this backend.\n",
            path);
    unlink(path);
    return false;
  }
  ok = pjl_load(t, f);
  fclose(f);
  if (!ok || !pjl_open(t)) {
    unlink(path);
    return false;
  }
  return true;
}

static ricoh_status_t last_status;
static time_t last_poll;
static ricoh_class_t model_class = CLASS_PLAIN;

static void poll_status(ricoh_dev_t *dev, bool force) {
  ricoh_status_t st;
  time_t now = time(NULL);

  if (!force && now - last_poll < STATUS_INTERVAL_S)
    return;
  last_poll = now;
  if (ricoh_status_query(dev, &st, false, model_class) == 0)
    ricoh_status_report_cups(&st, &last_status, stderr);
  else
    ricoh_status_report_cups(NULL, &last_status, stderr);
}

/* Status of our job in the printer's job log: 0-3, or -1 if not listed. */
static bool usb_gone; /* a transfer said the printer was disconnected */

/* The job's status in the printer's job log (0 completed, 1 cancelled,
 * 2 error, 3 processing), -1 if not listed, -2 if the log is unreadable. */
static int job_log_status(ricoh_dev_t *dev, const tracker_t *t) {
  ricoh_job_t jobs[4];
  int n = proto_job_log(dev, jobs, 4);

  if (n < 0) {
    if (n == LIBUSB_ERROR_NO_DEVICE)
      usb_gone = true;
    return -2;
  }
  for (int i = 0; i < n; i++)
    if (proto_job_is(&jobs[i], t->filename, t->timestamp))
      return jobs[i].status;
  return -1;
}

/*
 * The printer buffers whole jobs, so the data is usually sent long before
 * the paper comes out. Follow the job in the printer's own job log (found
 * by the PJL TIMESTAMP and FILENAME we sent), so CUPS shows "Turn the paper
 * over", paper or cover problems as they happen.
 *
 * The log entry is not final while the printer is still at work: after a
 * misfeed it reads "Error" although the job goes on once the paper is
 * fixed (seen on an SP 112SU). So a result only counts when the printer is
 * idle (ready or in energy saver) on two polls in a row.
 *
 * Returns JOB_CANCELLED when the printer cancelled the job (Stop on the
 * printer), else JOB_DONE (printed, "failed", or no result to wait for).
 * The printer's verdict goes out as a WARNING: CUPS keeps a warning as the
 * job's job-printer-state-message once the job has ended, an INFO line it
 * clears, so clients (the Android app, through a print server) can tell.
 */
enum { JOB_DONE, JOB_CANCELLED };

static int wait_for_job(ricoh_dev_t *dev, const tracker_t *t) {
  time_t start = time(NULL), idle_since = 0;
  bool reported_flip = false, listed = false;
  int idle_polls = 0;

  if (!t->timestamp[0])
    return JOB_DONE; /* not a stream we can identify */
  while (!canceled && time(NULL) - start < 3600) {
    int st;
    struct timespec pause = {JOB_POLL_MS / 1000,
                             (JOB_POLL_MS % 1000) * 1000000L};

    nanosleep(&pause, NULL);
    poll_status(dev, true);
    if (last_status.valid && last_status.severity == RS_OK) {
      if (idle_polls++ == 0)
        idle_since = time(NULL);
    } else {
      idle_polls = 0;
    }
    if (last_status.code == 102036 && !reported_flip) {
      fprintf(stderr, "INFO: Front sides printed: put all printed sheets "
                      "back in the empty paper tray in the same order, turned "
                      "over like a book page (blank side up, same edge first), "
                      "then press Start.\n");
      reported_flip = true;
    }
    st = job_log_status(dev, t);
    if (st >= 0)
      listed = true;
    else if (!listed && time(NULL) - start >= 30)
      return JOB_DONE; /* never showed up in the job log: nothing to follow */
    if (idle_polls < 2)
      continue; /* printing, waiting for the stack, paper error ... */
    if (st == 0) {
      fprintf(stderr, "INFO: Printed.\n");
      return JOB_DONE;
    }
    if (st == 1 || st == 2) {
      fprintf(stderr, "WARNING: The printer reports the job as %s.\n",
              st == 1 ? "cancelled" : "failed");
      return st == 1 ? JOB_CANCELLED : JOB_DONE;
    }
    if (time(NULL) - idle_since >= 60)
      return JOB_DONE; /* idle for a minute but still "Processing": give up */
  }
  return JOB_DONE;
}

/* pjl_finish sink for end_earlier_job: gives up when the printer takes no
 * data within a couple of seconds. */
static int try_write(void *ctx, const void *data, size_t n, size_t *sent) {
  ricoh_dev_t *dev = ctx;
  const unsigned char *b = data;

  *sent = 0;
  while (*sent < n) {
    size_t done = 0;
    int rc = ricoh_usb_write(dev, b + *sent, n - *sent, 2000, &done);
    *sent += done;
    if (rc == 0 || (rc == LIBUSB_ERROR_TIMEOUT && done > 0))
      continue;
    if (rc == LIBUSB_ERROR_NO_DEVICE)
      usb_gone = true;
    return -1;
  }
  return 0;
}

/*
 * An earlier run had to cut a job off while the printer took no data (the
 * cut file): the printer holds it and would read this job as its image
 * data. Its end goes out first, as soon as the printer takes data again
 * (after Stop on the printer), unless the printer has ended the job itself:
 * the job log says Completed or Cancelled (Stop and Start), Error with the
 * printer idle on two polls (it logs Error on a misfeed while it still
 * holds the job), or no longer lists it (a power cycle clears the log, and
 * runs wait for their job, so no later job can come before it). Returns
 * -1 when this job is canceled meanwhile, 1 when the printer was
 * disconnected (the file is kept for the next run either way).
 */
static int end_earlier_job(ricoh_dev_t *dev, const char *path) {
  tracker_t t;
  bool told = false;
  long hint_code = 0;
  int idle_errors = 0;

  if (!load_cut(path, &t))
    return 0;
  fprintf(stderr, "DEBUG: %s: job \"%s\" of %s was cut off.\n", path,
          t.filename, t.timestamp);
  for (;;) {
    int st = t.timestamp[0] ? job_log_status(dev, &t) : -2;
    struct timespec pause = {JOB_POLL_MS / 1000,
                             (JOB_POLL_MS % 1000) * 1000000L};

    if (st == 2) {
      poll_status(dev, true);
      if (last_status.valid && last_status.severity == RS_OK) {
        if (++idle_errors < 2) { /* look again before trusting it */
          nanosleep(&pause, NULL);
          continue;
        }
      } else {
        idle_errors = 0;
        st = 3; /* a misfeed: the printer still holds the job */
      }
    } else {
      idle_errors = 0;
    }
    if (st >= -1 && st <= 2) {
      fprintf(stderr, "DEBUG: The printer has ended the cut job itself "
                      "(job log: %d).\n", st);
      unlink(path);
      return 0;
    }
    if (pjl_finish(&t, try_write, dev)) {
      fprintf(stderr, "INFO: Ended the earlier canceled job on the printer.\n");
      unlink(path);
      return 0;
    }
    if (!usb_gone) {
      poll_status(dev, !told);
      if (!told || last_status.code != hint_code) {
        /* again after each status change, which has its own INFO */
        fprintf(stderr, "INFO: Part of an earlier canceled job is still on "
                        "the printer: press Stop on the printer.\n");
        hint_code = last_status.code;
        told = true;
      }
    }
    if (usb_gone || canceled) {
      if (!save_cut(path, &t)) /* what went out meanwhile counts */
        unlink(path);         /* never resend from a stale position */
      return usb_gone ? 1 : -1;
    }
    nanosleep(&pause, NULL);
  }
}

/*
 * Whether to stop sending (after a cancel). A raw file stops at once. The
 * filter's output is copied on, as by CUPS's usb backend (on a cancel the
 * filter ends its page and the job itself), unless the printer takes no
 * data or the cancel is CANCEL_CUT_S old: then the stream is cut and ended
 * here, before CUPS kills the backend.
 */
static bool stop_sending(int fd, time_t *cancel_at, bool stalled) {
  if (!canceled)
    return false;
  if (*cancel_at == 0)
    *cancel_at = canceled_at;
  return fd != STDIN_FILENO || stalled ||
         time(NULL) - *cancel_at >= CANCEL_CUT_S;
}

static int open_printer(libusb_context *ctx, ricoh_dev_t *dev,
                        const char *serial) {
  bool waiting = false;

  for (;;) {
    int rc = ricoh_usb_open(ctx, dev, serial, true);
    if (rc == 0) {
      if (waiting)
        fputs("STATE: -connecting-to-device\n", stderr);
      return 0;
    }
    if (canceled)
      return -1;
    if (!waiting) {
      fprintf(stderr, "STATE: +connecting-to-device\n");
      fprintf(stderr, "INFO: Waiting for printer %s to become available "
                      "(%s).\n",
              serial[0] ? serial : "", libusb_error_name(rc));
      waiting = true;
    }
    sleep(5);
  }
}

int main(int argc, char *argv[]) {
  libusb_context *ctx;
  ricoh_dev_t dev;
  char serial[160];
  const char *uri = getenv("DEVICE_URI");
  int fd = STDIN_FILENO, result = CUPS_BACKEND_FAILED, copies = 1;
  unsigned char *buffer;
  size_t total = 0;
  struct sigaction sa;
  tracker_t tracker = {0};
  char cut[4096];
  time_t cancel_at = 0;
  bool stalled = false; /* canceled, and the printer takes no data */

  setvbuf(stderr, NULL, _IONBF, 0);
  if (argc == 1)
    return discover();
  if (argc < 6 || argc > 7) {
    fprintf(stderr, "Usage: %s job-id user title copies options [file]\n",
            argv[0]);
    return CUPS_BACKEND_FAILED;
  }
  memset(&sa, 0, sizeof(sa));
  sa.sa_handler = on_term;
  sigaction(SIGTERM, &sa, NULL);
  signal(SIGPIPE, SIG_IGN);

  if (argc == 7) {
    if ((fd = open(argv[6], O_RDONLY)) < 0) {
      fprintf(stderr, "ERROR: Unable to open print file: %s\n",
              strerror(errno));
      return CUPS_BACKEND_FAILED;
    }
    /* No filter ran (raw job): the backend makes the copies. */
    copies = atoi(argv[4]);
    copies = copies < 1 ? 1 : copies > 999 ? 999 : copies;
  }
  uri_serial(uri ? uri : argv[0], serial, sizeof(serial));
  if (ricoh_usb_init(&ctx) != 0) {
    fprintf(stderr, "ERROR: Unable to initialise libusb.\n");
    return CUPS_BACKEND_FAILED;
  }
  buffer = malloc(65536);
  if (buffer == NULL)
    return CUPS_BACKEND_FAILED;
  memset(&last_status, 0, sizeof(last_status));
  last_status.toner_percent = -2; /* force the first report */

  if (open_printer(ctx, &dev, serial) != 0) {
    result = canceled ? CUPS_BACKEND_OK : CUPS_BACKEND_RETRY;
    goto out;
  }
  {
    ricoh_identity_t id;
    int rc = proto_identity(&dev, &id);
    /* id.klass falls back to the USB product ID when GET 0xC7 fails. */
    model_class = id.klass;
    if (rc != 0)
      fprintf(stderr, "DEBUG: GET 0xC7 failed (%s); model class from the USB "
                      "product ID.\n",
              libusb_error_name(rc));
    fprintf(stderr,
            "DEBUG: Using RICOH %s (%s) serial %s, interface %d, ep 0x%02x\n",
            id.name, dev.model, dev.serial, dev.iface, dev.ep_out);
  }
  cut_file(&dev, cut, sizeof(cut));
  switch (end_earlier_job(&dev, cut)) {
  case 0:
    break;
  case 1:
    fprintf(stderr, "ERROR: Printer was disconnected.\n");
    result = CUPS_BACKEND_RETRY_CURRENT;
    goto out_close;
  default:
    fprintf(stderr, "INFO: Job canceled before it was sent.\n");
    result = CUPS_BACKEND_OK;
    goto out_close;
  }
  /* Our own INFO first, so an alert reported by the poll has the last word. */
  fputs("STATE: -connecting-to-device\n", stderr);
  fprintf(stderr, "INFO: Sending data to printer.\n");
  poll_status(&dev, true);

  for (;;) {
    struct pollfd fds[2] = {{fd, POLLIN, 0}, {CUPS_SC_FD, POLLIN, 0}};
    ssize_t n;
    size_t off = 0;

    if (stop_sending(fd, &cancel_at, stalled))
      break;
    if (poll(fds, 2, 1000) < 0) {
      if (errno == EINTR)
        continue;
      break;
    }
    if (fds[1].revents & POLLIN)
      side_channel(&dev);
    poll_status(&dev, false);
    if (!(fds[0].revents & (POLLIN | POLLHUP)))
      continue;
    n = read(fd, buffer, 65536);
    if (n < 0 && (errno == EINTR || errno == EAGAIN))
      continue;
    if (n < 0) {
      fprintf(stderr, "ERROR: Unable to read print data: %s\n",
              strerror(errno));
      if (pjl_open(&tracker) &&
          !finish_stream(&dev, &tracker, time(NULL) + CANCEL_END_S))
        save_cut(cut, &tracker);
      goto out_close;
    }
    if (n == 0) {
      if (--copies > 0 && lseek(fd, 0, SEEK_SET) == 0)
        continue; /* next copy of a raw file */
      break;      /* end of job */
    }

    while (off < (size_t)n && !stop_sending(fd, &cancel_at, stalled)) {
      size_t done = 0;
      int rc = ricoh_usb_write(&dev, buffer + off, (size_t)n - off,
                               WRITE_TIMEOUT_MS, &done);
      track(&tracker, buffer + off, done);
      off += done;
      total += done;
      if (rc == 0)
        continue;
      if (rc == LIBUSB_ERROR_TIMEOUT) {
        if (canceled && done == 0)
          stalled = true;
        /* Printer is busy or waiting for the user: report why (again, in
           case a filter's INFO replaced the alert text), then retry. */
        last_status.code = -1;
        poll_status(&dev, true);
        continue;
      }
      if (rc == LIBUSB_ERROR_NO_DEVICE) {
        fprintf(stderr, "ERROR: Printer was disconnected.\n");
        result = CUPS_BACKEND_RETRY_CURRENT;
      } else {
        fprintf(stderr, "ERROR: USB write failed: %s\n", libusb_error_name(rc));
      }
      /* The stream may still be open in the printer (a cable pull leaves it
         on): the next run ends it, or drops it if the printer did. */
      if (pjl_open(&tracker))
        save_cut(cut, &tracker);
      goto out_close;
    }
    if (off < (size_t)n)
      break; /* stopped: canceled */
  }

  if (canceled) {
    fprintf(stderr, "INFO: Job canceled after %zu bytes.\n", total);
    if (cancel_at == 0)
      cancel_at = canceled_at;
    if (!finish_stream(&dev, &tracker, cancel_at + CANCEL_END_S)) {
      fprintf(stderr, "WARNING: The printer took no more data, so part of the "
                      "canceled job is still on it.\n");
      if (save_cut(cut, &tracker))
        fprintf(stderr, "INFO: Part of the canceled job is still on the "
                        "printer: press Stop on the printer. The next job ends "
                        "it first.\n");
      else
        fprintf(stderr, "INFO: Part of the canceled job is still on the "
                        "printer: press Stop, wait about a minute, then press "
                        "Start with the tray empty (or switch the printer off "
                        "and on) before printing again.\n");
    }
    result = CUPS_BACKEND_OK;
  } else {
    fprintf(stderr, "INFO: Sent %zu bytes; waiting for the printer.\n",
            total);
    /* A cancel now only stops the waiting: the printer has the data.
       Stop on the printer cancels the job in CUPS too ("canceled at
       device"); unlike a failure exit this never stops the queue. */
    result = wait_for_job(&dev, &tracker) == JOB_CANCELLED
                 ? CUPS_BACKEND_CANCEL
                 : CUPS_BACKEND_OK;
  }
  poll_status(&dev, true);

out_close:
  ricoh_usb_close(&dev);
out:
  free(buffer);
  libusb_exit(ctx);
  if (fd != STDIN_FILENO)
    close(fd);
  return result;
}
