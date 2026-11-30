/*
 * "Scanned text": makes scanned (image-only) pages print darker and bolder.
 * Grey or faded text becomes solid black, the paper and its grain white;
 * fills, white text on dark boxes and photos keep their tone; at Bold and
 * Bolder solid strokes grow by 1 or 2 px per side.
 *
 * The page is first described on a grid of cells (4 rows x 4*sx columns,
 * 0.17 mm; sx = 2 at 1200x600 dpi) by its background, paper and ink levels,
 * its photos, fills and dark fills (sections 3-10 of the algorithm's
 * specification, whose section numbers the comments below use).  Every
 * pixel then gets an ink weight and a tone from the cell values
 * interpolated at its position (11, 12); specks are removed and the solid
 * ink grows (13).  Integer arithmetic only: the output is the same on every
 * platform and identical, bit for bit, to the reference implementation.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "scantext.h"

#include <limits.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint64_t u64;

static inline int popcount(u64 v) {
  v -= (v >> 1) & 0x5555555555555555u;
  v = (v & 0x3333333333333333u) + ((v >> 2) & 0x3333333333333333u);
  v = (v + (v >> 4)) & 0x0f0f0f0f0f0f0f0fu;
  return (int)((v * 0x0101010101010101u) >> 56);
}

#if defined(__GNUC__) || defined(__clang__)
#define CTZ(v) __builtin_ctzll(v)
/* Kept out of line: merged into its caller, the pixel loop runs ~25 %
   more instructions (gcc 16, -O2). */
#define NOINLINE __attribute__((noinline))
#define ALWAYS_INLINE inline __attribute__((always_inline))
#else
#define NOINLINE
#define ALWAYS_INLINE inline
static int CTZ(u64 v) {
  int n = 0;

  for (; !(v & 1); v >>= 1)
    n++;
  return n;
}
#endif

/* Constants (the names of the reference implementation). */
#define MIN_CELLS 16  /* page smaller than 16 x 16 cells: unchanged */
#define RF 6          /* background closing radius (cells): 13 x 13 */
#define RL 2          /* ink-level min radius: 5 x 5 */
#define RO 3          /* dark-fill opening radius: 7 x 7 */
#define RN 3          /* fill-edge test radius: 7 x 7 */
#define RB 12         /* dark-fill square / fill evidence: 25 x 25 */
#define DARK_COV 80   /* dark fill: >= 80 % of its dark-D cells dark */
#define STRIP_MIN 200 /* strip: >= 200 cells, */
#define STRIP_DARK 30 /* raw dark - paper-level cells >= 30 %, */
#define STRIP_EVEN 85 /* skewed: >= 85 % of its lines of even thickness */
#define LV_MIN 64     /* level components: >= 64 flat cells */
#define TXT_M 38      /* dark text: max(FT, 0.15 F99) below the median */
#define TXT_SHARE 2   /* ... on >= 2 % of the flat cells */
#define PIC_IQR 6     /* smooth picture: quartile spread >= 0.06 F99 */
#define LIFT_MIN 16   /* white text in a fill: >= 16 fill cells near D */
#define BAND_LEN 47   /* thin band: >= 47 flat cells long, */
#define BAND_THK 3    /* >= 3 cells thick, */
#define BAND_DEPTH 24 /* >= 24 levels below the background */
#define FILLQ 93      /* fill level: F < 0.93 P */
#define RUN 63        /* fill evidence: a 3 x 127-cell run */
#define SCR_TEX 60    /* screened tint: >= 60 of 13 x 13 cells textured */
#define SCR_MARGIN 20 /* ... and >= 4 flat + 20 */
#define SCR_GROW 4    /* ... grown by 4 cells: no growth seeds there */
#define SO 4          /* paper envelope step per cell (1/16 level), */
#define SD 6          /* ... diagonal */
#define PFLOOR 90     /* paper >= 90/256 of the page's bright level */
#define PAGE_MIN 144  /* bright level below this: page unchanged */
#define PAPER_MIN 25  /* paper cells < 25 %: the whole page is a photo */
#define PH_SHARE 3    /* photo: >= 0.3 % open mid-tone cells (per mille), */
#define PH_MIDS 100   /* or >= 10 % mid-tone cells (per mille), */
#define PH_MIN 64     /* >= 64 cells */
#define NWD 179       /* white point inside dark fills (0.70) */
#define PH_CLOSE 12   /* photo map closing radius */
#define PH_GROW 5     /* photo map dilation radius */
#define PH_TEX 6      /* halftone texture: 13 x 13 textured cells, */
#define PH_TSHARE 20  /* on >= 20 % of a component */
#define NOISE_MAX 12  /* page noise clamp */
#define RC 3          /* dark fill body: a 7 x 7 raw dark square, */
#define BODY_DIV 8    /* or >= 1/8 of the largest one */
#define DARK_RUN 5    /* lines of text: paper runs on >= 5 % */
#define RI 12         /* speck isolation radius (rows; 12sx columns) */
#define RNEAR 12      /* small blobs seed only with larger ink this close */
#define SMAX 50       /* ... and <= 50sx small-blob pixels around */

#define RING 64 /* rows kept by the pixel stage's row rings (>= 55) */

/* ------------------------------------------------------------- memory */

/* Every buffer is registered here, so any failure frees everything. */
#define POOL_MAX 64

typedef struct {
  void *p[POOL_MAX];
  int n;
} pool_t;

static void *pool_get(pool_t *pl, size_t count, size_t size, bool zero) {
  void *p;

  if (pl->n == POOL_MAX || (size && count > SIZE_MAX / size))
    return NULL;
  if (!count || !size)
    count = size = 1;
  p = zero ? calloc(count, size) : malloc(count * size);
  if (p)
    pl->p[pl->n++] = p;
  return p;
}

static void *pool_grow(pool_t *pl, void *p, size_t count, size_t size) {
  void *q;

  if (!p)
    return pool_get(pl, count, size, false);
  if (size && count > SIZE_MAX / size)
    return NULL;
  for (int i = 0; i < pl->n; i++)
    if (pl->p[i] == p) {
      q = realloc(p, count * size);
      if (q)
        pl->p[i] = q;
      return q;
    }
  return NULL;
}

static void pool_put(pool_t *pl, void *p) {
  if (!p)
    return;
  for (int i = 0; i < pl->n; i++)
    if (pl->p[i] == p) {
      pl->p[i] = pl->p[--pl->n];
      free(p);
      return;
    }
}

static void pool_drain(pool_t *pl) {
  while (pl->n)
    free(pl->p[--pl->n]);
}

/* ---------------------------------------------------------- the state */

/* Runs of set cells of one row of a binary cell map, and their connected
   components (c: the union-find parent while labelling, then 0..nc-1). */
typedef struct {
  int32_t x0, x1, c;
} run_t;

typedef struct {
  run_t *r;
  int32_t *row; /* runs of row i: row[i] .. row[i + 1] - 1 */
  int32_t n, cap, nc;
} runs_t;

typedef struct ptab ptab_t;

typedef struct {
  pool_t pool;
  /* the page */
  u8 *g;
  size_t stride;
  int w, h, sx, level;
  /* the cell grid: hc x wc cells; bit maps have ws words per row */
  int hc, wc, ws;
  size_t n, nb;
  int noise, ft, f99, whole_photo;
  uint16_t *r8; /* ratio8 table: r8[a << 8 | b] = RATIO8(a, b) */
  ptab_t *tab;  /* tables of sections 9 and 10 (after section 5) */
  u8 *t8;       /* byte map filter scratch (n) */
  u8 *rowt;     /* row scratch (wc + 256) */
  u64 *tb;      /* bit map filter scratch (nb) */
  u64 *ext;     /* bit row scratch (ws + 2 words) */
  /* byte maps */
  u8 *cmean, *cmin, *cmax, *cpm; /* section 3; cpm becomes Lp, then L */
  u8 *f0, *p, *lb, *o, *d, *dk;  /* f0 becomes F, lb Lt; dk: dark level */
  u8 *lp, *fn;                   /* Lp (L), MINF(F, 3) */
  /* bit maps */
  u64 *flat, *tex1, *screen, *noseed, *photo;
} st_t;

/* ---------------------------------------------------------- arithmetic */

static inline int imin(int a, int b) { return a < b ? a : b; }
static inline int imax(int a, int b) { return a > b ? a : b; }

/* Rounded division (a >= 0, b > 0). */
static inline int rdiv(int a, int b) { return (a + b / 2) / b; }

/* Q8 ramp: 0 at x <= lo, 256 at x >= hi, rounded linear in between. */
static inline int ramp(int x, int lo, int hi) {
  int t = x - lo;

  t = t < 0 ? 0 : t > hi - lo ? hi - lo : t;
  return rdiv(t * 256, hi - lo);
}

/* Q8 ratio a / b, rounded (0 <= a <= 255, 1 <= b <= 255). */
#define R8(s, a, b) ((int)(s)->r8[((unsigned)(a) << 8) | (unsigned)(b)])

/* Smallest v with #(values <= v) >= max(1, ceil(n q / d)); 0 if n = 0. */
static int hist_rank(const uint32_t hist[256], int q, int d) {
  uint64_t n = 0, need, c = 0;

  for (int v = 0; v < 256; v++)
    n += hist[v];
  if (!n)
    return 0;
  need = (n * (uint64_t)q + (uint64_t)d - 1) / (uint64_t)d;
  if (need < 1)
    need = 1;
  for (int v = 0; v < 256; v++) {
    c += hist[v];
    if (c >= need)
      return v;
  }
  return 255;
}

/* Element-wise row operations (separate arrays: they vectorize). */
static void vmin8(u8 *restrict o, const u8 *restrict a, int n) {
  for (int i = 0; i < n; i++)
    o[i] = o[i] < a[i] ? o[i] : a[i];
}

static void vmax8(u8 *restrict o, const u8 *restrict a, int n) {
  for (int i = 0; i < n; i++)
    o[i] = o[i] > a[i] ? o[i] : a[i];
}

static void vor64(u64 *restrict o, const u64 *restrict a, int n) {
  for (int i = 0; i < n; i++)
    o[i] |= a[i];
}

static void vand64(u64 *restrict o, const u64 *restrict a, int n) {
  for (int i = 0; i < n; i++)
    o[i] &= a[i];
}

/* ---------------------------------------------------- bit rows and maps */

static inline u64 lastmask(int nbits) {
  return nbits & 63 ? ((u64)1 << (nbits & 63)) - 1 : ~(u64)0;
}

/* First set (next1) or clear (next0) bit at or after x; 64 ws if none. */
static int next1(const u64 *row, int ws, int x) {
  int i = x >> 6;
  u64 v;

  if (i >= ws)
    return ws * 64;
  v = row[i] & (~(u64)0 << (x & 63));
  while (!v) {
    if (++i == ws)
      return ws * 64;
    v = row[i];
  }
  return i * 64 + CTZ(v);
}

static int next0(const u64 *row, int ws, int x) {
  int i = x >> 6;
  u64 v;

  if (i >= ws)
    return ws * 64;
  v = ~row[i] & (~(u64)0 << (x & 63));
  while (!v) {
    if (++i == ws)
      return ws * 64;
    v = ~row[i];
  }
  return i * 64 + CTZ(v);
}

static inline u64 rangemask(int x0, int x1, int i) {
  u64 m = ~(u64)0;

  if (i == x0 >> 6)
    m &= ~(u64)0 << (x0 & 63);
  if (i == x1 >> 6)
    m &= ~(u64)0 >> (63 - (x1 & 63));
  return m;
}

/* Set bits x0..x1 of a row / count them / any of them set. */
static void row_set(u64 *row, int x0, int x1) {
  for (int i = x0 >> 6; i <= x1 >> 6; i++)
    row[i] |= rangemask(x0, x1, i);
}

static int row_count(const u64 *row, int x0, int x1) {
  int n = 0;

  for (int i = x0 >> 6; i <= x1 >> 6; i++)
    n += popcount(row[i] & rangemask(x0, x1, i));
  return n;
}

static bool row_any(const u64 *row, int x0, int x1) {
  for (int i = x0 >> 6; i <= x1 >> 6; i++)
    if (row[i] & rangemask(x0, x1, i))
      return true;
  return false;
}

/* 64 bits of e (ne words) from bit bp on; bits past the end read as fw. */
static inline u64 wordat(const u64 *e, size_t ne, size_t bp, u64 fw) {
  size_t q = bp >> 6;
  unsigned r = (unsigned)(bp & 63);
  u64 lo = q < ne ? e[q] : fw, hi;

  if (!r)
    return lo;
  hi = q + 1 < ne ? e[q + 1] : fw;
  return (lo >> r) | (hi << (64 - r));
}

/* Window along a bit row: dst bit x = AND (and_) or OR of the src bits
   x + a .. x + b, bits outside the row's nbits reading as fill.
   -64 <= a <= b, b - a < 128.  e: ws + 2 words of scratch.  The window is
   built by doubling (log2 of its length passes); dst padding bits are 0. */
static void hwin(u64 *dst, const u64 *src, int ws, int nbits, int a, int b,
                 bool and_, bool fill, u64 *e) {
  u64 fw = fill ? ~(u64)0 : 0, lm = lastmask(nbits);
  size_t ne = (size_t)ws + 2;
  int len = 1, l = b - a + 1;

  e[0] = fw;
  memcpy(e + 1, src, (size_t)ws * sizeof(u64));
  e[ws] = (e[ws] & lm) | (fw & ~lm);
  e[ws + 1] = fw;
  while (2 * len <= l) {
    for (size_t i = 0; i < ne; i++) {
      u64 nx = i + 1 < ne ? e[i + 1] : fw;
      u64 v = (e[i] >> len) | (nx << (64 - len));

      e[i] = and_ ? e[i] & v : e[i] | v;
    }
    len *= 2;
  }
  for (int i = 0; i < ws; i++) {
    size_t bp = (size_t)(64 * (i + 1) + a);
    u64 v1 = wordat(e, ne, bp, fw);
    u64 v2 = wordat(e, ne, bp + (size_t)(l - len), fw);

    dst[i] = and_ ? v1 & v2 : v1 | v2;
  }
  dst[ws - 1] &= lm;
}

