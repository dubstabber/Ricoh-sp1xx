/*
 * ricohnet - CUPS backend for a Ricoh SP 1xx printer shared by a print
 * server (server-setup.sh), with this driver rendering on this computer.
 *
 *   Device URI: ricohnet://HOST[:PORT]/printers/QUEUE
 *
 * The queue's PPD makes the printer stream here (all of the driver's
 * options); CUPS's own ipp backend then sends it to the server's queue
 * as ipp://HOST[:PORT]/printers/QUEUE: it waits for the server's job,
 * shows the server's printer state on this queue and cancels the job
 * there when it is cancelled here.
 *
 * Why not ipp:// directly: cupsd sets FINAL_CONTENT_TYPE to the format the
 * driver reads (application/vnd.cups-raster) and the ipp backend names the
 * document with it, so the server would run the driver once more on a
 * stream that is not raster and fail. Named application/vnd.cups-raw, the
 * stream goes to the server's backend unchanged; and the ipp backend sends
 * no job options with it, so no "copies" either: the copies are in the
 * stream already.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#ifndef CUPS_SERVERBIN
#define CUPS_SERVERBIN "/usr/lib/cups"
#endif

#define SCHEME "ricohnet://"

int main(int argc, char **argv) {
  const char *uri = getenv("DEVICE_URI");
  const char *serverbin = getenv("CUPS_SERVERBIN");
  char ipp_uri[1024], ipp[1024];

  if (argc == 1) {
    /* Discovery: print servers are set up by hand (ricoh-monitor's Print
       server..., or lpadmin), not found here. */
    puts("network ricohnet \"Unknown\" \"Ricoh SP 1xx through a print server\"");
    return 0;
  }
  if (argc < 6 || argc > 7) {
    fprintf(stderr, "Usage: %s job-id user title copies options [file]\n",
            argv[0]);
    return 1;
  }
  if (uri == NULL)
    uri = argv[0];
  if (strncmp(uri, SCHEME, strlen(SCHEME)) != 0 ||
      uri[strlen(SCHEME)] == '\0' || uri[strlen(SCHEME)] == '/') {
    fprintf(stderr, "ERROR: Not a ricohnet:// device URI: %s\n", uri);
    return 1; /* CUPS_BACKEND_FAILED */
  }
  if ((size_t)snprintf(ipp_uri, sizeof(ipp_uri), "ipp://%s",
                       uri + strlen(SCHEME)) >= sizeof(ipp_uri) ||
      (size_t)snprintf(ipp, sizeof(ipp), "%s/backend/ipp",
                       serverbin && *serverbin ? serverbin : CUPS_SERVERBIN) >=
          sizeof(ipp)) {
    fputs("ERROR: Device URI too long\n", stderr);
    return 1;
  }
  if (setenv("DEVICE_URI", ipp_uri, 1) != 0 ||
      setenv("FINAL_CONTENT_TYPE", "application/vnd.cups-raw", 1) != 0) {
    perror("ERROR: setenv");
    return 1;
  }
  argv[0] = ipp_uri; /* backends get their device URI as argv[0] */
  execv(ipp, argv);
  fprintf(stderr, "ERROR: Cannot run %s: %s\n", ipp, strerror(errno));
  return 1;
}
