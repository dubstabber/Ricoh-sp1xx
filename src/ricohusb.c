/*
 * USB access to Ricoh SP 110/111/112 series printers (libusb-1.0).
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#define _POSIX_C_SOURCE 200809L

#include "ricohusb.h"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

static const ricoh_model_t models[] = {
    {0x0447, "SP 112"},
    {0x0448, "SP 112SU"}, /* also sold as SP 111SU */
    {0x0449, "SP 112SF"}, /* also sold as SP 111SF */
};

const ricoh_model_t *ricoh_model_for_pid(uint16_t pid) {
  for (size_t i = 0; i < sizeof(models) / sizeof(models[0]); i++)
    if (models[i].pid == pid)
      return &models[i];
  return NULL;
}

int ricoh_usb_init(libusb_context **ctx) {
  int rc = libusb_init(ctx);
  const char *debug = getenv("RICOH_USB_DEBUG");

  if (rc == 0 && debug != NULL)
    libusb_set_option(*ctx, LIBUSB_OPTION_LOG_LEVEL, atoi(debug));
  return rc;
}

bool ricoh_1284_get(const char *device_id, const char *key, char *out,
                    size_t size) {
  const char *p = device_id;
  size_t klen = strlen(key);

  if (size == 0)
    return false;
  out[0] = '\0';
  while (p != NULL && *p) {
    while (*p == ' ' || *p == ';')
      p++;
    if (!strncasecmp(p, key, klen) && p[klen] == ':') {
      const char *v = p + klen + 1;
      size_t n = strcspn(v, ";");
      if (n >= size)
        n = size - 1;
      memcpy(out, v, n);
      out[n] = '\0';
      while (n > 0 && isspace((unsigned char)out[n - 1]))
        out[--n] = '\0';
      return true;
    }
    p = strchr(p, ';');
  }
  return false;
}

/* Locate the printer-class interface and its bulk endpoints. */
static bool find_printer_interface(libusb_device *device, int *config,
                                   int *iface, int *alt, uint8_t *ep_out,
                                   uint8_t *ep_in) {
  struct libusb_config_descriptor *cfg;
  bool found = false;

  if (libusb_get_active_config_descriptor(device, &cfg) != 0 &&
      libusb_get_config_descriptor(device, 0, &cfg) != 0)
    return false;
  for (int i = 0; i < cfg->bNumInterfaces && !found; i++) {
    const struct libusb_interface *itf = &cfg->interface[i];
    for (int a = 0; a < itf->num_altsetting && !found; a++) {
      const struct libusb_interface_descriptor *d = &itf->altsetting[a];
      uint8_t out = 0, in = 0;
      if (d->bInterfaceClass != LIBUSB_CLASS_PRINTER)
        continue;
      for (int e = 0; e < d->bNumEndpoints; e++) {
        const struct libusb_endpoint_descriptor *ep = &d->endpoint[e];
        if ((ep->bmAttributes & 3) != LIBUSB_TRANSFER_TYPE_BULK)
          continue;
        if (ep->bEndpointAddress & LIBUSB_ENDPOINT_IN)
          in = in ? in : ep->bEndpointAddress;
        else
          out = out ? out : ep->bEndpointAddress;
      }
      if (out) {
        *config = cfg->bConfigurationValue;
        *iface = d->bInterfaceNumber;
        *alt = d->bAlternateSetting;
        *ep_out = out;
        *ep_in = in;
        found = true;
      }
    }
  }
  libusb_free_config_descriptor(cfg);
  return found;
}

static void read_strings(libusb_device_handle *h, libusb_device *device,
                         char *serial, size_t ssize, char *make,
                         size_t msize, char *model, size_t mdsize) {
  struct libusb_device_descriptor dd;

  serial[0] = make[0] = model[0] = '\0';
  if (libusb_get_device_descriptor(device, &dd) != 0)
    return;
  if (dd.iSerialNumber)
    libusb_get_string_descriptor_ascii(h, dd.iSerialNumber,
                                       (unsigned char *)serial, (int)ssize);
  if (dd.iManufacturer)
    libusb_get_string_descriptor_ascii(h, dd.iManufacturer,
                                       (unsigned char *)make, (int)msize);
  if (dd.iProduct)
    libusb_get_string_descriptor_ascii(h, dd.iProduct,
                                       (unsigned char *)model, (int)mdsize);
}

