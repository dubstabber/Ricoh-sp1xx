/*
 * Tiny streaming JSON writer for the ricoh-sp1xx tool.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_JSON_H
#define RICOH_JSON_H

#include <stdbool.h>
#include <stdio.h>

typedef struct {
  FILE *out;
  int depth;
  bool first[32];
  bool after_key;
} json_t;

void json_init(json_t *j, FILE *out);
void json_begin_object(json_t *j);
void json_end_object(json_t *j);
void json_begin_array(json_t *j);
void json_end_array(json_t *j);
void json_key(json_t *j, const char *key);
void json_string(json_t *j, const char *s);
void json_int(json_t *j, long v);
void json_bool(json_t *j, bool v);
void json_null(json_t *j);

/* Convenience: key + value. */
void json_kv_string(json_t *j, const char *key, const char *s);
void json_kv_int(json_t *j, const char *key, long v);
void json_kv_bool(json_t *j, const char *key, bool v);

#endif
