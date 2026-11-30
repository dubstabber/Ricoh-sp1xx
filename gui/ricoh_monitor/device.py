"""Printer access through the `ricoh-sp1xx` command-line tool (JSON).

All USB protocol knowledge lives in the C tool; this module only runs it.
"""
import json
import os
import shutil
import subprocess
from .i18n import _

_HERE = os.path.dirname(os.path.abspath(__file__))


class DeviceError(Exception):
    """The tool failed; `str(e)` is a user-presentable message."""


def tool_path():
    env = os.environ.get("RICOH_SP1XX_TOOL")
    if env:
        return env
    # Running from a source checkout: gui/ricoh_monitor -> build/ricoh-sp1xx
    dev = os.path.join(_HERE, "..", "..", "build", "ricoh-sp1xx")
    if os.access(dev, os.X_OK):
        return os.path.abspath(dev)
    return shutil.which("ricoh-sp1xx") or "ricoh-sp1xx"


def run(*args, serial=None, timeout=20):
    """Run the tool with --json and return the decoded object."""
    cmd = [tool_path(), "--json"]
    if serial:
        cmd += ["--serial", serial]
    cmd += list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout)
    except FileNotFoundError:
        raise DeviceError(_("The ricoh-sp1xx tool is not installed."))
    except subprocess.TimeoutExpired:
        raise DeviceError(_("The printer did not answer in time."))
    out = r.stdout.strip()
    data = None
    if out:
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise DeviceError(_("Unexpected output from ricoh-sp1xx: %s") % out[:200])
    if r.returncode != 0:
        msg = (data or {}).get("error") if isinstance(data, dict) else None
        raise DeviceError(msg or r.stderr.strip() or _("ricoh-sp1xx failed (%d)")
                          % r.returncode)
    return data


def list_printers():
    return run("list").get("printers", [])


def status(serial=None):
    return run("status", serial=serial)


def info(serial=None):
    return run("info", serial=serial)


def schema(serial=None):
    return run("schema", serial=serial)


def get_settings(serial=None):
    return run("get", serial=serial)


def set_settings(values, serial=None):
    args = ["set"] + ["%s=%s" % (k, v) for k, v in values.items()]
    return run(*args, serial=serial, timeout=30)


def job_log(serial=None):
    return run("joblog", serial=serial)


def counters(serial=None):
    return run("counters", serial=serial)


def print_report(kind, serial=None):
    return run("report", kind, serial=serial)