static u64 *bm_new(st_t *s, bool zero) {
  return pool_get(&s->pool, s->nb, sizeof(u64), zero);
}

#define BROW(s, m, i) ((m) + (size_t)(i) * (s)->ws)
#define BGET(s, m, i, j)                                                       \
  ((int)(((m)[(size_t)(i) * (s)->ws + ((j) >> 6)] >> ((j) & 63)) & 1))

/* m = the cells where cond holds (cond may use the cell index k and the
   row and column i, j). */
#define BUILD(s, m, cond)                                                      \
  do {                                                                         \
    for (int i = 0; i < (s)->hc; i++) {                                        \
      u64 *row_ = BROW(s, m, i);                                               \
      size_t k = (size_t)i * (size_t)(s)->wc;                                  \
      for (int w_ = 0; w_ < (s)->ws; w_++) {                                   \
        u64 v_ = 0;                                                            \
        int e_ = imin(64 * w_ + 64, (s)->wc);                                  \
        for (int j = 64 * w_; j < e_; j++, k++)                                \
          v_ |= (u64)((cond) != 0) << (j & 63);                                \
        row_[w_] = v_;                                                         \
      }                                                                        \
    }                                                                          \
  } while (0)

static bool bm_any(const st_t *s, const u64 *m) {
  for (size_t i = 0; i < s->nb; i++)
    if (m[i])
      return true;
  return false;
}

/* Binary MAXF / MINF (edges replicated) and the erosion of CCOUNT(B, ry,
   rx) == (2ry+1)(2rx+1) (outside the grid = not set). */
enum { B_MAX, B_MIN, B_ERODE0 };

static void bm_filter(st_t *s, u64 *dst, const u64 *src, int ry, int rx,
                      int mode) {
  bool and_ = mode != B_MAX;
  int ws = s->ws;
  u64 *t = s->tb;

  for (int i = 0; i < s->hc; i++) {
    if (rx)
      hwin(BROW(s, t, i), BROW(s, src, i), ws, s->wc, -rx, rx, and_,
           mode == B_MIN, s->ext);
    else
      memcpy(BROW(s, t, i), BROW(s, src, i), (size_t)ws * sizeof(u64));
  }
  for (int i = 0; i < s->hc; i++) {
    u64 *o = BROW(s, dst, i);
    int a = i - ry, b = i + ry;

    if (mode == B_ERODE0 && (a < 0 || b >= s->hc)) {
      memset(o, 0, (size_t)ws * sizeof(u64));
      continue;
    }
    a = imax(a, 0);
    b = imin(b, s->hc - 1);
    memcpy(o, BROW(s, t, a), (size_t)ws * sizeof(u64));
    for (int k = a + 1; k <= b; k++)
      if (and_)
        vand64(o, BROW(s, t, k), ws);
      else
        vor64(o, BROW(s, t, k), ws);
  }
}

/* -------------------------------------------------------- byte maps */

/* dst = MINF or MAXF (mx) of src over (2ry+1) x (2rx+1) cells, edges
   replicated (the window clamped to the grid); dst may be src. */
static void b8_filter(st_t *s, u8 *dst, const u8 *src, int ry, int rx,
                      bool mx) {
  int hc = s->hc, wc = s->wc;
  u8 *t = s->t8, *pad = s->rowt;

  for (int i = 0; i < hc; i++) {
    const u8 *a = src + (size_t)i * wc;
    u8 *o = t + (size_t)i * wc;

    if (!rx) {
      memcpy(o, a, (size_t)wc);
      continue;
    }
    memset(pad, a[0], (size_t)rx);
    memcpy(pad + rx, a, (size_t)wc);
    memset(pad + rx + wc, a[wc - 1], (size_t)rx);
    memcpy(o, pad, (size_t)wc);
    for (int k = 1; k <= 2 * rx; k++)
      if (mx)
        vmax8(o, pad + k, wc);
      else
        vmin8(o, pad + k, wc);
  }
  for (int i = 0; i < hc; i++) {
    int a = imax(i - ry, 0), b = imin(i + ry, hc - 1);
    u8 *o = dst + (size_t)i * wc;

    memcpy(o, t + (size_t)a * wc, (size_t)wc);
    for (int k = a + 1; k <= b; k++)
      if (mx)
        vmax8(o, t + (size_t)k * wc, wc);
      else
        vmin8(o, t + (size_t)k * wc, wc);
  }
}

static u8 *b8_new(st_t *s) { return pool_get(&s->pool, s->n, 1, false); }

/* ------------------------------------------------ connected components */

static bool runs_push(st_t *s, runs_t *R, int x0, int x1) {
  if (R->n == R->cap) {
    size_t cap = R->cap ? (size_t)R->cap * 2 : 4096;
    run_t *r;

    if (cap > INT32_MAX)
      return false;
    r = pool_grow(&s->pool, R->r, cap, sizeof(run_t));
    if (!r)
      return false;
    R->r = r;
    R->cap = (int32_t)cap;
  }
  R->r[R->n].x0 = x0;
  R->r[R->n].x1 = x1;
  R->r[R->n].c = R->n;
  R->n++;
  return true;
}

static int32_t uf_find(run_t *r, int32_t k) {
  while (r[k].c != k) {
    r[k].c = r[r[k].c].c;
    k = r[k].c;
  }
  return k;
}

/* Connected components of a binary cell map (8- or 4-connected), as runs.
   Every parent link points to a lower run index, so one ascending pass
   numbers the components. */
static bool label(st_t *s, runs_t *R, const u64 *m, bool conn8) {
  int d = conn8 ? 1 : 0;

  if (!R->row) {
    R->row = pool_get(&s->pool, (size_t)s->hc + 1, sizeof(int32_t), false);
    if (!R->row)
      return false;
  }
  R->n = 0;
  for (int i = 0; i < s->hc; i++) {
    const u64 *row = BROW(s, m, i);
    int32_t start = R->n;

    R->row[i] = start;
    for (int x = next1(row, s->ws, 0); x < s->wc;) {
      int e = next0(row, s->ws, x);

      if (!runs_push(s, R, x, e - 1))
        return false;
      x = next1(row, s->ws, e);
    }
    if (i) {
      run_t *r = R->r;
      int32_t p = R->row[i - 1];

      for (int32_t k = start; k < R->n; k++) {
        while (p < start && r[p].x1 + d < r[k].x0)
          p++;
        for (int32_t q = p; q < start && r[q].x0 <= r[k].x1 + d; q++) {
          int32_t a = uf_find(r, k), b = uf_find(r, q);

          if (a < b)
            r[b].c = a;
          else if (b < a)
            r[a].c = b;
        }
      }
    }
  }
  R->row[s->hc] = R->n;
  R->nc = 0;
  for (int32_t k = 0; k < R->n; k++) {
    int32_t p = R->r[k].c;

    R->r[k].c = p == k ? -1 - R->nc++ : R->r[p].c;
  }
  for (int32_t k = 0; k < R->n; k++)
    R->r[k].c = -1 - R->r[k].c;
  return true;
}

static void runs_free(st_t *s, runs_t *R) {
  pool_put(&s->pool, R->r);
  pool_put(&s->pool, R->row);
  memset(R, 0, sizeof(*R));
}

/* Runs grouped by component: the runs of component c are
   ord[st[c] .. st[c + 1] - 1] (ascending), rowof[k] = the row of run k. */
static bool runs_group(st_t *s, const runs_t *R, int32_t **st, int32_t **ord,
                       int32_t **rowof) {
  int32_t *a = pool_get(&s->pool, (size_t)R->nc + 1, sizeof(int32_t), true);
  int32_t *o = pool_get(&s->pool, (size_t)R->n, sizeof(int32_t), false);
  int32_t *rw = pool_get(&s->pool, (size_t)R->n, sizeof(int32_t), false);

  if (!a || !o || !rw)
    return false;
  for (int32_t k = 0; k < R->n; k++)
    a[R->r[k].c + 1]++;
  for (int32_t c = 0; c < R->nc; c++)
    a[c + 1] += a[c];
  for (int i = 0; i < s->hc; i++)
    for (int32_t k = R->row[i]; k < R->row[i + 1]; k++) {
      rw[k] = i;
      o[a[R->r[k].c]++] = k;
    }
  for (int32_t c = R->nc; c > 0; c--)
    a[c] = a[c - 1];
  a[0] = 0;
  *st = a;
  *ord = o;
  *rowof = rw;
  return true;
}

/* Per component: the number of cells of m in it (cnt), or whether it has
   any (any_). */
static void runs_count(const st_t *s, const runs_t *R, const u64 *m,
                       int32_t *cnt) {
  for (int i = 0; i < s->hc; i++) {
    const u64 *row = BROW(s, m, i);

    for (int32_t k = R->row[i]; k < R->row[i + 1]; k++)
      cnt[R->r[k].c] += row_count(row, R->r[k].x0, R->r[k].x1);
  }
}

static void runs_any(const st_t *s, const runs_t *R, const u64 *m, u8 *any_) {
  for (int i = 0; i < s->hc; i++) {
    const u64 *row = BROW(s, m, i);

    for (int32_t k = R->row[i]; k < R->row[i + 1]; k++)
      if (!any_[R->r[k].c] && row_any(row, R->r[k].x0, R->r[k].x1))
        any_[R->r[k].c] = 1;
  }
}

/* dst |= the cells of the components with sel set. */
static void runs_paint(const st_t *s, const runs_t *R, const u8 *sel,
                       u64 *dst) {
  for (int i = 0; i < s->hc; i++)
    for (int32_t k = R->row[i]; k < R->row[i + 1]; k++)
      if (sel[R->r[k].c])
        row_set(BROW(s, dst, i), R->r[k].x0, R->r[k].x1);
}

/* FILLHOLES: dst = src plus the cells of ~src that cannot be reached from
   the grid border through 4-connected cells of ~src.  dst may be src. */
static bool fill_holes(st_t *s, u64 *dst, const u64 *src) {
  runs_t R = {0};
  u64 *cm = bm_new(s, false), lm = lastmask(s->wc);
  u8 *border;

  if (!cm)
    return false;
  for (int i = 0; i < s->hc; i++) {
    const u64 *a = BROW(s, src, i);
    u64 *b = BROW(s, cm, i);

    for (int x = 0; x < s->ws; x++)
      b[x] = ~a[x];
    b[s->ws - 1] &= lm;
  }
  if (!label(s, &R, cm, false))
    return false;
  pool_put(&s->pool, cm);
  border = pool_get(&s->pool, (size_t)R.nc + 1, 1, true);
  if (!border)
    return false;
  for (int i = 0; i < s->hc; i++)
    for (int32_t k = R.row[i]; k < R.row[i + 1]; k++)
      if (i == 0 || i == s->hc - 1 || R.r[k].x0 == 0 ||
          R.r[k].x1 == s->wc - 1)
        border[R.r[k].c] = 1;
  if (dst != src)
    memcpy(dst, src, s->nb * sizeof(u64));
  for (int i = 0; i < s->hc; i++)
    for (int32_t k = R.row[i]; k < R.row[i + 1]; k++)
      if (!border[R.r[k].c])
        row_set(BROW(s, dst, i), R.r[k].x0, R.r[k].x1);
  pool_put(&s->pool, border);
  runs_free(s, &R);
  return true;
}

/* ------------------------------------------------------ 3. cell stats */

/* Row parts of section 3 (int16 so that they vectorize): sum2 = the sum of
   two rows per column; ps = the darkest pair sum starting at column x over
   the pairs sx apart horizontally (each row) and diagonally (each pair of
   rows); pv = the darkest vertical pair sum. */
static void sum2(int16_t *restrict o, const u8 *restrict a,
                 const u8 *restrict b, int n) {
  for (int i = 0; i < n; i++)
    o[i] = (int16_t)(a[i] + b[i]);
}

static inline int16_t min16(int16_t a, int16_t b) { return a < b ? a : b; }

static void pairs(int16_t *restrict ps, int16_t *restrict pv,
                  const u8 *restrict q0, const u8 *restrict q1,
                  const u8 *restrict q2, const u8 *restrict q3, int n,
                  int sx) {
  for (int x = 0; x < n; x++) {
    int16_t a0 = q0[x], a1 = q1[x], a2 = q2[x], a3 = q3[x];
    int16_t b0 = q0[x + sx], b1 = q1[x + sx], b2 = q2[x + sx];
    int16_t b3 = q3[x + sx];
    int16_t h = min16(min16((int16_t)(a0 + b0), (int16_t)(a1 + b1)),
                      min16((int16_t)(a2 + b2), (int16_t)(a3 + b3)));
    int16_t d = min16(min16((int16_t)(a0 + b1), (int16_t)(a1 + b2)),
                      (int16_t)(a2 + b3));
    int16_t e = min16(min16((int16_t)(b0 + a1), (int16_t)(b1 + a2)),
                      (int16_t)(b2 + a3));

    ps[x] = min16(h, min16(d, e));
    pv[x] = min16(min16((int16_t)(a0 + a1), (int16_t)(a1 + a2)),
                  (int16_t)(a2 + a3));
  }
}

/* cmean, cmin and cmax of the four 2 x 2sx block means, and cpm: the
   darkest rounded average of two neighbouring pixels (horizontal, vertical,
   diagonal, anti-diagonal; sx apart horizontally) inside the cell.  Pixels
   past the page read the nearest page pixel. */
