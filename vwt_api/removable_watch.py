"""Follow file notifications on a selected removable drive across mount changes."""

import argparse
import re
import sys
import time
from pathlib import Path

from .file_watch import ERROR_NOTIFY_ENUM_DIR, watch
from .terminal_write_client import DestinationError, _fingerprint, _volume_info
from .volume_watch import emit
from .windows_preflight import removable_drives


def mounted_volume(drive):
    drives = removable_drives()
    if drives is None:
        raise DestinationError("Drive enumeration failed")
    if drive not in drives:
        return None
    kind, volume = _volume_info(Path(drive + "\\"))
    if kind != 2:
        raise DestinationError("Drive changed during enumeration")
    return volume


def follow(drive, report=emit):
    previous = None
    failed = False
    while True:
        try:
            volume = mounted_volume(drive)
        except (DestinationError, OSError):
            if not failed:
                report(event="scan_failed", drive=drive)
            failed = True
            time.sleep(2)
            continue
        if failed:
            report(event="scan_recovered", drive=drive)
            failed = False
        if volume != previous:
            event = "removed" if not volume else ("replaced" if previous else "attached")
            report(event=event, drive=drive, fingerprint_prefix=_fingerprint(volume or previous)[:12])
            previous = volume
        if not volume:
            time.sleep(2)
            continue

        prefix = _fingerprint(volume)[:12]
        next_check = time.monotonic() + 2

        def forward(**item):
            report(drive=drive, fingerprint_prefix=prefix, **item)

        def changed():
            nonlocal next_check
            now = time.monotonic()
            if now < next_check:
                return False
            next_check = now + 2
            try:
                return mounted_volume(drive) != volume
            except (DestinationError, OSError):
                return True

        try:
            # Use the GUID root directly. Reusing the letter must not redirect this handle.
            watch(volume, forward, recursive=True, should_stop=changed)
        except OSError as error:
            code = getattr(error, "winerror", None)
            forward(event="notification_gap" if code == ERROR_NOTIFY_ENUM_DIR else "watch_failed", code=code)
            time.sleep(2)
        else:
            forward(event="watch_stopped")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drive", help="Removable drive letter, e.g. F:")
    args = parser.parse_args(argv)
    if sys.platform != "win32" or not re.fullmatch("[A-Za-z]:", args.drive):
        parser.error("Select a Windows drive letter, e.g. F:")
    drive = args.drive.upper()
    emit(event="monitoring", drive=drive)
    try:
        follow(drive)
    except KeyboardInterrupt:
        emit(event="stopped", drive=drive)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
