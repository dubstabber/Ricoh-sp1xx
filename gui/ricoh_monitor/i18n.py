"""Translations for the monitor, selected from the system locale."""
import gettext
import os

_LOCALE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "locale")
_translation = gettext.translation("ricoh-monitor", localedir=_LOCALE_DIR,
                                   fallback=True)
_ = _translation.gettext
# A message in a context (msgctxt): xgettext finds these with
# --keyword=pgettext:1c,2 (not a default for Python).
pgettext = _translation.pgettext