static bool cell_stats(st_t *s) {
  int sx = s->sx, cx = 4 * sx, n = s->wc * cx, pw = n + sx;
  int bsh = sx == 1 ? 2 : 3, csh = sx == 1 ? 4 : 5;
  u8 *buf = pool_get(&s->pool, 4, (size_t)pw, false);
  int16_t *c01 = pool_get(&s->pool, 4, (size_t)n * sizeof(int16_t), false);
  int16_t *c23 = c01 + n, *ps = c23 + n, *pv = ps + n;

  if (!buf || !c01)
    return false;
  for (int i = 0; i < s->hc; i++) {
    const u8 *q[4];
    size_t k = (size_t)i * s->wc;

    for (int r = 0; r < 4; r++) {
      int y = imin(4 * i + r, s->h - 1);
      u8 *d = buf + (size_t)r * pw;

      memcpy(d, s->g + (size_t)y * s->stride, (size_t)(unsigned)s->w);
      memset(d + s->w, d[s->w - 1], (size_t)(unsigned)(pw - s->w));
      q[r] = d;
    }
    sum2(c01, q[0], q[1], n);
    sum2(c23, q[2], q[3], n);
    pairs(ps, pv, q[0], q[1], q[2], q[3], n, sx);
    for (int j = 0; j < s->wc; j++, k++) {
      const int16_t *a = c01 + j * cx, *b = c23 + j * cx;
      const int16_t *e = ps + j * cx, *f = pv + j * cx;
      int s00 = 0, s01 = 0, s10 = 0, s11 = 0, m0, m1, m2, m3, best = 510;

      for (int x = 0; x < 2 * sx; x++) {
        s00 += a[x];
        s01 += a[x + 2 * sx];
        s10 += b[x];
        s11 += b[x + 2 * sx];
      }
      m0 = (s00 + 2 * sx) >> bsh;
      m1 = (s01 + 2 * sx) >> bsh;
      m2 = (s10 + 2 * sx) >> bsh;
      m3 = (s11 + 2 * sx) >> bsh;
      s->cmin[k] = (u8)imin(imin(m0, m1), imin(m2, m3));
      s->cmax[k] = (u8)imax(imax(m0, m1), imax(m2, m3));
      s->cmean[k] = (u8)((s00 + s01 + s10 + s11 + 8 * sx) >> csh);
      for (int x = 0; x < 3 * sx; x++)
        best = imin(best, imin(e[x], f[x]));
      for (int x = 3 * sx; x < 4 * sx; x++)
        best = imin(best, f[x]);
      s->cpm[k] = (u8)((best + 1) >> 1);
    }
  }
  pool_put(&s->pool, buf);
  pool_put(&s->pool, c01);
  return true;
}

/* ------------------------------------- 4. background, noise, flatness */

static void background(st_t *s) {
  uint32_t hist[256] = {0};
  int hb = s->hc / 4, wb = s->wc / 4;

  /* F0 = max(MINF(CLOSE_6(cmean), 1), 8) */
  b8_filter(s, s->f0, s->cmean, RF, RF, true);
  b8_filter(s, s->f0, s->f0, RF, RF, false);
  b8_filter(s, s->f0, s->f0, 1, 1, false);
  for (size_t k = 0; k < s->n; k++)
    if (s->f0[k] < 8)
      s->f0[k] = 8;
  /* page noise: median range of cmean over the 4 x 4-cell paper blocks */
  s->noise = 0;
  if (hb && wb) {
    for (int bi = 0; bi < hb; bi++)
      for (int bj = 0; bj < wb; bj++) {
        int lo = 255, hi = 0, bf = 0;

        for (int i = 4 * bi; i < 4 * bi + 4; i++)
          for (int j = 4 * bj; j < 4 * bj + 4; j++) {
            size_t k = (size_t)i * s->wc + j;

            lo = imin(lo, s->cmean[k]);
            hi = imax(hi, s->cmean[k]);
            bf = imax(bf, s->f0[k]);
          }
        if (100 * lo >= 90 * bf)
          hist[hi - lo]++;
      }
    s->noise = imin(hist_rank(hist, 1, 2), NOISE_MAX);
  }
  s->ft = imax(2 * s->noise + 6, 8);
}

/* ----------------------------------------------- 5. paper level, guards */

/* One row of the paper envelope's vertical step: r = max(r, u - SO,
   u(left) - SD, u(right) - SD), edges replicated. */
static void env_row(int16_t *restrict r, const int16_t *restrict u, int n) {
  int16_t c;

  for (int j = 1; j < n - 1; j++) {
    int16_t a = (int16_t)(u[j] - SO);
    int16_t b = (int16_t)((u[j - 1] > u[j + 1] ? u[j - 1] : u[j + 1]) - SD);

    c = a > b ? a : b;
    r[j] = r[j] > c ? r[j] : c;
  }
  c = (int16_t)imax(u[0] - SO, imax(u[0], u[imin(1, n - 1)]) - SD);
  r[0] = (int16_t)imax(r[0], c);
  c = (int16_t)imax(u[n - 1] - SO, imax(u[imax(n - 2, 0)], u[n - 1]) - SD);
  r[n - 1] = (int16_t)imax(r[n - 1], c);
}

/* P (the slope-limited upper envelope of F0, at least 0.35 of the page's
   bright level F99), the paper share and the page guards; *ok false: the
   page stays as it is. */
static bool paper(st_t *s, bool *ok) {
  uint32_t hist[256] = {0};
  int16_t *e;
  int hc = s->hc, wc = s->wc, floor_;
  size_t npaper = 0;

  *ok = false;
  for (size_t k = 0; k < s->n; k++)
    hist[s->f0[k]]++;
  s->f99 = hist_rank(hist, 99, 100);
  e = pool_get(&s->pool, s->n, sizeof(int16_t), false);
  if (!e)
    return false;
  for (size_t k = 0; k < s->n; k++)
    e[k] = (int16_t)(16 * s->f0[k]);
  for (int i = 0; i < hc; i++) { /* forward: the row above, then left */
    int16_t *r = e + (size_t)i * wc;

    if (i)
      env_row(r, r - wc, wc);
    for (int j = 1; j < wc; j++)
      if (r[j - 1] - SO > r[j])
        r[j] = (int16_t)(r[j - 1] - SO);
  }
  for (int i = hc - 1; i >= 0; i--) { /* backward: the row below, right */
    int16_t *r = e + (size_t)i * wc;

    if (i < hc - 1)
      env_row(r, r + wc, wc);
    for (int j = wc - 2; j >= 0; j--)
      if (r[j + 1] - SO > r[j])
        r[j] = (int16_t)(r[j + 1] - SO);
  }
  floor_ = rdiv(s->f99 * PFLOOR, 256);
  for (size_t k = 0; k < s->n; k++) {
    int v = imax(imax((e[k] + 8) >> 4, floor_), s->f0[k]);
    int f8 = imin(R8(s, s->f0[k], v), 256);

    s->p[k] = (u8)v;
    if (f8 >= 248 && 100 * s->cmean[k] >= 97 * s->f0[k] &&
        s->cmax[k] - s->cmin[k] <= s->ft)
      npaper++;
  }
  pool_put(&s->pool, e);
  if (s->f99 < PAGE_MIN)
    return true; /* dark page: unchanged */
  s->whole_photo =
      (uint64_t)100 * npaper + s->n / 2 < (uint64_t)PAPER_MIN * s->n;
  *ok = true;
  return true;
}

/* ------------------------------------- 6. texture, screened tints, photo */

/* col[j] += d for the set bits j of a row. */
static void col_add(int16_t *col, const u64 *row, int wc, int d) {
  for (int w = 0; w < (wc + 63) / 64; w++) {
    u64 v = row[w];
    int16_t *c = col + 64 * w;

    if (v == ~(u64)0 && 64 * w + 64 <= wc)
      for (int b = 0; b < 64; b++)
        c[b] = (int16_t)(c[b] + d);
    else
      for (; v; v &= v - 1)
        c[CTZ(v)] = (int16_t)(c[CTZ(v)] + d);
  }
}

/* Window counts CCOUNT(m, r, r) (outside the grid = not set) into cnt. */
static void ccount(const st_t *s, const u64 *m, int r, u8 *cnt,
                   int16_t *col) {
  int hc = s->hc, wc = s->wc;

  memset(col, 0, (size_t)wc * sizeof(int16_t));
  for (int i = 0; i < imin(r, hc); i++)
    col_add(col, BROW(s, m, i), wc, 1);
  for (int i = 0; i < hc; i++) {
    int sum = 0;
    u8 *o = cnt + (size_t)i * wc;

    if (i + r < hc)
      col_add(col, BROW(s, m, i + r), wc, 1);
    if (i - r - 1 >= 0)
      col_add(col, BROW(s, m, i - r - 1), wc, -1);
    for (int j = 0; j < imin(r, wc); j++)
      sum += col[j];
    for (int j = 0; j < wc; j++) {
      if (j + r < wc)
        sum += col[j + r];
      if (j - r - 1 >= 0)
        sum -= col[j - r - 1];
      o[j] = (u8)sum;
    }
  }
}

/* 6.1: texture (tex1), flat cells, screened tints (screen) and NOSEED. */
static bool texture(st_t *s) {
  u8 *ntex = b8_new(s), *nflat = s->t8;
  int16_t *col = pool_get(&s->pool, (size_t)s->wc + 64, sizeof(int16_t), false);
  int ft = s->ft;

  s->lb = b8_new(s);
  s->flat = bm_new(s, false);
  s->tex1 = bm_new(s, false);
  s->screen = bm_new(s, false);
  s->noseed = bm_new(s, false);
  if (!ntex || !col || !s->lb || !s->flat || !s->tex1 || !s->screen ||
      !s->noseed)
    return false;
  b8_filter(s, s->lb, s->cmin, RL, RL, false);
  BUILD(s, s->flat, s->cmax[k] - s->cmin[k] <= ft);
  BUILD(s, s->tex1,
        4 * (s->cmax[k] - s->cmin[k]) >= s->f0[k] - imin(s->lb[k], s->f0[k]) &&
            s->cmax[k] - s->cmin[k] >= 2 * ft &&
            s->f0[k] - imin(s->lb[k], s->f0[k]) > 44);
  ccount(s, s->tex1, PH_TEX, ntex, col);
  ccount(s, s->flat, PH_TEX, nflat, col);
  BUILD(s, s->screen,
        ntex[k] >= SCR_TEX && ntex[k] >= 4 * nflat[k] + SCR_MARGIN);
  bm_filter(s, s->noseed, s->screen, SCR_GROW, SCR_GROW, B_MAX);
  pool_put(&s->pool, ntex);
  pool_put(&s->pool, col);
  return true;
}

/* 6.2 mid-tone and core cells (L0 = min(Lb, F0), rng = F0 - L0). */
static inline bool is_mid(const st_t *s, size_t k) {
  int l0 = imin(s->lb[k], s->f0[k]), rg = s->f0[k] - l0;

  return 5 * (s->cmin[k] - l0) > rg && 5 * (s->f0[k] - s->cmax[k]) > rg &&
         100 * rg > 15 * s->f0[k] && rg > 44;
}

static inline bool is_core(const st_t *s, size_t k) {
  int l0 = imin(s->lb[k], s->f0[k]), rg = s->f0[k] - l0;

  return 5 * (s->cmin[k] - l0) <= rg && rg > 44;
}

/* 6.2: the photo map, per 8-connected component of content cells (5 x 5
   cells without a paper-level block): a halftoned picture (textured) or one
   with open mid-tones or many mid-tones; closed, holes filled, grown. */
static bool photo_map(st_t *s) {
  u64 *mid = bm_new(s, false), *omid = bm_new(s, false);
  u64 *tex = bm_new(s, false), *content = bm_new(s, false), *istexc;
  int32_t *size, *nmid, *nomid, *ntex;
  u8 *isph, *istex, *hit;
  bool anytex = false;
  runs_t R = {0};

  if (!mid || !omid || !tex || !content)
    return false;
  BUILD(s, mid, is_mid(s, k));
  BUILD(s, omid, is_core(s, k));
  bm_filter(s, omid, omid, 1, 1, B_MAX);
  for (size_t x = 0; x < s->nb; x++)
    omid[x] = mid[x] & ~omid[x];
  bm_filter(s, tex, s->tex1, PH_TEX, PH_TEX, B_MIN);
  BUILD(s, content, 100 * s->cmax[k] < 95 * s->p[k]);
  bm_filter(s, content, content, 2, 2, B_MIN);
  if (!label(s, &R, content, true))
    return false;
  pool_put(&s->pool, content);
  size = pool_get(&s->pool, (size_t)R.nc + 1, 4 * sizeof(int32_t), true);
  isph = pool_get(&s->pool, (size_t)R.nc + 1, 2, true);
  if (!size || !isph)
    return false;
  nmid = size + R.nc + 1;
  nomid = nmid + R.nc + 1;
  ntex = nomid + R.nc + 1;
  istex = isph + R.nc + 1;
  for (int32_t k = 0; k < R.n; k++)
    size[R.r[k].c] += R.r[k].x1 - R.r[k].x0 + 1;
  runs_count(s, &R, mid, nmid);
  runs_count(s, &R, omid, nomid);
  runs_count(s, &R, tex, ntex);
  pool_put(&s->pool, mid);
  pool_put(&s->pool, omid);
  pool_put(&s->pool, tex);
  for (int32_t c = 0; c < R.nc; c++) {
    int64_t sz = size[c];

    istex[c] = sz >= PH_MIN && 100 * (int64_t)ntex[c] >= PH_TSHARE * sz;
    isph[c] = istex[c] ||
              (sz >= PH_MIN && (1000 * (int64_t)nomid[c] >= PH_SHARE * sz ||
                                1000 * (int64_t)nmid[c] >= PH_MIDS * sz));
    anytex |= istex[c];
  }
  memset(s->photo, 0, s->nb * sizeof(u64));
  runs_paint(s, &R, isph, s->photo);
  if (!bm_any(s, s->photo)) {
    pool_put(&s->pool, size);
    pool_put(&s->pool, isph);
    runs_free(s, &R);
    return true;
  }
  istexc = NULL;
  if (anytex) {
    istexc = bm_new(s, true);
    if (!istexc)
      return false;
    runs_paint(s, &R, istex, istexc);
  }
  pool_put(&s->pool, size);
  pool_put(&s->pool, isph);
  runs_free(s, &R);
  bm_filter(s, s->photo, s->photo, PH_CLOSE, PH_CLOSE, B_MAX);
  bm_filter(s, s->photo, s->photo, PH_CLOSE, PH_CLOSE, B_MIN);
  if (!fill_holes(s, s->photo, s->photo))
    return false;
  bm_filter(s, s->photo, s->photo, PH_GROW, PH_GROW, B_MAX);
  if (anytex) {
    /* a halftoned picture also takes the textured cells connected to it */
    u64 *u = bm_new(s, false);

    if (!u)
      return false;
    bm_filter(s, u, s->tex1, 1, 1, B_MAX);
    for (size_t x = 0; x < s->nb; x++)
      u[x] |= s->photo[x];
    if (!label(s, &R, u, true))
      return false;
    pool_put(&s->pool, u);
    hit = pool_get(&s->pool, (size_t)R.nc + 1, 1, true);
    if (!hit)
      return false;
    runs_any(s, &R, istexc, hit);
    runs_paint(s, &R, hit, s->photo);
    pool_put(&s->pool, hit);
    pool_put(&s->pool, istexc);
    runs_free(s, &R);
    if (!fill_holes(s, s->photo, s->photo))
      return false;
  }
  return true;
}

