/*
 * Tiny streaming JSON writer for the ricoh-sp1xx tool.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "json.h"

void json_init(json_t *j, FILE *out) {
  j->out = out;
  j->depth = 0;
  j->first[0] = true;
  j->after_key = false;
}

static void separator(json_t *j) {
  if (j->after_key) {
    j->after_key = false;
    return;
  }
  if (!j->first[j->depth])
    fputc(',', j->out);
  j->first[j->depth] = false;
}

static void json_open_(json_t *j, char c) {
  separator(j);
  fputc(c, j->out);
  if (j->depth < 31)
    j->depth++;
  j->first[j->depth] = true;
}

static void close_(json_t *j, char c) {
  if (j->depth > 0)
    j->depth--;
  fputc(c, j->out);
  if (j->depth == 0) {
    fputc('\n', j->out);
    j->first[0] = true; /* each top-level value is its own line */
  }
}

void json_begin_object(json_t *j) { json_open_(j, '{'); }
void json_end_object(json_t *j) { close_(j, '}'); }
void json_begin_array(json_t *j) { json_open_(j, '['); }
void json_end_array(json_t *j) { close_(j, ']'); }

static void quoted(json_t *j, const char *s) {
  fputc('"', j->out);
  for (; s && *s; s++) {
    unsigned char c = (unsigned char)*s;
    if (c == '"' || c == '\\')
      fprintf(j->out, "\\%c", c);
    else if (c == '\n')
      fputs("\\n", j->out);
    else if (c < 0x20)
      fprintf(j->out, "\\u%04x", c);
    else if (c >= 0x80)
      fputc('?', j->out); /* the printer only reports ASCII */
    else
      fputc(c, j->out);
  }
  fputc('"', j->out);
}

void json_key(json_t *j, const char *key) {
  separator(j);
  quoted(j, key);
  fputc(':', j->out);
  j->after_key = true;
}

void json_string(json_t *j, const char *s) {
  separator(j);
  quoted(j, s);
}

void json_int(json_t *j, long v) {
  separator(j);
  fprintf(j->out, "%ld", v);
}

void json_bool(json_t *j, bool v) {
  separator(j);
  fputs(v ? "true" : "false", j->out);
}

void json_null(json_t *j) {
  separator(j);
  fputs("null", j->out);
}

void json_kv_string(json_t *j, const char *key, const char *s) {
  json_key(j, key);
  if (s)
    json_string(j, s);
  else
    json_null(j);
}

void json_kv_int(json_t *j, const char *key, long v) {
  json_key(j, key);
  json_int(j, v);
}

void json_kv_bool(json_t *j, const char *key, bool v) {
  json_key(j, key);
  json_bool(j, v);
}