static void copy_str(char *dst, size_t size, const char *src) {
  size_t n = strlen(src);

  if (size == 0)
    return;
  if (n >= size)
    n = size - 1;
  memcpy(dst, src, n);
  dst[n] = '\0';
}

/* Fill make/model from the device ID, falling back to string descriptors. */
static void identify(const char *device_id, uint16_t pid, char *make,
                     size_t msize, char *model, size_t mdsize) {
  char v[256];

  if (ricoh_1284_get(device_id, "MFG", v, sizeof(v)) ||
      ricoh_1284_get(device_id, "MANUFACTURER", v, sizeof(v)))
    copy_str(make, msize, v);
  if (ricoh_1284_get(device_id, "MDL", v, sizeof(v)) ||
      ricoh_1284_get(device_id, "MODEL", v, sizeof(v)))
    copy_str(model, mdsize, v);
  if (!make[0])
    snprintf(make, msize, "RICOH");
  if (!model[0]) {
    const ricoh_model_t *m = ricoh_model_for_pid(pid);
    snprintf(model, mdsize, "%s DDST", m ? m->model : "SP 1xx");
  }
}

static int claim(libusb_device_handle *h, int iface) {
  int rc = libusb_claim_interface(h, iface);

  if (rc == LIBUSB_ERROR_BUSY &&
      libusb_kernel_driver_active(h, iface) == 1 &&
      libusb_detach_kernel_driver(h, iface) == 0)
    rc = libusb_claim_interface(h, iface);
  return rc;
}

int ricoh_usb_device_id(ricoh_dev_t *dev, char *buf, size_t size) {
  unsigned char raw[1024];
  int rc, length;

  if (size == 0)
    return LIBUSB_ERROR_INVALID_PARAM;
  buf[0] = '\0';
  /* GET_DEVICE_ID: wValue = configuration index, wIndex = iface << 8 | alt */
  rc = ricoh_usb_control(dev,
                         LIBUSB_ENDPOINT_IN | LIBUSB_REQUEST_TYPE_CLASS |
                             LIBUSB_RECIPIENT_INTERFACE,
                         0, (uint16_t)(dev->config > 0 ? dev->config - 1 : 0),
                         (uint16_t)((dev->iface << 8) | dev->alt), raw,
                         sizeof(raw), 3000);
  if (rc < 2)
    return rc < 0 ? rc : LIBUSB_ERROR_IO;
  length = (raw[0] << 8) | raw[1];
  if (length > rc || length < 2)
    length = rc; /* some firmware gets the byte order wrong */
  length -= 2;
  if ((size_t)length >= size)
    length = (int)size - 1;
  memcpy(buf, raw + 2, (size_t)length);
  buf[length] = '\0';
  return length;
}

static bool is_candidate(libusb_device *device, uint16_t *pid) {
  struct libusb_device_descriptor dd;

  if (libusb_get_device_descriptor(device, &dd) != 0 ||
      dd.idVendor != RICOH_VID)
    return false;
  *pid = dd.idProduct;
  return true;
}