/* ------------------------------------- 8. dark fills, smooth pictures */

static int cmp_int(const void *a, const void *b) {
  int x = *(const int *)a, y = *(const int *)b;

  return (x > y) - (x < y);
}

/* 8.3 thickness profile of component c along its longer bounding-box side:
   true when its line extents h hold >= 95 % of its cells (ext) and >= 85 %
   of its lines lie within max(2, hm/8) of the median hm. */
static bool even_band(const runs_t *R, const int32_t *st,
                      const int32_t *ord, const int32_t *rowof, int32_t c,
                      const int32_t box[4], int64_t ssize, int *lo, int *hi) {
  bool cols = box[3] - box[2] >= box[1] - box[0];
  int org = cols ? box[2] : box[0], nl0 = cols ? box[3] - box[2] + 1
                                               : box[1] - box[0] + 1;
  int nl = 0, hm, good = 0;
  int64_t ext = 0;

  for (int l = 0; l < nl0; l++) {
    lo[l] = INT_MAX;
    hi[l] = -1;
  }
  for (int32_t q = st[c]; q < st[c + 1]; q++) {
    const run_t *r = &R->r[ord[q]];
    int i = rowof[ord[q]];

    if (cols) {
      for (int j = r->x0; j <= r->x1; j++) {
        lo[j - org] = imin(lo[j - org], i);
        hi[j - org] = imax(hi[j - org], i);
      }
    } else {
      lo[i - org] = imin(lo[i - org], r->x0);
      hi[i - org] = imax(hi[i - org], r->x1);
    }
  }
  for (int l = 0; l < nl0; l++)
    if (hi[l] >= 0) {
      lo[nl] = hi[l] - lo[l] + 1;
      ext += lo[nl++];
    }
  qsort(lo, (size_t)nl, sizeof(int), cmp_int);
  hm = lo[imax(1, (nl + 1) / 2) - 1];
  for (int l = 0; l < nl; l++)
    good += 8 * abs(lo[l] - hm) <= imax(16, hm);
  return 20 * ssize >= 19 * ext && 100 * (int64_t)good >= STRIP_EVEN * nl;
}

/* Section 8: dk = the dark level c (0..26: dark0 = RAMP(c, 0, 26)) of the
   dark fills; pict = the smooth pictures. */
static bool dark_fills(st_t *s, u64 *pict) {
  int ft = s->ft;
  runs_t od = {0}, lv = {0}, sr = {0}, rw = {0};
  u64 *odb, *dd, *rawd, *papl, *t, *exc, *stc, *keep;
  int32_t *size, *aD, *cD, *nrun, *maxs, *vsize, *nv, *rcomp, *rsize;
  int32_t *st, *ord, *rowof;
  u8 *ok, *big, *hasexc, *excl, *pic, *whole, *solid, *body, *os;
  uint32_t hist[256];
  int m = imax(ft, rdiv(TXT_M * s->f99, 256));

  s->o = b8_new(s);
  s->d = b8_new(s);
  s->dk = pool_get(&s->pool, s->n, 1, true);
  odb = bm_new(s, false);
  if (!s->o || !s->d || !s->dk || !odb)
    return false;
  memset(pict, 0, s->nb * sizeof(u64));
  /* O = OPEN_3(cmean), D = CLOSE_6(O) */
  b8_filter(s, s->o, s->cmean, RO, RO, false);
  b8_filter(s, s->o, s->o, RO, RO, true);
  b8_filter(s, s->d, s->o, RF, RF, true);
  b8_filter(s, s->d, s->d, RF, RF, false);
  /* 8.1 fill candidates: od components */
  BUILD(s, odb, 100 * s->o[k] < 45 * s->p[k]);
  if (!label(s, &od, odb, true))
    return false;
  if (!od.nc) {
    pool_put(&s->pool, odb);
    runs_free(s, &od);
    return true;
  }
  dd = bm_new(s, false);
  rawd = bm_new(s, false);
  papl = bm_new(s, false);
  size = pool_get(&s->pool, (size_t)od.nc + 1, 5 * sizeof(int32_t), true);
  ok = pool_get(&s->pool, (size_t)od.nc + 1, 4, true);
  if (!dd || !rawd || !papl || !size || !ok)
    return false;
  aD = size + od.nc + 1;
  cD = aD + od.nc + 1;
  nrun = cD + od.nc + 1;
  maxs = nrun + od.nc + 1;
  big = ok + od.nc + 1;
  hasexc = big + od.nc + 1;
  whole = hasexc + od.nc + 1;
  BUILD(s, dd, 100 * s->d[k] < 45 * s->p[k]);
  BUILD(s, rawd, 100 * s->cmean[k] < 45 * s->p[k]);
  BUILD(s, papl, 100 * s->cmean[k] >= 80 * s->p[k]);
  for (int32_t k = 0; k < od.n; k++)
    size[od.r[k].c] += od.r[k].x1 - od.r[k].x0 + 1;
  runs_count(s, &od, dd, aD);
  for (size_t x = 0; x < s->nb; x++)
    dd[x] &= rawd[x];
  runs_count(s, &od, dd, cD);
  bm_filter(s, odb, odb, RB, RB, B_MIN); /* 25 x 25 squares */
  runs_any(s, &od, odb, big);
  pool_put(&s->pool, dd);
  pool_put(&s->pool, odb);
  for (int32_t c = 0; c < od.nc; c++)
    ok[c] = big[c] ||
            (aD[c] > 0 && 100 * (int64_t)cD[c] >= DARK_COV * (int64_t)aD[c]);

  /* 8.2 level components: raw dark cells opened with 3 x 3 cells; flat
     levels with dark text inside (tin) or spread (pic) */
  exc = bm_new(s, false);
  if (!exc)
    return false;
  bm_filter(s, exc, rawd, 1, 1, B_MIN);
  bm_filter(s, exc, exc, 1, 1, B_MAX);
  if (!label(s, &lv, exc, true))
    return false;
  vsize = pool_get(&s->pool, (size_t)lv.nc + 1, 2 * sizeof(int32_t), true);
  excl = pool_get(&s->pool, (size_t)lv.nc + 1, 2, true);
  if (!vsize || !excl)
    return false;
  nv = vsize + lv.nc + 1;
  pic = excl + lv.nc + 1;
  for (int32_t k = 0; k < lv.n; k++)
    vsize[lv.r[k].c] += lv.r[k].x1 - lv.r[k].x0 + 1;
  runs_count(s, &lv, s->flat, nv);
  if (!runs_group(s, &lv, &st, &ord, &rowof))
    return false;
  for (int32_t c = 0; c < lv.nc; c++) {
    int lev, q1, q3, ndk = 0;

    if (!(nv[c] >= LV_MIN && 2 * (int64_t)nv[c] >= vsize[c]))
      continue;
    memset(hist, 0, sizeof(hist));
    for (int32_t q = st[c]; q < st[c + 1]; q++) {
      const run_t *r = &lv.r[ord[q]];
      int i = rowof[ord[q]];

      for (int j = r->x0; j <= r->x1; j++)
        if (BGET(s, s->flat, i, j))
          hist[s->cmean[(size_t)i * s->wc + j]]++;
    }
    lev = hist_rank(hist, 1, 2);
    q1 = hist_rank(hist, 1, 4);
    q3 = hist_rank(hist, 3, 4);
    for (int v = 0; v < lev - m; v++)
      ndk += (int)hist[v];
    if (100 * (int64_t)ndk >= TXT_SHARE * (int64_t)nv[c])
      excl[c] = 1;
    else if (100 * (q3 - q1) >= PIC_IQR * s->f99)
      excl[c] = pic[c] = 1;
  }
  pool_put(&s->pool, st);
  pool_put(&s->pool, ord);
  pool_put(&s->pool, rowof);
  memset(exc, 0, s->nb * sizeof(u64));
  runs_paint(s, &lv, excl, exc);
  runs_paint(s, &lv, pic, pict);
  pool_put(&s->pool, vsize);
  pool_put(&s->pool, excl);
  runs_free(s, &lv);
  bm_filter(s, exc, exc, 2, 2, B_MAX);
  if (!fill_holes(s, exc, exc))
    return false;
  runs_any(s, &od, exc, hasexc);

  /* 8.3 dark strips and tags: components of Os (opening 3 x 7) */
  os = b8_new(s);
  t = bm_new(s, false);
  stc = bm_new(s, true);
  if (!os || !t || !stc)
    return false;
  b8_filter(s, os, s->cmean, 1, 3, false);
  b8_filter(s, os, os, 1, 3, true);
  BUILD(s, t, 100 * os[k] < 45 * s->p[k] && !BGET(s, exc, i, j));
  pool_put(&s->pool, os);
  if (!label(s, &sr, t, true))
    return false;
  if (sr.nc) {
    int32_t *ss = pool_get(&s->pool, (size_t)sr.nc + 1, 8 * sizeof(int32_t),
                           true);
    u8 *strip = pool_get(&s->pool, (size_t)sr.nc + 1, 1, true);
    int nmax = imax(s->hc, s->wc);
    int *lo = pool_get(&s->pool, (size_t)nmax, 2 * sizeof(int), false);
    int32_t *sraw, *spap, *sscr, *box;

    if (!ss || !strip || !lo || !runs_group(s, &sr, &st, &ord, &rowof))
      return false;
    sraw = ss + sr.nc + 1;
    spap = sraw + sr.nc + 1;
    sscr = spap + sr.nc + 1;
    box = sscr + sr.nc + 1; /* i0, i1, j0, j1 per component */
    for (int32_t c = 0; c < sr.nc; c++) {
      box[4 * c] = box[4 * c + 2] = INT_MAX;
      box[4 * c + 1] = box[4 * c + 3] = -1;
    }
    for (int i = 0; i < s->hc; i++)
      for (int32_t k = sr.row[i]; k < sr.row[i + 1]; k++) {
        int32_t *b = box + 4 * sr.r[k].c;

        ss[sr.r[k].c] += sr.r[k].x1 - sr.r[k].x0 + 1;
        b[0] = imin(b[0], i);
        b[1] = imax(b[1], i);
        b[2] = imin(b[2], sr.r[k].x0);
        b[3] = imax(b[3], sr.r[k].x1);
      }
    runs_count(s, &sr, rawd, sraw);
    runs_count(s, &sr, papl, spap);
    runs_count(s, &sr, s->screen, sscr);
    for (int32_t c = 0; c < sr.nc; c++) {
      int64_t sz = ss[c];
      const int32_t *b = box + 4 * c;
      int64_t area = (int64_t)(b[1] - b[0] + 1) * (b[3] - b[2] + 1);

      if (sz < STRIP_MIN ||
          100 * (int64_t)(sraw[c] - spap[c]) < STRIP_DARK * sz ||
          spap[c] < 4 || 100 * (int64_t)sscr[c] >= sz)
        continue;
      strip[c] = 10 * sz >= 9 * area ||
                 even_band(&sr, st, ord, rowof, c, b, sz, lo, lo + nmax);
    }
    runs_paint(s, &sr, strip, stc);
    pool_put(&s->pool, st);
    pool_put(&s->pool, ord);
    pool_put(&s->pool, rowof);
    pool_put(&s->pool, ss);
    pool_put(&s->pool, strip);
    pool_put(&s->pool, lo);
  }
  runs_free(s, &sr);

  /* 8.4 per cell: raw components, solid bodies, paper runs */
  if (!label(s, &rw, rawd, true))
    return false;
  rsize = pool_get(&s->pool, (size_t)rw.nc + 1, 2 * sizeof(int32_t), true);
  solid = pool_get(&s->pool, (size_t)rw.nc + 1, 2, true);
  if (!rsize || !solid)
    return false;
  rcomp = rsize + rw.nc + 1;
  body = solid + rw.nc + 1;
  for (int i = 0; i < s->hc; i++) { /* the od component of each raw one */
    int32_t p = od.row[i];

    for (int32_t k = rw.row[i]; k < rw.row[i + 1]; k++) {
      rsize[rw.r[k].c] += rw.r[k].x1 - rw.r[k].x0 + 1;
      while (p < od.row[i + 1] - 1 && od.r[p].x1 < rw.r[k].x0)
        p++;
      rcomp[rw.r[k].c] = od.r[p].c;
    }
  }
  for (size_t x = 0; x < s->nb; x++)
    t[x] = rawd[x] & ~exc[x];
  bm_filter(s, t, t, RC, RC, B_MIN);
  runs_any(s, &rw, t, solid);
  for (int32_t c = 0; c < rw.nc; c++)
    if (solid[c] && rsize[c] > maxs[rcomp[c]])
      maxs[rcomp[c]] = rsize[c];
  for (int32_t c = 0; c < rw.nc; c++)
    body[c] = solid[c] || (maxs[rcomp[c]] > 0 &&
                           BODY_DIV * (int64_t)rsize[c] >= maxs[rcomp[c]]);
  memset(t, 0, s->nb * sizeof(u64));
  runs_paint(s, &rw, body, t);
  pool_put(&s->pool, rsize);
  pool_put(&s->pool, solid);
  runs_free(s, &rw);
  for (size_t x = 0; x < s->nb; x++)
    t[x] &= ~exc[x];
  if (!fill_holes(s, t, t)) /* the box with the white text inside */
    return false;
  keep = bm_new(s, true);
  if (!keep)
    return false;
  BUILD(s, keep, 100 * s->cmean[k] >= 90 * s->p[k] && BGET(s, s->flat, i, j));
  bm_filter(s, keep, keep, 0, 3, B_MIN); /* paper runs */
  runs_count(s, &od, keep, nrun);
  for (int32_t c = 0; c < od.nc; c++)
    whole[c] = maxs[c] == 0 && !hasexc[c] &&
               100 * (int64_t)nrun[c] < DARK_RUN * (int64_t)size[c];
  memset(keep, 0, s->nb * sizeof(u64));
  for (int i = 0; i < s->hc; i++) {
    u64 *kr = BROW(s, keep, i);
    const u64 *br = BROW(s, t, i);

    for (int32_t k = od.row[i]; k < od.row[i + 1]; k++) {
      int32_t c = od.r[k].c;
      int x0 = od.r[k].x0, x1 = od.r[k].x1;

      if (!ok[c])
        continue;
      if (whole[c])
        row_set(kr, x0, x1);
      else if (maxs[c] > 0)
        for (int x = x0 >> 6; x <= x1 >> 6; x++)
          kr[x] |= br[x] & rangemask(x0, x1, x);
    }
  }
  for (size_t x = 0; x < s->nb; x++)
    keep[x] = (keep[x] | stc[x]) & ~exc[x];
  for (int i = 0; i < s->hc; i++)
    for (int j = 0; j < s->wc; j++)
      if (BGET(s, keep, i, j)) {
        size_t k = (size_t)i * s->wc + j;

        s->dk[k] = (u8)imin(imax(102 - R8(s, s->o[k], s->p[k]), 0), 26);
      }
  pool_put(&s->pool, keep);
  pool_put(&s->pool, t);
  pool_put(&s->pool, stc);
  pool_put(&s->pool, exc);
  pool_put(&s->pool, rawd);
  pool_put(&s->pool, papl);
  pool_put(&s->pool, size);
  pool_put(&s->pool, ok);
  runs_free(s, &od);
  return true;
}

