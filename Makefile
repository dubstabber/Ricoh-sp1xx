# Ricoh SP 110/111/112 series driver for Linux (CUPS) + status utility.
#
# Build dependencies (Fedora): cups-devel jbigkit-devel libusb1-devel gettext
#                     (Debian): libcups2-dev libjbig-dev libusb-1.0-0-dev gettext
#     (Alpine, postmarketOS): cups-dev libusb-dev; jbigkit is not packaged,
#                             build its source in: JBIG_DIR=.../libjbig
# Runtime: ghostscript (cups-filters), python3-pyside6 for the utility
#          (its Print tab opens PDFs with QtPdf and encodes pages with
#          ricoh-sp1xx-encode, the installed build/ddst-encode),
#          python3 for the print server's live status (ricoh-sp1xx-server).

PREFIX        ?= /usr
DESTDIR       ?=
CC            ?= cc
CFLAGS        ?= -O2 -g
WARN          := -Wall -Wextra -Wno-deprecated-declarations
CPPFLAGS      ?=
LDFLAGS       ?=
INSTALL_STRIP ?= -s
MSGFMT        ?= msgfmt

CUPS_CONFIG   ?= cups-config
PKG_CONFIG    ?= pkg-config
CUPS_CFLAGS   ?= $(shell $(CUPS_CONFIG) --cflags 2>/dev/null)
CUPS_LIBS     ?= $(shell $(CUPS_CONFIG) --libs 2>/dev/null || echo -lcups)
USB_CFLAGS    ?= $(shell $(PKG_CONFIG) --cflags libusb-1.0 2>/dev/null)
USB_LIBS      ?= $(shell $(PKG_CONFIG) --libs libusb-1.0 2>/dev/null || echo -lusb-1.0)
# jbigkit: the system library, or with JBIG_DIR=path/to/jbigkit-2.1/libjbig
# its source compiled into the filter and encoder (see install.sh).
JBIG_DIR      ?=
ifeq ($(JBIG_DIR),)
JBIG_CFLAGS   ?=
JBIG_LIBS     ?= -ljbig
JBIG_OBJS     :=
else
JBIG_CFLAGS   := -I$(JBIG_DIR)
JBIG_LIBS     :=
JBIG_OBJS      = $(B)/jbig/jbig.o $(B)/jbig/jbig_ar.o # B is set below
endif
CUPS_SERVERBIN?= $(shell $(CUPS_CONFIG) --serverbin 2>/dev/null || echo $(PREFIX)/lib/cups)

PPDDIR        ?= $(PREFIX)/share/ppd/ricoh-sp1xx
DATADIR       ?= $(PREFIX)/share/ricoh-sp1xx
UDEVDIR       ?= $(PREFIX)/lib/udev/rules.d
BINDIR        ?= $(PREFIX)/bin
APPDIR        ?= $(PREFIX)/share/applications

B := build
# Source paths are recorded relative to the project (debug info, __FILE__),
# so binaries do not carry the build machine's directory layout.
PATHMAP := -ffile-prefix-map=$(CURDIR)=.
DEFS := -DHALFTONE_DIR='"$(DATADIR)/halftones"' $(PATHMAP)

FILTER  := $(B)/rastertoricohddst
BACKEND := $(B)/ricohsp
NETBACKEND := $(B)/ricohnet
TOOL    := $(B)/ricoh-sp1xx
ENCODER := $(B)/ddst-encode

all: $(FILTER) $(BACKEND) $(NETBACKEND) $(TOOL) $(ENCODER) ppds translations

$(B):
	mkdir -p $(B)

LOCALE_PL := gui/ricoh_monitor/locale/pl/LC_MESSAGES/ricoh-monitor.mo
translations: $(LOCALE_PL)
$(LOCALE_PL): gui/po/pl.po
	mkdir -p $(dir $@)
	$(MSGFMT) --check -o $@ $<

