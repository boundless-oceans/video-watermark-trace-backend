"""Follow file notifications on a selected removable drive across mount changes."""

import argparse
import os
import re
import sqlite3
import stat
import sys
import time
from pathlib import Path, PureWindowsPath

from .config import load_settings
from .errors import ApiError
from .terminal_audit import prepare_observations, record_observation
from .file_watch import ERROR_NOTIFY_ENUM_DIR, ExportMatcher, watch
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


def _folder(name):
    if (not re.fullmatch(r'[\w .()-]+', name) or name.endswith((" ", "."))
            or PureWindowsPath(name).is_reserved()):
        raise argparse.ArgumentTypeError("Select a single subdirectory name, e.g. VWT-Test")
    return name


def follow(drive, report=emit, *, match_exports=None, record_matches=False):
    folder = _folder(match_exports) if match_exports is not None else None
    data_dir = load_settings().data_dir if folder else None
    if record_matches:
        if not folder:
            raise ValueError("Recording requires an export matching folder.")
        token = os.environ.get("VWT_TERMINAL_TOKEN", "")
        try:
            prepare_observations(data_dir, token)
        except (ApiError, sqlite3.Error, OSError) as error:
            report(event="observation_failed", code=getattr(error, "code", "storage_unavailable"))
            return 1
    bound = None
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
        if folder:
            if bound is None:
                bound = volume
            elif volume != bound:
                report(event="volume_changed", drive=drive, fingerprint_prefix=prefix)
                return 1
        next_check = time.monotonic() + 2

        def forward(**item):
            report(drive=drive, fingerprint_prefix=prefix, **item)
            if record_matches and item["event"] == "export_match":
                try:
                    event_id = record_observation(data_dir, token, prefix, item["trace_ids"])
                except (sqlite3.Error, OSError, ValueError) as error:
                    raise ApiError(503, "storage_unavailable", "无法保存命中记录。") from error
                report(event="observation_saved", name_id=item["name_id"], event_id=event_id)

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
            if folder:
                # Path(volume) can drop the trailing slash on Python 3.10.
                directory = Path(volume + folder)
                info = directory.lstat()
                if (not stat.S_ISDIR(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    forward(event="invalid_directory")
                    return 1
                matcher = ExportMatcher(directory, data_dir)
                watch(directory, forward, recursive=True, should_stop=changed, matcher=matcher)
            else:
                watch(volume, forward, recursive=True, should_stop=changed)
        except ApiError as error:
            report(event="observation_failed", code=error.code)
            return 1
        except sqlite3.Error:
            forward(event="export_index_unavailable")
            return 1
        except OSError as error:
            code = getattr(error, "winerror", None)
            forward(event="notification_gap" if code == ERROR_NOTIFY_ENUM_DIR else "watch_failed", code=code)
            time.sleep(2)
        else:
            forward(event="watch_stopped")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drive", help="Removable drive letter, e.g. F:")
    parser.add_argument("--match-exports", type=_folder, metavar="FOLDER",
                        help="Match exports only under this existing top-level folder on the first volume.")
    parser.add_argument("--record-matches", action="store_true",
                        help="Save matches in the local backend with VWT_TERMINAL_TOKEN.")
    args = parser.parse_args(argv)
    if args.record_matches and not args.match_exports:
        parser.error("--record-matches requires --match-exports")
    if sys.platform != "win32" or not re.fullmatch("[A-Za-z]:", args.drive):
        parser.error("Select a Windows drive letter, e.g. F:")
    drive = args.drive.upper()
    emit(event="monitoring", drive=drive)
    try:
        return follow(drive, match_exports=args.match_exports, record_matches=args.record_matches)
    except KeyboardInterrupt:
        emit(event="stopped", drive=drive)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