/* ---------------------------------------------- tables, 9. the gate */

/* Tables for sections 9 and 10 (they depend on noise and whole_photo):
   the divisions TA by (P, dn), TC by (nk, dn) (64 <= dn <= 256, nk <= 115)
   and RS by F; the Q8 ramps by f8 = RATIO8(F, P) and the white point by P;
   and a cache of the white thresholds MT by (TA, TC). */
#define NDN 193
#define MTC 1024

struct ptab {
  int32_t ta[256 * NDN], tc[116 * NDN], rs[256], rv[256], cm2[256];
  int16_t paperish[257], cm1[257], th2[257], paper8[257], wp[256], nw0[256];
  int16_t dark[27];
  int32_t mtk[MTC][3];
};

static void ptab_init(const st_t *s, ptab_t *t) {
  for (int dn = 64; dn <= 256; dn++) {
    for (int p = 1; p < 256; p++)
      t->ta[p * NDN + dn - 64] = rdiv(255 * 4096 * 256, p * dn);
    for (int nk = 0; nk <= 115; nk++)
      t->tc[nk * NDN + dn - 64] = rdiv(255 * 4096 * nk, dn);
  }
  for (int f = 1; f < 256; f++) {
    t->rs[f] = rdiv(25600, f);
    t->rv[f] = (2048 + t->rs[f] - 1) / t->rs[f];
    t->cm2[f] = 256 - R8(s, 4 * s->noise + 4, f);
  }
  for (int f8 = 0; f8 <= 256; f8++) {
    t->paperish[f8] = (int16_t)ramp(f8, 205, 236);
    t->cm1[f8] = (int16_t)(128 + rdiv(95 * t->paperish[f8], 256));
    t->th2[f8] = (int16_t)rdiv(195 * t->paperish[f8], 256);
    t->paper8[f8] = (int16_t)(s->whole_photo ? 0 : ramp(f8, 238, 248));
  }
  for (int p = 8; p < 256; p++) {
    int margin = imin(imax(rdiv(5 * p, 256), 2 * s->noise + 3),
                      rdiv(38 * p, 256));

    t->wp[p] = (int16_t)(p - margin);
    t->nw0[p] = (int16_t)R8(s, p - margin, p);
  }
  for (int d = 0; d <= 26; d++)
    t->dark[d] = (int16_t)rdiv(d * 256, 26);
  for (int c = 0; c < MTC; c++)
    t->mtk[c][0] = -1;
}

/* GATE0(Fx, Lx) with Fn = MINF(Fx, 3) (section 9, Q8): the ink gate before
   photos and dark fills; 0 when Lx is not below the cap cmaxr of Fx (ink
   at most 0.5 + 0.37 paperish of Fx and 4 noise + 4 below it), closing
   from 0.90 to 0.95 of Fn (ink no lighter than a fill within 3 cells is
   that fill's edge). */
static int gate0(const st_t *s, int fx, int lx, int p, int fn) {
  const ptab_t *t = s->tab;
  int f8 = imin(R8(s, fx, p), 256), y, g1;
  int x = imin(t->cm1[f8], t->cm2[fx]) - R8(s, lx, fx);

  if (x <= 0)
    return 0;
  g1 = x >= 15 ? 256 : rdiv(x * 256, 15);
  y = 243 - R8(s, lx, fn);
  return y <= 0 ? 0 : y >= 13 ? g1 : (g1 * rdiv(y * 256, 13) + 128) >> 8;
}

/* ----------------------------------------- 7. fill or ink, background F */

/* Sort n byte levels in place: insertion sort for a few, else a counting
   sort (O(n); a page-wide photo or fill has ~1.3 M of them). */
static void sort_u8(u8 *v, int32_t n) {
  if (n <= 32) {
    for (int32_t i = 1; i < n; i++) {
      u8 t = v[i];
      int32_t k = i;

      for (; k > 0 && v[k - 1] > t; k--)
        v[k] = v[k - 1];
      v[k] = t;
    }
  } else {
    int32_t hist[256] = {0};

    for (int32_t i = 0; i < n; i++)
      hist[v[i]]++;
    for (int a = 0; a < 256; a++) {
      memset(v, a, (size_t)hist[a]);
      v += hist[a];
    }
  }
}

/* Section 7: thin flat bands (7.1), fill or ink per region (7.2), white
   text inside a fill (7.3).  F (in f0) becomes the final background. */
static bool fill_or_ink(st_t *s) {
  int ft = s->ft;
  u8 *f = s->f0, *fn, *fx;
  u64 *cand, *band, *fpart, *bgf, *ev, *gp, *zone;
  runs_t G = {0}, Z = {0};
  int32_t *nfp, *ngp;
  u8 *isfill;

  /* 7.1 thin flat bands join the background */
  cand = bm_new(s, false);
  band = bm_new(s, false);
  if (!cand || !band)
    return false;
  BUILD(s, cand,
        BGET(s, s->flat, i, j) && s->cmean[k] + BAND_DEPTH <= s->f0[k]);
  bm_filter(s, band, cand, (BAND_THK - 1) / 2, (BAND_LEN - 1) / 2, B_MIN);
  bm_filter(s, band, band, (BAND_THK - 1) / 2, (BAND_LEN - 1) / 2, B_MAX);
  {
    u64 *vb = bm_new(s, false);

    if (!vb)
      return false;
    bm_filter(s, vb, cand, (BAND_LEN - 1) / 2, (BAND_THK - 1) / 2, B_MIN);
    bm_filter(s, vb, vb, (BAND_LEN - 1) / 2, (BAND_THK - 1) / 2, B_MAX);
    for (size_t x = 0; x < s->nb; x++)
      band[x] = (band[x] | vb[x]) & cand[x] & ~s->photo[x];
    pool_put(&s->pool, vb);
  }
  pool_put(&s->pool, cand);
  if (bm_any(s, band)) {
    u8 *bv = b8_new(s);

    if (!bv)
      return false;
    for (int i = 0; i < s->hc; i++)
      for (int j = 0; j < s->wc; j++) {
        size_t k = (size_t)i * s->wc + j;

        bv[k] = BGET(s, band, i, j) ? s->cmean[k] : 255;
      }
    b8_filter(s, bv, bv, 1, 1, false);
    for (size_t k = 0; k < s->n; k++)
      f[k] = (u8)imax(imin(f[k], bv[k]), 8);
    pool_put(&s->pool, bv);
  }
  pool_put(&s->pool, band);
  /* Lp = MINF(cpm, 2) */
  s->lp = s->cpm;
  s->cpm = NULL;
  b8_filter(s, s->lp, s->lp, RL, RL, false);

  /* 7.2 fill or ink, per 8-connected region */
  fpart = bm_new(s, false);
  if (!fpart)
    return false;
  BUILD(s, fpart, 100 * f[k] < FILLQ * s->p[k]);
  if (!bm_any(s, fpart)) {
    pool_put(&s->pool, fpart);
    return true;
  }
  ev = bm_new(s, false);
  bgf = bm_new(s, false);
  gp = bm_new(s, false);
  fn = b8_new(s);
  fx = b8_new(s);
  if (!ev || !bgf || !gp || !fn || !fx)
    return false;
  BUILD(s, ev, BGET(s, fpart, i, j) || 100 * s->cmean[k] < FILLQ * s->p[k]);
  if (!label(s, &G, ev, true))
    return false;
  bm_filter(s, ev, fpart, RB, RB, B_ERODE0);
  bm_filter(s, gp, fpart, 1, RUN, B_ERODE0);
  for (size_t x = 0; x < s->nb; x++)
    ev[x] |= gp[x];
  bm_filter(s, gp, fpart, RUN, 1, B_ERODE0);
  for (size_t x = 0; x < s->nb; x++)
    ev[x] |= gp[x] | s->photo[x] | s->screen[x];
  BUILD(s, bgf,
        BGET(s, fpart, i, j) && BGET(s, s->flat, i, j) &&
            abs(s->cmean[k] - f[k]) <= ft);
  bm_filter(s, gp, bgf, RN, RN, B_MAX);
  b8_filter(s, fn, f, RN, RN, false);
  b8_filter(s, fx, f, RN, RN, true);
  /* text inside the fill: gate open where F is even over 7 x 7 cells that
     hold a flat cell at the level F */
  for (int i = 0; i < s->hc; i++)
    for (int j = 0; j < s->wc; j++) {
      size_t k = (size_t)i * s->wc + j;

      if (BGET(s, fpart, i, j) && BGET(s, gp, i, j) && fx[k] - fn[k] <= ft &&
          gate0(s, f[k], imin(s->lp[k], f[k]), s->p[k], fn[k]) > 0)
        BROW(s, ev, i)[j >> 6] |= (u64)1 << (j & 63);
    }
  isfill = pool_get(&s->pool, (size_t)G.nc + 1, 1, true);
  nfp = pool_get(&s->pool, (size_t)G.nc + 1, 2 * sizeof(int32_t), true);
  if (!isfill || !nfp)
    return false;
  ngp = nfp + G.nc + 1;
  runs_any(s, &G, ev, isfill);
  /* ... or fewer than half of its fill-level cells are ink against P */
  b8_filter(s, fx, s->p, RN, RN, false);
  BUILD(s, gp,
        BGET(s, fpart, i, j) &&
            gate0(s, s->p[k], imin(s->lp[k], s->p[k]), s->p[k], fx[k]) > 0);
  runs_count(s, &G, fpart, nfp);
  runs_count(s, &G, gp, ngp);
  for (int32_t c = 0; c < G.nc; c++)
    if (2 * (int64_t)ngp[c] < nfp[c])
      isfill[c] = 1;
  /* ink regions: their fill-level cells take the paper level; ev becomes
     the cells of fill regions, gp the cells of ink regions with fill-level
     cells (never lifted in 7.3) */
  memset(ev, 0, s->nb * sizeof(u64));
  memset(gp, 0, s->nb * sizeof(u64));
  for (int i = 0; i < s->hc; i++)
    for (int32_t k = G.row[i]; k < G.row[i + 1]; k++) {
      int32_t c = G.r[k].c;

      if (isfill[c]) {
        row_set(BROW(s, ev, i), G.r[k].x0, G.r[k].x1);
        continue;
      }
      if (nfp[c] > 0)
        row_set(BROW(s, gp, i), G.r[k].x0, G.r[k].x1);
      for (int j = G.r[k].x0; j <= G.r[k].x1; j++)
        if (BGET(s, fpart, i, j)) {
          size_t q = (size_t)i * s->wc + j;

          f[q] = s->p[q];
        }
    }
  pool_put(&s->pool, isfill);
  pool_put(&s->pool, nfp);
  runs_free(s, &G);
  pool_put(&s->pool, fn);
  pool_put(&s->pool, fx);

  /* 7.3 white text inside a fill: zones of D at a fill level */
  zone = bm_new(s, false);
  if (!zone)
    return false;
  BUILD(s, zone,
        100 * s->d[k] < FILLQ * s->p[k] && s->lb[k] + ft >= s->d[k]);
  if (!label(s, &Z, zone, true))
    return false;
  for (size_t x = 0; x < s->nb; x++) {
    bgf[x] &= ev[x] & zone[x];                            /* bg */
    ev[x] = zone[x] & ~fpart[x] & ~gp[x];                 /* candidates */
  }
  BUILD(s, gp, BGET(s, ev, i, j) && 10 * s->d[k] < 9 * f[k]);
  if (bm_any(s, bgf) && bm_any(s, gp)) {
    int32_t *zs = pool_get(&s->pool, (size_t)Z.nc + 2, sizeof(int32_t), true);
    size_t nbg = 0;
    u8 *vals;

    if (!zs)
      return false;
    /* per zone: the sorted levels of its bg cells */
    for (int i = 0; i < s->hc; i++)
      for (int32_t k = Z.row[i]; k < Z.row[i + 1]; k++)
        zs[Z.r[k].c + 2] +=
            row_count(BROW(s, bgf, i), Z.r[k].x0, Z.r[k].x1);
    for (int32_t c = 0; c < Z.nc; c++) {
      zs[c + 2] += zs[c + 1];
    }
    nbg = (size_t)zs[Z.nc + 1];
    vals = pool_get(&s->pool, nbg ? nbg : 1, 1, false);
    if (!vals)
      return false;
    for (int i = 0; i < s->hc; i++)
      for (int32_t k = Z.row[i]; k < Z.row[i + 1]; k++)
        for (int j = Z.r[k].x0; j <= Z.r[k].x1; j++)
          if (BGET(s, bgf, i, j))
            vals[zs[Z.r[k].c + 1]++] = s->cmean[(size_t)i * s->wc + j];
    /* now zs[c] .. zs[c + 1] - 1 are the levels of zone c */
    for (int32_t c = 0; c < Z.nc; c++)
      sort_u8(vals + zs[c], zs[c + 1] - zs[c]);
    for (int i = 0; i < s->hc; i++)
      for (int32_t k = Z.row[i]; k < Z.row[i + 1]; k++) {
        int32_t c = Z.r[k].c, a = zs[c], b = zs[c + 1];

        if (b - a < LIFT_MIN)
          continue;
        for (int j = Z.r[k].x0; j <= Z.r[k].x1; j++) {
          size_t q = (size_t)i * s->wc + j;
          int dv = s->d[q], lo = dv - ft, hi = dv + ft;
          int32_t l0 = a, l1 = b, h0 = a, h1 = b;

          if (!BGET(s, gp, i, j))
            continue;
          while (l0 < l1) { /* first level >= lo */
            int32_t mid = l0 + (l1 - l0) / 2;

            if (vals[mid] < lo)
              l0 = mid + 1;
            else
              l1 = mid;
          }
          while (h0 < h1) { /* first level > hi */
            int32_t mid = h0 + (h1 - h0) / 2;

            if (vals[mid] <= hi)
              h0 = mid + 1;
            else
              h1 = mid;
          }
          if (h0 - l0 >= LIFT_MIN)
            f[q] = (u8)imax(dv, 8);
        }
      }
    pool_put(&s->pool, vals);
    pool_put(&s->pool, zs);
  }
  runs_free(s, &Z);
  pool_put(&s->pool, zone);
  pool_put(&s->pool, ev);
  pool_put(&s->pool, bgf);
  pool_put(&s->pool, gp);
  pool_put(&s->pool, fpart);
  return true;
}