$(B)/%.o: src/%.c src/*.h | $(B)
	$(CC) $(CPPFLAGS) $(DEFS) $(CUPS_CFLAGS) $(USB_CFLAGS) $(JBIG_CFLAGS) $(CFLAGS) $(WARN) -c -o $@ $<

# Bundled jbigkit (JBIG_DIR): third-party code, built without our warnings.
$(B)/jbig/%.o: $(JBIG_DIR)/%.c $(JBIG_DIR)/jbig.h | $(B)
	mkdir -p $(B)/jbig
	$(CC) $(CPPFLAGS) -ffile-prefix-map=$(abspath $(JBIG_DIR))=jbigkit $(CFLAGS) -w -c -o $@ $<

CORE := $(B)/ddst.o $(B)/halftone.o $(B)/render.o $(B)/scantext.o $(B)/spool.o

$(FILTER): $(B)/rastertoricohddst.o $(CORE) $(JBIG_OBJS)
	$(CC) $(LDFLAGS) -o $@ $^ $(CUPS_LIBS) $(JBIG_LIBS) -lm

$(ENCODER): $(B)/ddst-encode.o $(CORE) $(JBIG_OBJS)
	$(CC) $(LDFLAGS) -o $@ $^ $(JBIG_LIBS) -lm

$(BACKEND): $(B)/backend.o $(B)/pjlstream.o $(B)/ricohusb.o $(B)/proto.o $(B)/status.o
	$(CC) $(LDFLAGS) -o $@ $^ $(CUPS_LIBS) $(USB_LIBS)

# ricohnet: a print server's queue, rendered here (it runs CUPS's ipp backend).
$(B)/ricohnet.o: src/ricohnet.c | $(B)
	$(CC) $(CPPFLAGS) -DCUPS_SERVERBIN='"$(CUPS_SERVERBIN)"' $(PATHMAP) $(CFLAGS) $(WARN) -c -o $@ $<

$(NETBACKEND): $(B)/ricohnet.o
	$(CC) $(LDFLAGS) -o $@ $^

$(TOOL): $(B)/tool.o $(B)/ricohusb.o $(B)/proto.o $(B)/status.o $(B)/settings.o $(B)/json.o
	$(CC) $(LDFLAGS) -o $@ $^ $(USB_LIBS)

# Test builds of the USB programs against the fake printer (tests/fakeusb.c).
FAKE := $(B)/test/fakeusb.o
$(FAKE): tests/fakeusb.c | $(B)
	mkdir -p $(B)/test
	$(CC) $(CPPFLAGS) $(USB_CFLAGS) $(CFLAGS) $(WARN) -c -o $@ $<

$(B)/test/ricoh-sp1xx: $(B)/tool.o $(B)/ricohusb.o $(B)/proto.o $(B)/status.o $(B)/settings.o $(B)/json.o $(FAKE)
	$(CC) $(LDFLAGS) -o $@ $^

# The test backend follows jobs with a short poll interval.
$(B)/test/backend.o: src/backend.c src/*.h | $(B)
	mkdir -p $(B)/test
	$(CC) $(CPPFLAGS) $(DEFS) -DJOB_POLL_MS=50 -DCANCEL_CUT_S=1 -DCANCEL_END_S=2 $(CUPS_CFLAGS) $(USB_CFLAGS) $(CFLAGS) $(WARN) -c -o $@ $<

$(B)/test/ricohsp: $(B)/test/backend.o $(B)/pjlstream.o $(B)/ricohusb.o $(B)/proto.o $(B)/status.o $(FAKE)
	$(CC) $(LDFLAGS) -o $@ $^ $(CUPS_LIBS)

# The command library (Android front end) driven through ricoh_usb_wrap.
$(B)/test/toollib.o: src/tool.c src/*.h | $(B)
	mkdir -p $(B)/test
	$(CC) $(CPPFLAGS) $(DEFS) -DRICOH_TOOL_LIBRARY $(USB_CFLAGS) $(CFLAGS) $(WARN) -c -o $@ $<

$(B)/test/toollib: tests/toollib.c $(B)/test/toollib.o $(B)/ricohusb.o $(B)/proto.o $(B)/status.o $(B)/settings.o $(B)/json.o $(FAKE)
	$(CC) $(CPPFLAGS) -Isrc $(USB_CFLAGS) $(CFLAGS) $(WARN) $(LDFLAGS) -o $@ $^

$(B)/test/pjlfinish: tests/pjlfinish.c $(B)/pjlstream.o | $(B)
	mkdir -p $(B)/test
	$(CC) $(CPPFLAGS) -Isrc $(CFLAGS) $(WARN) $(LDFLAGS) -o $@ $^

fake: $(B)/test/ricoh-sp1xx $(B)/test/ricohsp $(B)/test/toollib $(B)/test/pjlfinish

PPD_STAMP := ppd/out/.generated
ppds: $(PPD_STAMP)
$(PPD_STAMP): ppd/generate.py
	python3 -I ppd/generate.py ppd/out
	touch $@

# Rebuild render.o when DATADIR (compiled-in halftone path) changes.
$(B)/datadir.stamp: FORCE | $(B)
	@printf '%s\n' '$(DATADIR)' | cmp -s - $@ || printf '%s\n' '$(DATADIR)' > $@
$(B)/render.o: $(B)/datadir.stamp
FORCE:

test: all fake
	python3 -I tests/run_tests.py

install: all
	install -d $(DESTDIR)$(CUPS_SERVERBIN)/filter $(DESTDIR)$(CUPS_SERVERBIN)/backend
	install $(INSTALL_STRIP) -m 0755 $(FILTER) $(DESTDIR)$(CUPS_SERVERBIN)/filter/
	install $(INSTALL_STRIP) -m 0700 $(BACKEND) $(DESTDIR)$(CUPS_SERVERBIN)/backend/ricohsp
	install $(INSTALL_STRIP) -m 0700 $(NETBACKEND) $(DESTDIR)$(CUPS_SERVERBIN)/backend/ricohnet
	install -d $(DESTDIR)$(PPDDIR) $(DESTDIR)$(DATADIR)/halftones $(DESTDIR)$(BINDIR)
	install -m 0644 ppd/out/*.ppd $(DESTDIR)$(PPDDIR)/
	install $(INSTALL_STRIP) -m 0755 $(TOOL) $(DESTDIR)$(BINDIR)/
	install $(INSTALL_STRIP) -m 0755 $(ENCODER) $(DESTDIR)$(BINDIR)/ricoh-sp1xx-encode
	install -m 0755 server/ricoh-sp1xx-server $(DESTDIR)$(BINDIR)/
	install -d $(DESTDIR)$(UDEVDIR)
	install -m 0644 udev/60-ricoh-sp1xx.rules $(DESTDIR)$(UDEVDIR)/
	install -d $(DESTDIR)$(DATADIR)/gui/ricoh_monitor
	install -m 0644 gui/ricoh_monitor/*.py $(DESTDIR)$(DATADIR)/gui/ricoh_monitor/
	install -d $(DESTDIR)$(DATADIR)/gui/ricoh_monitor/locale/pl/LC_MESSAGES
	install -m 0644 $(LOCALE_PL) $(DESTDIR)$(DATADIR)/gui/ricoh_monitor/locale/pl/LC_MESSAGES/
	sed 's|/usr/share/ricoh-sp1xx/halftones|$(DATADIR)/halftones|' \
	    tools/ricoh-sp1xx-import-halftones > $(DESTDIR)$(BINDIR)/ricoh-sp1xx-import-halftones
	chmod 0755 $(DESTDIR)$(BINDIR)/ricoh-sp1xx-import-halftones
	sed 's|@DATADIR@|$(DATADIR)|' gui/ricoh-monitor.in > $(DESTDIR)$(BINDIR)/ricoh-monitor
	chmod 0755 $(DESTDIR)$(BINDIR)/ricoh-monitor
	install -d $(DESTDIR)$(APPDIR)
	install -m 0644 gui/ricoh-monitor.desktop $(DESTDIR)$(APPDIR)/

uninstall:
	rm -f $(DESTDIR)$(CUPS_SERVERBIN)/filter/rastertoricohddst
	rm -f $(DESTDIR)$(CUPS_SERVERBIN)/backend/ricohsp
	rm -f $(DESTDIR)$(CUPS_SERVERBIN)/backend/ricohnet
	rm -f $(DESTDIR)$(PPDDIR)/Ricoh-SP_*.ppd
	-rmdir $(DESTDIR)$(PPDDIR) 2>/dev/null
	rm -f $(DESTDIR)$(DATADIR)/gui/ricoh_monitor/*.py
	rm -rf $(DESTDIR)$(DATADIR)/gui/ricoh_monitor/__pycache__ $(DESTDIR)$(DATADIR)/gui/ricoh_monitor/locale
	rm -f $(DESTDIR)$(DATADIR)/halftones/*.HFT
	-rmdir $(DESTDIR)$(DATADIR)/gui/ricoh_monitor $(DESTDIR)$(DATADIR)/gui \
	    $(DESTDIR)$(DATADIR)/halftones $(DESTDIR)$(DATADIR) 2>/dev/null
	rm -f $(DESTDIR)$(BINDIR)/ricoh-sp1xx $(DESTDIR)$(BINDIR)/ricoh-monitor
	rm -f $(DESTDIR)$(BINDIR)/ricoh-sp1xx-encode
	rm -f $(DESTDIR)$(BINDIR)/ricoh-sp1xx-server
	rm -f $(DESTDIR)$(BINDIR)/ricoh-sp1xx-import-halftones
	rm -f $(DESTDIR)$(UDEVDIR)/60-ricoh-sp1xx.rules
	rm -f $(DESTDIR)$(APPDIR)/ricoh-monitor.desktop

clean:
	rm -rf $(B) ppd/out gui/ricoh_monitor/locale

.PHONY: all fake ppds translations test install uninstall clean FORCE
