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

#include "ricohusb.h"
#include "status.h"

#include <cups/backend.h>
#include <cups/cups.h>
#include <cups/sidechannel.h>

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define WRITE_TIMEOUT_MS 5000
#define STATUS_INTERVAL_S 3
#ifndef JOB_POLL_MS
#define JOB_POLL_MS 2000 /* following a job after the data is sent */
#endif

static volatile sig_atomic_t canceled = 0;

static void on_term(int sig) {
  (void)sig;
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
typedef struct {
  char line[256];
  size_t len;
  unsigned long remaining; /* bytes left in the current image chunk */
  bool in_page, in_job;
  char filename[96]; /* PJL FILENAME / TIMESTAMP: find the job in the */
  char timestamp[32]; /* printer's job log afterwards */
} tracker_t;

static void pjl_value(char *dst, size_t size, const char *line) {
  const char *v = strchr(line, '=');
  size_t n;

  if (v == NULL)
    return;
  v++;
  n = strcspn(v, "\r\n");
  if (n >= size)
    n = size - 1;
  memcpy(dst, v, n);
  dst[n] = '\0';
}

static void track(tracker_t *t, const unsigned char *p, size_t n) {
  while (n > 0) {
    if (t->remaining > 0) {
      size_t k = n < t->remaining ? n : (size_t)t->remaining;
      t->remaining -= k;
      p += k;
      n -= k;
      continue;
    }
    if (*p == '\n') {
      t->line[t->len] = '\0';
      if (strstr(t->line, "\033%-12345X@PJL") != NULL)
        t->in_job = true;
      if (!strncmp(t->line, "@PJL SET IMAGELEN=", 18))
        t->remaining = strtoul(t->line + 18, NULL, 10);
      else if (strstr(t->line, "PAGESTATUS=START"))
        t->in_page = true;
      else if (strstr(t->line, "PAGESTATUS=END"))
        t->in_page = false;
      else if (!strncmp(t->line, "@PJL EOJ", 8))
        t->in_job = t->in_page = false;
      else if (!strncmp(t->line, "@PJL SET FILENAME=", 18))
        pjl_value(t->filename, sizeof(t->filename), t->line);
      else if (!strncmp(t->line, "@PJL SET TIMESTAMP=", 19))
        pjl_value(t->timestamp, sizeof(t->timestamp), t->line);
      t->len = 0;
    } else if (t->len + 1 < sizeof(t->line)) {
      t->line[t->len++] = (char)*p;
    }
    p++;
    n--;
  }
}

/* Write all of p, retrying printer-busy timeouts until the deadline. */
static int write_all(ricoh_dev_t *dev, const void *p, size_t n,
                     time_t deadline) {
  const unsigned char *b = p;

  while (n > 0) {
    size_t done = 0;
    int rc = ricoh_usb_write(dev, b, n, WRITE_TIMEOUT_MS, &done);
    b += done;
    n -= done;
    if (rc == 0)
      continue;
    if (rc != LIBUSB_ERROR_TIMEOUT || time(NULL) >= deadline)
      return -1;
  }
  return 0;
}

/*
 * End a canceled raw stream at a valid point: finish a partial PJL line,
 * complete the open image chunk with zeros, then close page and job.
 * Bounded so the backend exits before CUPS kills it (JobKillDelay 30 s).
 */
static void finish_stream(ricoh_dev_t *dev, tracker_t *t) {
  static const unsigned char zeros[4096];
  static const char page_end[] =
      "@PJL SET DOTCOUNT=0\r\n@PJL SET PAGESTATUS=END\r\n";
  static const char job_end[] = "@PJL EOJ\r\n\033%-12345X\r\n";
  time_t deadline = time(NULL) + 20;

  if (t->len > 0 && t->remaining == 0) {
    /* The cut fell inside a PJL line: end it (it may declare a chunk). */
    const char *eol = t->line[t->len - 1] == '\r' ? "\n" : "\r\n";
    if (write_all(dev, eol, strlen(eol), deadline) != 0)
      goto failed;
    track(t, (const unsigned char *)eol, strlen(eol));
  }
  while (t->remaining > 0) {
    size_t k = t->remaining < sizeof(zeros) ? (size_t)t->remaining
                                            : sizeof(zeros);
    if (write_all(dev, zeros, k, deadline) != 0)
      goto failed;
    t->remaining -= k;
  }
  if (t->in_page &&
      write_all(dev, page_end, sizeof(page_end) - 1, deadline) != 0)
    goto failed;
  if (t->in_job && write_all(dev, job_end, sizeof(job_end) - 1, deadline) != 0)
    goto failed;
  return;

failed:
  fprintf(stderr, "WARNING: Could not end the canceled job cleanly; the "
                  "printer discards it after its I/O timeout.\n");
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
static int job_log_status(ricoh_dev_t *dev, const tracker_t *t) {
  ricoh_job_t jobs[2];
  int n = proto_job_log(dev, jobs, 2);

  for (int i = 0; i < n; i++)
    if (!strcmp(jobs[i].date, t->timestamp) &&
        !strncmp(jobs[i].file, t->filename, sizeof(jobs[i].file) - 1))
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
 */
static void wait_for_job(ricoh_dev_t *dev, const tracker_t *t) {
  time_t start = time(NULL), idle_since = 0;
  bool reported_flip = false, listed = false;
  int idle_polls = 0;

  if (!t->timestamp[0])
    return; /* not a stream we can identify */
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
      return; /* never showed up in the job log: nothing to follow */
    if (idle_polls < 2)
      continue; /* printing, waiting for the stack, paper error ... */
    if (st == 0) {
      fprintf(stderr, "INFO: Printed.\n");
      return;
    }
    if (st == 1 || st == 2) {
      fprintf(stderr, "INFO: The printer reports the job as %s.\n",
              st == 1 ? "cancelled" : "failed");
      return;
    }
    if (time(NULL) - idle_since >= 60)
      return; /* idle for a minute but still "Processing": give up */
  }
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
  if (fd == STDIN_FILENO) {
    /*
     * Like CUPS's usb backend: on cancel the filter finishes its page and
     * writes the end-of-job itself, so keep copying until EOF.
     */
    sa.sa_handler = SIG_IGN;
    sigaction(SIGTERM, &sa, NULL);
    canceled = 0;
  }
  /* Our own INFO first, so an alert reported by the poll has the last word. */
  fputs("STATE: -connecting-to-device\n", stderr);
  fprintf(stderr, "INFO: Sending data to printer.\n");
  poll_status(&dev, true);

  for (;;) {
    struct pollfd fds[2] = {{fd, POLLIN, 0}, {CUPS_SC_FD, POLLIN, 0}};
    ssize_t n;
    size_t off = 0;

    if (canceled)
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
      goto out_close;
    }
    if (n == 0) {
      if (--copies > 0 && lseek(fd, 0, SEEK_SET) == 0)
        continue; /* next copy of a raw file */
      break;      /* end of job */
    }

    while (off < (size_t)n && !canceled) {
      size_t done = 0;
      int rc = ricoh_usb_write(&dev, buffer + off, (size_t)n - off,
                               WRITE_TIMEOUT_MS, &done);
      track(&tracker, buffer + off, done);
      off += done;
      total += done;
      if (rc == 0)
        continue;
      if (rc == LIBUSB_ERROR_TIMEOUT) {
        /* Printer is busy or waiting for the user: report why (again, in
           case a filter's INFO replaced the alert text), then retry. */
        last_status.code = -1;
        poll_status(&dev, true);
        continue;
      }
      if (rc == LIBUSB_ERROR_NO_DEVICE) {
        fprintf(stderr, "ERROR: Printer was disconnected.\n");
        result = CUPS_BACKEND_RETRY_CURRENT;
        goto out_close;
      }
      fprintf(stderr, "ERROR: USB write failed: %s\n", libusb_error_name(rc));
      goto out_close;
    }
  }

  if (canceled) {
    fprintf(stderr, "INFO: Job canceled after %zu bytes.\n", total);
    finish_stream(&dev, &tracker);
    result = CUPS_BACKEND_OK;
  } else {
    fprintf(stderr, "INFO: Sent %zu bytes; waiting for the printer.\n",
            total);
    /* A cancel now only stops the waiting: the printer has the data. */
    sa.sa_handler = on_term;
    sigaction(SIGTERM, &sa, NULL);
    wait_for_job(&dev, &tracker);
    result = CUPS_BACKEND_OK;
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