/* 7.4 and 8: L = min(Lp, F), Lt = min(Lb, F), Fn = MINF(F, 3), the dark
   level grown by two cells; everything else is freed. */
static bool finish_cells(st_t *s) {
  for (size_t k = 0; k < s->n; k++) {
    s->lp[k] = (u8)imin(s->lp[k], s->f0[k]);
    s->lb[k] = (u8)imin(s->lb[k], s->f0[k]);
  }
  s->fn = b8_new(s);
  if (!s->fn)
    return false;
  b8_filter(s, s->fn, s->f0, RN, RN, false);
  b8_filter(s, s->dk, s->dk, 2, 2, true);
  pool_put(&s->pool, s->cmean);
  pool_put(&s->pool, s->o);
  pool_put(&s->pool, s->d);
  pool_put(&s->pool, s->flat);
  pool_put(&s->pool, s->screen);
  pool_put(&s->pool, s->t8);
  pool_put(&s->pool, s->tb);
  s->cmean = s->o = s->d = s->t8 = NULL;
  s->flat = s->screen = s->tb = NULL;
  return true;
}

/* ------------------------------------------ 10. per-cell parameters */

enum {
  M_TH, M_RS, M_GATE, M_TA, M_TC, M_WG, M_PW, NMAP, /* interpolated */
  M_MT = NMAP, M_RV, NPRM                          /* white test */
};

/* Floor division (b > 0), for a numerator that may be negative. */
static inline int fdiv(int a, int b) {
  return a >= 0 ? a / b : -((-a + b - 1) / b);
}

/* The pixel-pass parameters of cell row i: NPRM rows of wc values (the
   NMAP maps of section 10, then MT and RV for the white test, see
   span_info). */
static void cell_params(const st_t *s, int i, int32_t *out) {
  ptab_t *tab = s->tab;
  int wc = s->wc;
  const u8 *fr = s->f0 + (size_t)i * wc, *pr = s->p + (size_t)i * wc;
  const u8 *lr = s->lp + (size_t)i * wc, *ltr = s->lb + (size_t)i * wc;
  const u8 *fnr = s->fn + (size_t)i * wc, *dkr = s->dk + (size_t)i * wc;
  const u64 *ph = BROW(s, s->photo, i);

  for (int j = 0; j < wc; j++) {
    int f = fr[j], p = pr[j], l = lr[j], dark = tab->dark[dkr[j]];
    bool photo = (ph[j >> 6] >> (j & 63)) & 1;
    int f8 = imin(R8(s, f, p), 256), lft = R8(s, ltr[j], f);
    int paperish = tab->paperish[f8], wp = tab->wp[p], nw0 = tab->nw0[p];
    int paper8 = tab->paper8[f8], gate, thr, nkb, nk, gp, nw, dn, ta, tc, *mc;

    /* 9. gate (closed in photos, by the dark map), ink threshold */
    gate = photo ? 0 : (gate0(s, f, l, p, fnr[j]) * (256 - dark) + 128) >> 8;
    thr = imin(imax((256 + lft + 1) >> 1, tab->th2[f8]), 225);
    /* 10. white point, black point, tone line */
    nkb = (64 * imax(paperish, imin(4 * dark, 256)) + 128) >> 8;
    nk = nkb + (((115 - nkb) * dark + 128) >> 8);
    gp = (gate * paper8 + 128) >> 8;
    nw = nw0 - (((nw0 - imin(thr, nw0)) * gp + 128) >> 8);
    nw -= fdiv((nw - NWD) * dark + 128, 256);
    if (photo) {
      nk = 15;
      nw = 248;
    }
    dn = imin(imax(nw - nk, 64), 256);
    ta = tab->ta[p * NDN + dn - 64];
    tc = tab->tc[nk * NDN + dn - 64];
    out[M_TH * wc + j] = (thr * f + 4) >> 3;
    out[M_RS * wc + j] = tab->rs[f];
    out[M_GATE * wc + j] = gate;
    out[M_TA * wc + j] = ta;
    out[M_TC * wc + j] = tc;
    out[M_WG * wc + j] =
        16 * (wp + (photo ? ((319 - wp) * (256 - paper8)) >> 8 : 0));
    out[M_PW * wc + j] = imax(paper8, photo ? 0 : dark);
    /* white test: MT = ceil((255*4096 - 1920 + TC) / TA),
       RV = ceil(2048 / RS) */
    mc = tab->mtk[(unsigned)(ta * 31 + tc) % MTC];
    if (mc[0] != ta || mc[1] != tc) {
      mc[0] = ta;
      mc[1] = tc;
      mc[2] = (255 * 4096 - 1920 + tc + ta - 1) / ta;
    }
    out[M_MT * wc + j] = mc[2];
    out[M_RV * wc + j] = tab->rv[f];
  }
}

/* ------------------------------------------------------- 11-13. pixels */

/* Bit planes of the pixel stage, RING rows each. */
enum {
  P_DK0, P_ANY0, P_INK0, P_HF0, P_HS0, P_HRM0, P_C0,
  P_DK1, P_HF1, P_HS1, P_HRM1, P_C1,
  P_DK2, P_HF2, P_HS2, P_HRM2,
  P_DK3, P_INK3,
  P_SEED0, P_UP, P_DN, P_LF, P_RT, P_HU2, P_HD2, P_HU3, P_HD3,
  P_HFIT2, P_HFIT3, P_SMALL, P_DS, P_SEED,
  NPLANE
};

typedef struct {
  int nw;                  /* 64-bit words per pixel row */
  u64 *zrow;               /* a row of zeros (rows outside the page) */
  u64 *pl[NPLANE];
  u64 *e, *t1, *t2, *nos;  /* scratch rows; NOSEED of one cell row */
  u8 *k0;                  /* RING rows of K before the speck filter */
  u8 *prev, *cur;          /* the original grey rows y - 1 and y */
  u8 *b3;                  /* b3 of the row */
  uint16_t *vs;            /* 3-row column sums, sx padding each side */
  int32_t *prm[2];         /* parameters of two cell rows (slot i & 1) */
  uint16_t *tg, *tv;       /* per pixel: white thresholds (span_info) */
  u8 *wm;                  /* white mask of the row (0xff: white) */
  u8 *sf;                  /* per span: 1 gate 0, 2 guard off */
  int prow[2], spy0, spy1, nosrow, ry, hw[5];
} px_t;

#define PWR(x, p, r) ((x)->pl[p] + (size_t)((r) & (RING - 1)) * (size_t)(x)->nw)

static inline const u64 *prd(const st_t *s, const px_t *x, int p, long r) {
  return r < 0 || r >= s->h ? x->zrow : PWR(x, p, r);
}

/* dst bit x = OR of src bits x + a .. x + b (outside the page: 0);
   -64 <= a <= b <= 64.  hwin for OR and zero fill: e holds the row with a
   zero word before and two after it, so no access needs a bounds test. */
static void wor(const st_t *s, px_t *x, u64 *restrict dst,
                const u64 *restrict src, int a, int b) {
  int nw = x->nw, l = b - a + 1, len = 1, q, r, q2, r2;
  u64 *restrict e = x->e, any = 0;

  for (int i = 0; i < nw; i++)
    any |= src[i];
  if (!any) {
    memset(dst, 0, (size_t)nw * sizeof(u64));
    return;
  }
  e[0] = 0;
  memcpy(e + 1, src, (size_t)nw * sizeof(u64));
  e[nw + 1] = e[nw + 2] = 0;
  for (; 2 * len <= l; len *= 2)
    for (int i = 0; i <= nw; i++)
      e[i] |= (e[i] >> len) | (e[i + 1] << (64 - len));
  /* dst word i = 64 bits of e from bit 64 (i + 1) + a (and + l - len) */
  q = (64 + a) >> 6;
  r = (64 + a) & 63;
  q2 = (64 + a + l - len) >> 6;
  r2 = (64 + a + l - len) & 63;
  if (l == len) /* a power of two: one term */
    for (int i = 0; i < nw; i++)
      dst[i] = r ? (e[i + q] >> r) | (e[i + q + 1] << (64 - r)) : e[i + q];
  else
    for (int i = 0; i < nw; i++) {
      u64 v1 = r ? (e[i + q] >> r) | (e[i + q + 1] << (64 - r)) : e[i + q];
      u64 v2 =
          r2 ? (e[i + q2] >> r2) | (e[i + q2 + 1] << (64 - r2)) : e[i + q2];

      dst[i] = v1 | v2;
    }
  dst[nw - 1] &= lastmask(s->w);
}

static bool px_alloc(st_t *s, px_t *x) {
  pool_t *pl = &s->pool;
  int w = s->w, sx = s->sx;
  size_t nw;

  x->nw = (w + 63) / 64;
  nw = (size_t)x->nw;
  x->zrow = pool_get(pl, nw, sizeof(u64), true);
  x->e = pool_get(pl, nw + 4, sizeof(u64), false);
  x->t1 = pool_get(pl, nw, sizeof(u64), false);
  x->t2 = pool_get(pl, nw, sizeof(u64), false);
  x->nos = pool_get(pl, nw, sizeof(u64), false);
  x->pl[0] = pool_get(pl, (size_t)NPLANE * RING * nw, sizeof(u64), true);
  x->k0 = pool_get(pl, RING, (size_t)w, false);
  x->prev = pool_get(pl, 2, (size_t)w, false);
  x->b3 = pool_get(pl, (size_t)w, 1, false);
  x->vs = pool_get(pl, (size_t)w + 2 * sx, sizeof(uint16_t), false);
  x->prm[0] = pool_get(pl, 2 * NPRM, (size_t)s->wc * sizeof(int32_t), false);
  x->tg = pool_get(pl, 2 * (size_t)w, sizeof(uint16_t), false);
  x->wm = pool_get(pl, (size_t)w + 8, 1, false);
  x->sf = pool_get(pl, (size_t)s->wc, 1, false);
  if (!x->zrow || !x->e || !x->t1 || !x->t2 || !x->nos || !x->pl[0] ||
      !x->k0 || !x->prev || !x->b3 || !x->vs || !x->prm[0] || !x->tg ||
      !x->wm || !x->sf)
    return false;
  for (int p = 1; p < NPLANE; p++)
    x->pl[p] = x->pl[p - 1] + RING * nw;
  x->cur = x->prev + w;
  x->tv = x->tg + w;
  memset(x->wm + w, 0xff, 8);
  x->prm[1] = x->prm[0] + NPRM * s->wc;
  x->prow[0] = x->prow[1] = x->spy0 = x->spy1 = x->nosrow = -1;
  /* growth kernel: half widths hw(dy), the largest h with
     (2h)^2 (2ry+1)^2 + (2dy)^2 (2rx+1)^2 <= (2rx+1)^2 (2ry+1)^2 */
  x->ry = s->level - 1;
  for (int dy = -x->ry; dy <= x->ry; dy++) {
    int rx = x->ry * sx, ax = (2 * rx + 1) * (2 * rx + 1);
    int ay = (2 * x->ry + 1) * (2 * x->ry + 1), h = 0;

    while ((2 * (h + 1)) * (2 * (h + 1)) * ay + (2 * dy) * (2 * dy) * ax <=
           ax * ay)
      h++;
    x->hw[dy + x->ry] = h;
  }
  return true;
}

static void need_params(const st_t *s, px_t *x, int i) {
  if (x->prow[i & 1] != i) {
    cell_params(s, i, x->prm[i & 1]);
    x->prow[i & 1] = i;
  }
}

/* The span of a pixel: the pixels interpolating between the cell columns
   j and j + 1 (x0 = j in section 11); span j is x = 4sx j + 2sx ..
   4sx j + 6sx - 1, the first one starts at 0, the last one ends at w - 1. */
static inline int span_of(int i, int sx, int wc) {
  int nx = 2 * i + 1 - 4 * sx;

  return nx < 0 ? 0 : imin(nx >> (sx == 1 ? 3 : 4), wc - 1);
}

/* Per span of the cell rows y0, y1: whether all four cells close the gate
   (sf 1) and the guard (sf 2), and per pixel two thresholds that make it
   white (output 255, K = 255) without the arithmetic of section 12:
   g >= tg and v2 >= tv.  They hold because an interpolated value lies
   between the smallest and the largest of its four cell values (the
   weights sum to 64sx, the rounding adds 32sx) and is off by less than 1/2
   from the exact weighted mean (the white fast path of section 13):
     g >= tg: T = 255 (m TA - TC >= 255*4096 - 2048 since m >= g and
       g TA_k - TC_k >= 255*4096 - 1920 for each cell k: g >= MT_k) and,
       when the guard is open, d <= 0 (WG <= 16 g), so cap = 255;
     v2 >= tv = ceil(THmax / 16) + max RV_k: 16 v2 RSmin >= THmax RSmin +
       32768, so (TH - 16 v2) RS <= -32768, t = 0 and K = 255 (tv = 0 when
       the gate is closed). */