/* Fill `dev` for an opened printer and optionally claim its interface. */
static int attach(ricoh_dev_t *dev, libusb_device *device,
                  libusb_device_handle *h, uint16_t pid, int config,
                  int iface, int alt, uint8_t out, uint8_t in, const char *sn,
                  const char *make, const char *model, bool want_claim) {
  int rc;

  dev->handle = h;
  dev->pid = pid;
  dev->bus = libusb_get_bus_number(device);
  dev->address = libusb_get_device_address(device);
  dev->config = config;
  dev->iface = iface;
  dev->alt = alt;
  dev->ep_out = out;
  dev->ep_in = in;
  snprintf(dev->serial, sizeof(dev->serial), "%s", sn);
  libusb_set_auto_detach_kernel_driver(h, 1);
  if (want_claim) {
    rc = claim(h, iface);
    if (rc != 0) {
      libusb_close(h);
      dev->handle = NULL;
      return rc;
    }
    dev->claimed = true;
    if (alt != 0)
      libusb_set_interface_alt_setting(h, iface, alt);
  }
  if (ricoh_usb_device_id(dev, dev->device_id, sizeof(dev->device_id)) < 0)
    dev->device_id[0] = '\0';
  snprintf(dev->make, sizeof(dev->make), "%s", make);
  snprintf(dev->model, sizeof(dev->model), "%s", model);
  if (dev->device_id[0]) {
    dev->make[0] = dev->model[0] = '\0';
    identify(dev->device_id, pid, dev->make, sizeof(dev->make), dev->model,
             sizeof(dev->model));
  } else if (!dev->model[0]) {
    identify("", pid, dev->make, sizeof(dev->make), dev->model,
             sizeof(dev->model));
  }
  return 0;
}

int ricoh_usb_open(libusb_context *ctx, ricoh_dev_t *dev, const char *serial,
                   bool want_claim) {
  libusb_device **list;
  ssize_t n = libusb_get_device_list(ctx, &list);
  int rc = LIBUSB_ERROR_NO_DEVICE;

  memset(dev, 0, sizeof(*dev));
  dev->ctx = ctx;
  if (n < 0)
    return (int)n;
  for (ssize_t i = 0; i < n; i++) {
    libusb_device *device = list[i];
    libusb_device_handle *h;
    uint16_t pid;
    int config, iface, alt;
    uint8_t out, in;
    char sn[128], make[64], model[128];

    if (!is_candidate(device, &pid) ||
        !find_printer_interface(device, &config, &iface, &alt, &out, &in))
      continue;
    if ((rc = libusb_open(device, &h)) != 0)
      continue;
    read_strings(h, device, sn, sizeof(sn), make, sizeof(make), model,
                 sizeof(model));
    if (serial != NULL && *serial && strcmp(serial, sn) != 0) {
      libusb_close(h);
      rc = LIBUSB_ERROR_NO_DEVICE;
      continue;
    }
    rc = attach(dev, device, h, pid, config, iface, alt, out, in, sn, make,
                model, want_claim);
    break;
  }
  libusb_free_device_list(list, 1);
  return rc;
}

#if LIBUSB_API_VERSION >= 0x01000107 /* libusb_wrap_sys_device: 1.0.23 */
int ricoh_usb_wrap(libusb_context *ctx, intptr_t fd, ricoh_dev_t *dev,
                   bool want_claim) {
  libusb_device_handle *h;
  libusb_device *device;
  uint16_t pid;
  int config, iface, alt, rc;
  uint8_t out, in;
  char sn[128], make[64], model[128];

  memset(dev, 0, sizeof(*dev));
  dev->ctx = ctx;
  if ((rc = libusb_wrap_sys_device(ctx, fd, &h)) != 0)
    return rc;
  device = libusb_get_device(h);
  if (!is_candidate(device, &pid) ||
      !find_printer_interface(device, &config, &iface, &alt, &out, &in)) {
    libusb_close(h); /* does not close `fd` */
    return LIBUSB_ERROR_NOT_FOUND;
  }
  read_strings(h, device, sn, sizeof(sn), make, sizeof(make), model,
               sizeof(model));
  return attach(dev, device, h, pid, config, iface, alt, out, in, sn, make,
                model, want_claim);
}
#endif

int ricoh_usb_claim(ricoh_dev_t *dev) {
  int rc;

  if (dev->handle == NULL)
    return LIBUSB_ERROR_NO_DEVICE;
  if (dev->claimed)
    return 0;
  if ((rc = claim(dev->handle, dev->iface)) != 0)
    return rc;
  dev->claimed = true;
  if (dev->alt != 0)
    libusb_set_interface_alt_setting(dev->handle, dev->iface, dev->alt);
  return 0;
}

void ricoh_usb_release(ricoh_dev_t *dev) {
  if (dev->handle != NULL && dev->claimed)
    libusb_release_interface(dev->handle, dev->iface);
  dev->claimed = false;
}

