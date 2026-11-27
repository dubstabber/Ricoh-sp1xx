/*
 * USB access to Ricoh SP 110/111/112 series printers (libusb-1.0).
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef RICOH_USB_H
#define RICOH_USB_H

#include <libusb.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define RICOH_VID 0x05ca

typedef struct {
  uint16_t pid;
  const char *model; /* e.g. "SP 112SU" */
} ricoh_model_t;

typedef struct {
  libusb_context *ctx;
  libusb_device_handle *handle;
  uint16_t pid;
  uint8_t bus, address;
  int config;
  int iface; /* printer-class interface */
  int alt;
  uint8_t ep_out, ep_in; /* bulk endpoints, ep_in 0 if unidirectional */
  bool claimed; /* printer interface claimed (print jobs only) */
  char serial[128];
  char device_id[1024]; /* IEEE 1284 device ID */
  char make[64], model[128];
} ricoh_dev_t;

typedef struct {
  uint16_t pid;
  uint8_t bus, address;
  char serial[128];
  char device_id[1024];
  char make[64], model[128];
} ricoh_found_t;

/* Known product (NULL when the PID is not in the table). */
const ricoh_model_t *ricoh_model_for_pid(uint16_t pid);

/* Initialise a libusb context (log level from $RICOH_USB_DEBUG). */
int ricoh_usb_init(libusb_context **ctx);

/*
 * Enumerate Ricoh printers. Returns the number found (<= max) or a
 * negative libusb error. Devices that cannot be opened are still listed
 * with an empty serial. With `device_id`, the IEEE 1284 ID is read too
 * (no interface is claimed for that).
 */
int ricoh_usb_find(libusb_context *ctx, ricoh_found_t *out, int max,
                   bool device_id);

/*
 * Open a printer. `serial` selects a device (NULL/"" = first found).
 * With `claim`, the printer interface is claimed (detaching usblp) for
 * bulk printing. The 1284 device ID is read in both cases.
 */
int ricoh_usb_open(libusb_context *ctx, ricoh_dev_t *dev, const char *serial,
                   bool claim);
/*
 * Open the printer from an already open usbfs file descriptor (Android's
 * UsbDeviceConnection.getFileDescriptor()). `ctx` must have been created
 * with LIBUSB_OPTION_NO_DEVICE_DISCOVERY. The fd stays owned by the caller.
 */
#if LIBUSB_API_VERSION >= 0x01000107
int ricoh_usb_wrap(libusb_context *ctx, intptr_t fd, ricoh_dev_t *dev,
                   bool claim);
#endif
void ricoh_usb_close(ricoh_dev_t *dev);

/* Claim / release the printer interface of an open printer (for a job). */
int ricoh_usb_claim(ricoh_dev_t *dev);
void ricoh_usb_release(ricoh_dev_t *dev);

/* Bulk write; on timeout returns LIBUSB_ERROR_TIMEOUT with *done set. */
int ricoh_usb_write(ricoh_dev_t *dev, const void *data, size_t length,
                    unsigned timeout_ms, size_t *done);

/* Bulk read from the printer's IN endpoint (if any). */
int ricoh_usb_read(ricoh_dev_t *dev, void *data, size_t length,
                   unsigned timeout_ms, size_t *done);

/*
 * Control transfer (never claims an interface). Returns bytes
 * transferred or a negative libusb error.
 */
int ricoh_usb_control(ricoh_dev_t *dev, uint8_t request_type,
                      uint8_t request, uint16_t value, uint16_t index,
                      void *data, uint16_t length, unsigned timeout_ms);

/* IEEE 1284 device ID via the printer-class GET_DEVICE_ID request. */
int ricoh_usb_device_id(ricoh_dev_t *dev, char *buf, size_t size);

/* Value of a 1284 device-ID key (MFG/MANUFACTURER, MDL/MODEL, ...). */
bool ricoh_1284_get(const char *device_id, const char *key, char *out,
                    size_t size);

#endif