static void span_info(const st_t *s, px_t *x, int y0, int y1) {
  const int32_t *a = x->prm[y0 & 1], *b = x->prm[y1 & 1];
  int wc = s->wc, sx = s->sx;

  for (int j = 0; j < wc; j++) {
    int j1 = imin(j + 1, wc - 1), mt = 0, thmax = 0, rv = 0, wgmax = 0;
    int tg, tv;
    int xs = j ? 4 * sx * j + 2 * sx : 0;
    int xe = j == wc - 1 ? s->w - 1 : imin(4 * sx * j + 6 * sx - 1, s->w - 1);
    const int32_t *c[4];
    bool gz = true, pz = true;

    c[0] = a + j;
    c[1] = a + j1;
    c[2] = b + j;
    c[3] = b + j1;
    for (int q = 0; q < 4; q++) {
      gz &= c[q][M_GATE * wc] == 0;
      pz &= c[q][M_PW * wc] == 256;
      thmax = imax(thmax, c[q][M_TH * wc]);
      rv = imax(rv, c[q][M_RV * wc]);
      wgmax = imax(wgmax, c[q][M_WG * wc]);
      mt = imax(mt, c[q][M_MT * wc]);
    }
    x->sf[j] = (u8)(gz | pz << 1);
    tg = imin(pz ? mt : imax(mt, (wgmax + 15) >> 4), 256);
    tv = gz ? 0 : imin(((thmax + 15) >> 4) + rv, 511);
    for (int i = xs; i <= xe; i++) {
      x->tg[i] = (uint16_t)tg;
      x->tv[i] = (uint16_t)tv;
    }
  }
  x->spy0 = y0;
  x->spy1 = y1;
}

/* Row parts of section 12: vs = column sums of three rows; b3 = the
   rounded mean of the 3 x (2sx+1) window (vs padded by sx on each side);
   (h + 4) / 9 and (h + 7) / 15 as exact multiply-shifts for h <= 15 * 255;
   the white mask. */
static void sum3(uint16_t *restrict o, const u8 *restrict a,
                 const u8 *restrict b, const u8 *restrict c, int n) {
  for (int i = 0; i < n; i++)
    o[i] = (uint16_t)(a[i] + b[i] + c[i]);
}

static void box3(u8 *restrict o, const uint16_t *restrict v, int n, int sx) {
  if (sx == 1)
    for (int i = 0; i < n; i++) {
      uint16_t h = (uint16_t)(v[i] + v[i + 1] + v[i + 2] + 4);

      o[i] = (u8)(((uint32_t)h * 7282u) >> 16);
    }
  else
    for (int i = 0; i < n; i++) {
      uint16_t h =
          (uint16_t)(v[i] + v[i + 1] + v[i + 2] + v[i + 3] + v[i + 4] + 7);

      o[i] = (u8)(((uint32_t)h * 4370u) >> 16);
    }
}

static void white(u8 *restrict wm, u8 *restrict row, const u8 *restrict g,
                  const u8 *restrict b3, const uint16_t *restrict tg,
                  const uint16_t *restrict tv, int n) {
  for (int i = 0; i < n; i++) {
    u8 m = (u8)(-(int)((g[i] >= tg[i]) & (g[i] + b3[i] >= tv[i])));

    wm[i] = m;
    row[i] = (u8)(g[i] | m);
  }
}

/* Sections 11, 12 for the pixels i0 .. i1 of span j that the white test
   left (wm 0): K (into kr and the planes DK0 (K < 128), ANY0 (K < 255),
   INK0 (K == 0)) and min(T, cap) (into row).  Map q interpolates as
   (a + b fx) >> sh, fx = fx0 at i0 and 2 more per pixel; flat: fx = 0 (the
   first 2sx pixels of the row).  Only the maps the span needs are read
   (the gate's if it is open, the guard's if it is on); inlined with
   constant gz and pz, so each case is a loop of its own. */
static ALWAYS_INLINE void span_px(const st_t *s, const px_t *x,
                                  u8 *restrict row, u8 *restrict kr,
                                  u64 *restrict dk, u64 *restrict an,
                                  u64 *restrict ik, const int32_t *A,
                                  const int32_t *B, int fy, int j, int i0,
                                  int i1, int fx0, bool flat, bool gz,
                                  bool pz) {
  int sx = s->sx, wc = s->wc, sh = sx == 1 ? 6 : 7, j1 = imin(j + 1, wc - 1);
  int ta_a, ta_b, tc_a, tc_b, ga_a = 0, ga_b = 0, th_a = 0, th_b = 0;
  int rs_a = 0, rs_b = 0, wg_a = 0, wg_b = 0, pw_a = 0, pw_b = 0;
  const u8 *g = x->cur, *b3r = x->b3, *wm = x->wm;

#define SETQ(q, a, b)                                                          \
  do {                                                                         \
    int v0_ = A[(q) * wc + j] * (8 - fy) + B[(q) * wc + j] * fy;               \
    int v1_ = A[(q) * wc + j1] * (8 - fy) + B[(q) * wc + j1] * fy;             \
                                                                               \
    a = v0_ * 8 * sx + 32 * sx;                                                \
    b = flat ? 0 : v1_ - v0_;                                                  \
  } while (0)
  SETQ(M_TA, ta_a, ta_b);
  SETQ(M_TC, tc_a, tc_b);
  if (!gz) {
    SETQ(M_GATE, ga_a, ga_b);
    SETQ(M_TH, th_a, th_b);
    SETQ(M_RS, rs_a, rs_b);
  }
  if (!pz) {
    SETQ(M_WG, wg_a, wg_b);
    SETQ(M_PW, pw_a, pw_b);
  }
#undef SETQ
  for (int i = i0, fx = fx0; i <= i1; i++, fx += 2) {
    int gv = g[i], b3 = b3r[i], m = gv > b3 ? gv : b3, k = 255, sv, tt;
    int cap = 255, out;

    if (wm[i])
      continue;
#define IP(q) ((q##_a + q##_b * fx) >> sh)
    if (!gz) {
      int gate = IP(ga);

      if (gate) {
        int tw = (IP(th) - 16 * (gv + b3)) * IP(rs) + 32768;

        tw = tw < 0 ? 0 : tw > 65536 ? 65536 : tw;
        k = 255 - ((340 * ((gate * tw) >> 8) + 32768) >> 16);
        if (k < 0)
          k = 0;
      }
    }
    sv = m * IP(ta) - IP(tc) + 2048;
    tt = sv < 4096 ? 0 : imin(sv >> 12, 255);
    if (!pz) {
      int d = IP(wg) - 16 * gv, c0 = d <= 0 ? 255 : imax(gv, 255 - (d >> 2));

      cap = c0 + (((255 - c0) * IP(pw) + 128) >> 8);
    }
#undef IP
    out = tt < cap ? tt : cap;
    row[i] = (u8)out;
    if (!gz) {
      kr[i] = (u8)k;
      if (k < 255) {
        u64 bit = (u64)1 << (i & 63);

        an[i >> 6] |= bit;
        if (k < 128)
          dk[i >> 6] |= bit;
        if (!k)
          ik[i >> 6] |= bit;
      }
    }
  }
}

/* Sections 11, 12: row y of K (before the speck filter, into the ring and
   the planes DK0, ANY0, INK0) and of min(T, cap), written over the page
   row.  White pixels (wm) are skipped 8 at a time; each span holding
   another pixel is done by span_px. */
static void stage_a(st_t *s, px_t *x, int y) {
  int w = s->w, sx = s->sx, wc = s->wc, nw = x->nw;
  int ny = 2 * y + 1 - 4, y0, y1, fy;
  u8 *row = s->g + (size_t)y * s->stride;
  u8 *kr = x->k0 + (size_t)(y & (RING - 1)) * w, *cur = x->cur, *t;
  const u8 *pv, *nx, *wm = x->wm;
  u64 *dk = PWR(x, P_DK0, y), *an = PWR(x, P_ANY0, y), *ik = PWR(x, P_INK0, y);
  uint16_t *vs = x->vs;
  const int32_t *A, *B;

  memcpy(cur, row, (size_t)w);
  pv = y ? x->prev : cur;
  nx = y + 1 < s->h ? row + s->stride : cur;
  sum3(vs + sx, pv, cur, nx, w);
  for (int i = 0; i < sx; i++) {
    vs[i] = vs[sx];
    vs[w + sx + i] = vs[w + sx - 1];
  }
  box3(x->b3, vs, w, sx);
  if (ny < 0) {
    y0 = 0;
    fy = 0;
  } else {
    y0 = ny / 8;
    fy = ny % 8;
  }
  y1 = imin(y0 + 1, s->hc - 1);
  y0 = imin(y0, s->hc - 1);
  need_params(s, x, y0);
  need_params(s, x, y1);
  if (x->spy0 != y0 || x->spy1 != y1)
    span_info(s, x, y0, y1);
  A = x->prm[y0 & 1];
  B = x->prm[y1 & 1];
  white(x->wm, row, cur, x->b3, x->tg, x->tv, w);
  memset(kr, 255, (size_t)(unsigned)w);
  memset(dk, 0, (size_t)nw * sizeof(u64));
  memset(an, 0, (size_t)nw * sizeof(u64));
  memset(ik, 0, (size_t)nw * sizeof(u64));
  for (int i = 0; i < w;) {
    u64 m8;
    int j, xe, fx0;
    bool flat;

    memcpy(&m8, wm + i, 8); /* wm has 8 white bytes past the row */
    if (m8 == ~(u64)0) {
      i += 8;
      continue;
    }
    while (wm[i])
      i++;
    if (i >= w)
      break;
    j = span_of(i, sx, wc);
    xe = j == wc - 1 ? w - 1 : imin(4 * sx * j + 6 * sx - 1, w - 1);
    /* fx of section 11: 2i + 1 - 4sx - 8sx j, 0 left of the first cell */
    flat = 2 * i + 1 - 4 * sx < 0;
    if (flat)
      xe = imin(xe, 2 * sx - 1);
    fx0 = flat ? 0 : 2 * i + 1 - 4 * sx - 8 * sx * j;
#define SPAN(gz, pz)                                                           \
  span_px(s, x, row, kr, dk, an, ik, A, B, fy, j, i, xe, fx0, flat, gz, pz)
    switch (x->sf[j]) {
    case 0:
      SPAN(false, false);
      break;
    case 1:
      SPAN(true, false);
      break;
    case 2:
      SPAN(false, true);
      break;
    default:
      SPAN(true, true);
      break;
    }
#undef SPAN
    i = xe + 1;
  }
  t = x->prev;
  x->prev = x->cur;
  x->cur = t;
}

/* Section 13, speck filter.  Pass 0 (dust): a dark pixel whose 25 x
   (24sx+1) window holds no dark pixel outside its 5 x (4sx+1) window;
   cleared with a 7 x (6sx+1) area.  Pass 1 (dark ink) and pass 2 (any ink):
   no ink in the 5 x (4sx+1) window outside the 3 x (2sx+1) one; cleared
   with 5 x (4sx+1) and 3 x (2sx+1).  HF/HS: the full and the side parts of
   a row of the window, so a window is an OR of rows. */
static void step_h0(st_t *s, px_t *x, int r) {
  int sx = s->sx, nw = x->nw;
  const u64 *dk = PWR(x, P_DK0, r);
  u64 *hs = PWR(x, P_HS0, r);

  wor(s, x, PWR(x, P_HF0, r), dk, -RI * sx, RI * sx);
  wor(s, x, hs, dk, -RI * sx, -2 * sx - 1);
  wor(s, x, x->t1, dk, 2 * sx + 1, RI * sx);
  for (int i = 0; i < nw; i++)
    hs[i] |= x->t1[i];
}

static void step_rm0(st_t *s, px_t *x, int r) {
  const u64 *dk = PWR(x, P_DK0, r), *rows[2 * RI + 1];
  int n = 0, nw = x->nw;

  rows[n++] = prd(s, x, P_HS0, r);
  for (int d = 1; d <= RI; d++) {
    rows[n++] = prd(s, x, d <= 2 ? P_HS0 : P_HF0, r - d);
    rows[n++] = prd(s, x, d <= 2 ? P_HS0 : P_HF0, r + d);
  }
  for (int i = 0; i < nw; i++) {
    u64 v = dk[i], acc = 0;

    for (int q = 0; v && q < n && (v & ~acc); q++)
      acc |= rows[q][i];
    x->t1[i] = v & ~acc;
  }
  wor(s, x, PWR(x, P_HRM0, r), x->t1, -3 * s->sx, 3 * s->sx);
}

/* Window rows of passes 1 and 2 for row r of plane src. */
static void step_h12(st_t *s, px_t *x, int src, int hf, int hsp, int r) {
  int sx = s->sx, nw = x->nw;
  const u64 *dk = PWR(x, src, r);
  u64 *hs = PWR(x, hsp, r);

  wor(s, x, PWR(x, hf, r), dk, -2 * sx, 2 * sx);
  wor(s, x, hs, dk, -2 * sx, -sx - 1);
  wor(s, x, x->t1, dk, sx + 1, 2 * sx);
  for (int i = 0; i < nw; i++)
    hs[i] |= x->t1[i];
}

static void step_rm12(st_t *s, px_t *x, int src, int hf, int hsp, int out,
                      int rad, int r) {
  const u64 *dk = PWR(x, src, r), *f0 = prd(s, x, hf, r - 2);
  const u64 *f1 = prd(s, x, hf, r + 2), *a = prd(s, x, hsp, r - 1);
  const u64 *b = prd(s, x, hsp, r), *c = prd(s, x, hsp, r + 1);

  for (int i = 0; i < x->nw; i++)
    x->t1[i] = dk[i] & ~(f0[i] | f1[i] | a[i] | b[i] | c[i]);
  wor(s, x, PWR(x, out, r), x->t1, -rad * s->sx, rad * s->sx);
}

