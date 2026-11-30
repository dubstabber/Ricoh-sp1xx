/*
 * "Scanned text": makes scanned (image-only) pages print darker and bolder.
 * Grey or faded text becomes solid black, the paper and its grain white;
 * fills, white text on dark boxes and photos keep their tone.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_SCANTEXT_H
#define RICOH_SCANTEXT_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Process a grey page in place (255 = white): the whole algorithm, any size
   >= 1x1. xdpi 600 or 1200 (ydpi is 600); level 1..3 (0 = no change).
   false: out of memory (the page is left unchanged). */
bool scantext_page(uint8_t *grey, unsigned width, unsigned height, size_t stride,
                   int xdpi, int level);

#endif
