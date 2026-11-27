/*
 * The ricoh-sp1xx commands as a library (built with -DRICOH_TOOL_LIBRARY),
 * for front ends that open the printer themselves, such as the Android app.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_TOOLCMD_H
#define RICOH_TOOLCMD_H

#include "ricohusb.h"

#include <stdio.h>

/*
 * Run one command (argv[0] = "status", "info", "counters", "joblog",
 * "schema", "get", "set", "report", ...) on an open printer and write the
 * same JSON as `ricoh-sp1xx --json` to `out`. Returns 0 on success. Not
 * thread-safe: callers serialise all calls.
 */
int ricoh_tool_json(ricoh_dev_t *dev, FILE *out, int argc, char **argv);

#endif