/* OR of plane p over rows r - rad .. r + rad into dst. */
static void vor(const st_t *s, const px_t *x, u64 *dst, int p, int r,
                int rad) {
  memcpy(dst, prd(s, x, p, r), (size_t)x->nw * sizeof(u64));
  for (int d = 1; d <= rad; d++) {
    const u64 *a = prd(s, x, p, r - d), *b = prd(s, x, p, r + d);

    for (int i = 0; i < x->nw; i++)
      dst[i] |= a[i] | b[i];
  }
}

static void step_c0(st_t *s, px_t *x, int r) {
  u64 *c0 = PWR(x, P_C0, r), *dk1 = PWR(x, P_DK1, r);
  const u64 *dk = PWR(x, P_DK0, r);

  vor(s, x, c0, P_HRM0, r, 3);
  for (int i = 0; i < x->nw; i++)
    dk1[i] = dk[i] & ~c0[i];
  step_h12(s, x, P_DK1, P_HF1, P_HS1, r);
}

static void step_c1(st_t *s, px_t *x, int r) {
  u64 *c1 = PWR(x, P_C1, r), *dk2 = PWR(x, P_DK2, r);
  const u64 *an = PWR(x, P_ANY0, r), *c0 = PWR(x, P_C0, r);

  vor(s, x, c1, P_HRM1, r, 2);
  for (int i = 0; i < x->nw; i++)
    dk2[i] = an[i] & ~c0[i] & ~c1[i];
  step_h12(s, x, P_DK2, P_HF2, P_HS2, r);
}

/* K after the speck filter: 255 where any pass cleared, else K0; the
   output before growth is min(T, cap, K). */
static void step_out(st_t *s, px_t *x, int r) {
  u64 *cl = x->t2, *dk3 = PWR(x, P_DK3, r), *ik3 = PWR(x, P_INK3, r);
  const u64 *c0 = PWR(x, P_C0, r), *c1 = PWR(x, P_C1, r);
  const u64 *dk = PWR(x, P_DK0, r), *ik = PWR(x, P_INK0, r);
  const u64 *an = PWR(x, P_ANY0, r);
  const u8 *kr = x->k0 + (size_t)(r & (RING - 1)) * s->w;
  u8 *row = s->g + (size_t)r * s->stride;

  vor(s, x, cl, P_HRM2, r, 1);
  for (int i = 0; i < x->nw; i++) {
    u64 c = cl[i] | c0[i] | c1[i], v = an[i] & ~c;

    dk3[i] = dk[i] & ~c;
    ik3[i] = ik[i] & ~c;
    while (v) {
      int q = i * 64 + CTZ(v);

      if (kr[q] < row[q])
        row[q] = kr[q];
      v &= v - 1;
    }
  }
}

/* Growth (Bold, Bolder).  SEED0: solid ink with a solid 4-neighbour.
   UP/DN/LF/RT: dark pixels with a dark 8-neighbour in the row above / below,
   the column left / right (the links a blob leaves a window through). */
static void step_g1(st_t *s, px_t *x, int r) {
  int sx = s->sx, nw = x->nw;
  const u64 *ik = PWR(x, P_INK3, r), *iu = prd(s, x, P_INK3, r - 1);
  const u64 *id = prd(s, x, P_INK3, r + 1), *dk = PWR(x, P_DK3, r);
  const u64 *du = prd(s, x, P_DK3, r - 1), *dd = prd(s, x, P_DK3, r + 1);
  u64 *sd = PWR(x, P_SEED0, r), *up = PWR(x, P_UP, r), *dn = PWR(x, P_DN, r);
  u64 *lf = PWR(x, P_LF, r), *rt = PWR(x, P_RT, r), *t1 = x->t1, *t2 = x->t2;

  wor(s, x, t1, ik, -sx, -sx);
  wor(s, x, t2, ik, sx, sx);
  for (int i = 0; i < nw; i++)
    sd[i] = ik[i] & (t1[i] | t2[i] | iu[i] | id[i]);
  wor(s, x, t1, du, -1, 1);
  wor(s, x, t2, dd, -1, 1);
  for (int i = 0; i < nw; i++) {
    up[i] = dk[i] & t1[i];
    dn[i] = dk[i] & t2[i];
    t1[i] = du[i] | dk[i] | dd[i];
  }
  wor(s, x, t2, t1, -1, -1);
  for (int i = 0; i < nw; i++)
    lf[i] = dk[i] & t2[i];
  wor(s, x, t2, t1, 1, 1);
  for (int i = 0; i < nw; i++)
    rt[i] = dk[i] & t2[i];
  wor(s, x, PWR(x, P_HU2, r), up, -2 * sx, 2 * sx);
  wor(s, x, PWR(x, P_HD2, r), dn, -2 * sx, 2 * sx);
  wor(s, x, PWR(x, P_HU3, r), up, -3 * sx, 3 * sx);
  wor(s, x, PWR(x, P_HD3, r), dn, -3 * sx, 3 * sx);
}

/* fit_b: dark pixels whose blob does not leave the (2b+1) x (2b sx+1)
   window centred on them; stored dilated by that window (for small). */
static void step_fit(st_t *s, px_t *x, int b, int r) {
  int sx = s->sx, nw = x->nw;
  const u64 *hu = prd(s, x, b == 2 ? P_HU2 : P_HU3, r - b);
  const u64 *hd = prd(s, x, b == 2 ? P_HD2 : P_HD3, r + b);
  const u64 *dk = PWR(x, P_DK3, r);
  u64 *t1 = x->t1, *t2 = x->t2, *t3 = PWR(x, b == 2 ? P_HFIT2 : P_HFIT3, r);

  vor(s, x, t1, P_LF, r, b);
  wor(s, x, t2, t1, -b * sx, -b * sx);
  vor(s, x, t1, P_RT, r, b);
  wor(s, x, t3, t1, b * sx, b * sx);
  for (int i = 0; i < nw; i++)
    t1[i] = dk[i] & ~(t2[i] | t3[i] | hu[i] | hd[i]);
  wor(s, x, t3, t1, -b * sx, b * sx);
}

static void step_small(st_t *s, px_t *x, int r) {
  const u64 *dk = PWR(x, P_DK3, r);
  u64 *sm = PWR(x, P_SMALL, r), *ds = PWR(x, P_DS, r), *t1 = x->t1;

  vor(s, x, t1, P_HFIT2, r, 2);
  vor(s, x, x->t2, P_HFIT3, r, 3);
  for (int i = 0; i < x->nw; i++) {
    u64 m = t1[i] | x->t2[i];

    sm[i] = dk[i] & m;
    ds[i] = dk[i] & ~m;
  }
}

/* A small blob seeds only with larger ink within RNEAR px and at most
   SMAX sx small-blob pixels in the window. */
static bool near_few(const st_t *s, const px_t *x, int r, int c) {
  int sx = s->sx, x0 = imax(c - RNEAR * sx, 0);
  int x1 = imin(c + RNEAR * sx, s->w - 1), n = 0;
  bool near = false;

  for (int y = imax(r - RNEAR, 0); y <= imin(r + RNEAR, s->h - 1); y++) {
    near = near || row_any(PWR(x, P_DS, y), x0, x1);
    n += row_count(PWR(x, P_SMALL, y), x0, x1);
  }
  return near && n <= SMAX * sx;
}

static void step_seed(st_t *s, px_t *x, int r) {
  int sx = s->sx, ci = r / 4;
  const u64 *s0 = PWR(x, P_SEED0, r), *sm = PWR(x, P_SMALL, r);
  u64 *sd = PWR(x, P_SEED, r);

  if (x->nosrow != ci) { /* NOSEED of cell row ci, per pixel */
    memset(x->nos, 0, (size_t)x->nw * sizeof(u64));
    for (int j = 0; j < s->wc; j++)
      if (BGET(s, s->noseed, ci, j))
        row_set(x->nos, 4 * sx * j, imin(4 * sx * j + 4 * sx, s->w) - 1);
    x->nosrow = ci;
  }
  for (int i = 0; i < x->nw; i++) {
    u64 v = s0[i] & ~x->nos[i], c = v & sm[i];

    while (c) {
      int q = CTZ(c);

      if (!near_few(s, x, r, i * 64 + q))
        v &= ~((u64)1 << q);
      c &= c - 1;
    }
    sd[i] = v;
  }
}

static void step_grow(st_t *s, px_t *x, int r) {
  u64 *g = x->t2;
  u8 *row = s->g + (size_t)r * s->stride;

  memset(g, 0, (size_t)x->nw * sizeof(u64));
  for (int dy = -x->ry; dy <= x->ry; dy++) {
    int h = x->hw[dy + x->ry];

    wor(s, x, x->t1, prd(s, x, P_SEED, (long)r + dy), -h, h);
    for (int i = 0; i < x->nw; i++)
      g[i] |= x->t1[i];
  }
  for (int i = 0; i < x->nw; i++)
    for (u64 v = g[i]; v; v &= v - 1)
      row[i * 64 + CTZ(v)] = 0;
}

/* The pixel stage: row by row, each step delayed by the rows it needs. */
static NOINLINE bool pixels(st_t *s) {
  px_t x;
  long h = s->h, last;
  int grow = s->level > 1;

  memset(&x, 0, sizeof(x));
  if (!px_alloc(s, &x))
    return false; /* nothing written yet: the page is unchanged */
  last = h - 1 + (grow ? 41 + x.ry : 22);
  for (long t = 0; t <= last; t++) {
#define AT(d) (t - (d) >= 0 && t - (d) < h)
    if (t < h) {
      stage_a(s, &x, (int)t);
      step_h0(s, &x, (int)t);
    }
    if (AT(12))
      step_rm0(s, &x, (int)(t - 12));
    if (AT(15))
      step_c0(s, &x, (int)(t - 15));
    if (AT(17))
      step_rm12(s, &x, P_DK1, P_HF1, P_HS1, P_HRM1, 2, (int)(t - 17));
    if (AT(19))
      step_c1(s, &x, (int)(t - 19));
    if (AT(21))
      step_rm12(s, &x, P_DK2, P_HF2, P_HS2, P_HRM2, 1, (int)(t - 21));
    if (AT(22))
      step_out(s, &x, (int)(t - 22));
    if (!grow)
      continue;
    if (AT(23))
      step_g1(s, &x, (int)(t - 23));
    if (AT(25))
      step_fit(s, &x, 2, (int)(t - 25));
    if (AT(26))
      step_fit(s, &x, 3, (int)(t - 26));
    if (AT(29))
      step_small(s, &x, (int)(t - 29));
    if (AT(41))
      step_seed(s, &x, (int)(t - 41));
    if (AT(41 + x.ry))
      step_grow(s, &x, (int)(t - 41 - x.ry));
#undef AT
  }
  return true;
}

/* ------------------------------------------------------------- the page */

static bool run(st_t *s) {
  pool_t *pl = &s->pool;
  bool go;
  u64 *pict;

  s->r8 = pool_get(pl, 65536, sizeof(uint16_t), false);
  s->t8 = b8_new(s);
  s->rowt = pool_get(pl, (size_t)s->wc + 256, 1, false);
  s->tb = bm_new(s, false);
  s->ext = pool_get(pl, (size_t)s->ws + 2, sizeof(u64), false);
  s->cmean = b8_new(s);
  s->cmin = b8_new(s);
  s->cmax = b8_new(s);
  s->cpm = b8_new(s);
  s->f0 = b8_new(s);
  s->p = b8_new(s);
  s->photo = bm_new(s, true);
  if (!s->r8 || !s->t8 || !s->rowt || !s->tb || !s->ext || !s->cmean ||
      !s->cmin || !s->cmax || !s->cpm || !s->f0 || !s->p || !s->photo)
    return false;
  for (int a = 0; a < 256; a++) {
    s->r8[a << 8] = 0;
    for (int b = 1; b < 256; b++)
      s->r8[a << 8 | b] = (uint16_t)rdiv(256 * a, b);
  }
  if (!cell_stats(s))
    return false;
  background(s);
  if (!paper(s, &go))
    return false;
  if (!go)
    return true; /* dark page: unchanged */
  s->tab = pool_get(pl, 1, sizeof(ptab_t), false);
  if (!s->tab)
    return false;
  ptab_init(s, s->tab);
  if (!texture(s))
    return false;
  if (s->whole_photo) {
    for (int i = 0; i < s->hc; i++)
      row_set(BROW(s, s->photo, i), 0, s->wc - 1);
  } else if (!photo_map(s)) {
    return false;
  }
  pool_put(pl, s->cmin);
  pool_put(pl, s->cmax);
  pool_put(pl, s->tex1);
  s->cmin = s->cmax = NULL;
  s->tex1 = NULL;
  pict = bm_new(s, false);
  if (!pict || !dark_fills(s, pict))
    return false;
  if (bm_any(s, pict)) { /* smooth pictures join the photos */
    bm_filter(s, pict, pict, 2, 2, B_MAX);
    for (size_t x = 0; x < s->nb; x++)
      s->photo[x] |= pict[x];
  }
  pool_put(pl, pict);
  if (!fill_or_ink(s) || !finish_cells(s))
    return false;
  return pixels(s);
}

bool scantext_page(uint8_t *grey, unsigned width, unsigned height,
                   size_t stride, int xdpi, int level) {
  st_t s;
  int sx = xdpi >= 1200 ? 2 : 1;
  unsigned hc, wc;
  bool ok;

  if (!grey || !width || !height || level < 1 || level > 3)
    return true;
  hc = (height - 1) / 4 + 1;
  wc = (width - 1) / (4u * sx) + 1;
  if (hc < MIN_CELLS || wc < MIN_CELLS)
    return true; /* tiny page: unchanged */
  if (width > INT_MAX / 64 || height > INT_MAX / 64 ||
      (size_t)hc > SIZE_MAX / 64 / wc || (uint64_t)hc * wc > INT32_MAX)
    return false; /* too large to process */
  memset(&s, 0, sizeof(s));
  s.g = grey;
  s.stride = stride;
  s.w = (int)width;
  s.h = (int)height;
  s.sx = sx;
  s.level = level;
  s.hc = (int)hc;
  s.wc = (int)wc;
  s.ws = (s.wc + 63) / 64;
  s.n = (size_t)hc * wc;
  s.nb = (size_t)hc * (size_t)s.ws;
  ok = run(&s);
  pool_drain(&s.pool);
  return ok;
}