void ricoh_usb_close(ricoh_dev_t *dev) {
  if (dev->handle == NULL)
    return;
  if (dev->claimed)
    libusb_release_interface(dev->handle, dev->iface);
  libusb_close(dev->handle);
  dev->handle = NULL;
  dev->claimed = false;
}

int ricoh_usb_find(libusb_context *ctx, ricoh_found_t *out, int max,
                   bool device_id) {
  libusb_device **list;
  ssize_t n = libusb_get_device_list(ctx, &list);
  int count = 0;

  if (n < 0)
    return (int)n;
  for (ssize_t i = 0; i < n && count < max; i++) {
    libusb_device *device = list[i];
    ricoh_found_t *f = &out[count];
    ricoh_dev_t tmp;
    uint16_t pid;
    int config, iface, alt;
    uint8_t ep_out, ep_in;

    if (!is_candidate(device, &pid) ||
        !find_printer_interface(device, &config, &iface, &alt, &ep_out,
                                &ep_in))
      continue;
    memset(f, 0, sizeof(*f));
    f->pid = pid;
    f->bus = libusb_get_bus_number(device);
    f->address = libusb_get_device_address(device);
    memset(&tmp, 0, sizeof(tmp));
    tmp.ctx = ctx;
    tmp.config = config;
    tmp.iface = iface;
    tmp.alt = alt;
    if (libusb_open(device, &tmp.handle) == 0) {
      libusb_set_auto_detach_kernel_driver(tmp.handle, 1);
      read_strings(tmp.handle, device, f->serial, sizeof(f->serial), f->make,
                   sizeof(f->make), f->model, sizeof(f->model));
      if (!device_id ||
          ricoh_usb_device_id(&tmp, f->device_id, sizeof(f->device_id)) < 0)
        f->device_id[0] = '\0';
      ricoh_usb_close(&tmp);
    }
    if (f->device_id[0]) {
      f->make[0] = f->model[0] = '\0';
      identify(f->device_id, pid, f->make, sizeof(f->make), f->model,
               sizeof(f->model));
    } else if (!f->model[0]) {
      identify("", pid, f->make, sizeof(f->make), f->model, sizeof(f->model));
    }
    count++;
  }
  libusb_free_device_list(list, 1);
  return count;
}

int ricoh_usb_write(ricoh_dev_t *dev, const void *data, size_t length,
                    unsigned timeout_ms, size_t *done) {
  const unsigned char *p = data;
  size_t total = 0;
  int rc = 0;

  while (total < length) {
    int chunk = length - total > 65536 ? 65536 : (int)(length - total);
    int sent = 0;
    rc = libusb_bulk_transfer(dev->handle, dev->ep_out,
                              (unsigned char *)p + total, chunk, &sent,
                              timeout_ms);
    total += (size_t)sent;
    if (rc != 0)
      break;
  }
  if (done)
    *done = total;
  return rc;
}

int ricoh_usb_read(ricoh_dev_t *dev, void *data, size_t length,
                   unsigned timeout_ms, size_t *done) {
  int got = 0, rc;

  if (dev->ep_in == 0)
    return LIBUSB_ERROR_NOT_SUPPORTED;
  rc = libusb_bulk_transfer(dev->handle, dev->ep_in, data,
                            length > 65536 ? 65536 : (int)length, &got,
                            timeout_ms);
  if (done)
    *done = (size_t)got;
  return rc;
}

int ricoh_usb_control(ricoh_dev_t *dev, uint8_t request_type,
                      uint8_t request, uint16_t value, uint16_t index,
                      void *data, uint16_t length, unsigned timeout_ms) {
  /*
   * No interface is claimed for control requests: Linux usbfs lets vendor
   * requests through unconditionally and special-cases the printer-class
   * GET_DEVICE_ID (bmRequestType 0xA1, wIndex = iface << 8 | alt), so status
   * queries never disturb usblp, CUPS or a scan on the other interface.
   */
  return libusb_control_transfer(dev->handle, request_type, request, value,
                                 index, data, length, timeout_ms);
}
