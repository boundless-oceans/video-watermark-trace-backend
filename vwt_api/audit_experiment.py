"""Prepare a bounded Windows removable-storage success audit experiment."""

import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .audit_preflight import SUBCATEGORIES, snapshot
from .audit_reader import read_candidates, test_path


CATEGORY = str(SUBCATEGORIES["removable_storage"])
DURATION = 60


class ExperimentError(Exception):
    pass


def _current(*, require_log=False):
    result = snapshot()
    policy = result.get("removable_storage", {})
    if policy.get("status") != "queried" or not all(
        type(policy.get(key)) is bool for key in ("success", "failure")
    ):
        raise ExperimentError("Cannot read removable storage audit policy.")
    if require_log and result.get("security_query", {}).get("status") != "opened":
        raise ExperimentError("Cannot open the Security log query.")
    return policy


def _set_success(enabled):
    directory = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(directory, len(directory))
    if not 0 < size < len(directory):
        raise ExperimentError("Cannot locate the Windows system directory.")
    subprocess.run([str(Path(directory.value) / "auditpol.exe"), "/set",
                    "/subcategory:{" + CATEGORY + "}", "/success:" + ("enable" if enabled else "disable")],
                   check=True, timeout=10, capture_output=True)


def _save(journal, before):
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("x", encoding="utf-8") as output:
        json.dump({"version": 1, "category": CATEGORY, "host": socket.gethostname(),
                   "started_at": datetime.now(timezone.utc).isoformat(), "before": before}, output)
        output.flush()
        os.fsync(output.fileno())


def _load(journal):
    with journal.open(encoding="utf-8") as source:
        data = json.loads(source.read(4097))
    if isinstance(data, dict) and data.get("version") == 1 and data.get("category") == CATEGORY \
            and data.get("host") == socket.gethostname() and data.get("started_at"):
        before = data.get("before")
        if (isinstance(before, dict) and before.get("status") == "queried"
                and before.get("success") is False and type(before.get("failure")) is bool):
            return before
    raise ExperimentError("Invalid recovery record or different host.")


def restore(journal):
    before = _load(journal)
    current = _current()
    if current != before:
        if current != dict(before, success=True):
            raise ExperimentError("Unexpected policy change. Keeping recovery record for review.")
        _set_success(False)
        if _current() != before:
            raise ExperimentError("Restore verification failed. Recovery record retained.")
    journal.unlink()
    print('{"status":"original_policy_verified"}', flush=True)


def run(journal, read_target=None):
    if read_target is not None:
        test_path(read_target)
    if journal.exists():
        raise ExperimentError("Unresolved recovery record. Check before starting another experiment.")
    before = _current(require_log=True)
    if before["success"]:
        print('{"status":"already_enabled_no_change"}')
        return
    _save(journal, before)
    # Never roll back an external change detected before our first write.
    try:
        unchanged = _current(require_log=True) == before
    except BaseException:
        journal.unlink()
        raise
    if not unchanged:
        journal.unlink()
        raise ExperimentError("Policy changed before start. No change made.")
    try:
        _set_success(True)
        if _current() != dict(before, success=True):
            raise ExperimentError("Could not verify temporary success auditing.")
        start = datetime.now(timezone.utc)
        print(json.dumps({"status": "active", "seconds": DURATION}), flush=True)
        time.sleep(DURATION)
    finally:
        restore(journal)
    if read_target is not None:
        try:
            events, truncated = read_candidates(read_target, start, start + timedelta(seconds=DURATION))
        except (OSError, ValueError, AttributeError) as error:
            print(json.dumps({"status": "query_failed", "winerror": getattr(error, "winerror", None)}),
                  file=sys.stderr)
            return 1
        print(json.dumps({"status": "query_complete", "truncated": truncated,
                          "candidates": [event.summary() for event in events]}))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "restore"), nargs="?", default="prepare")
    parser.add_argument("--confirm-policy-change", action="store_true")
    parser.add_argument("--read-target", type=test_path, help="Query one exact test MP4 after recovery")
    args = parser.parse_args(argv)
    if args.read_target and args.action != "run":
        parser.error("--read-target requires run")
    if sys.platform != "win32":
        parser.error("Windows required")
    if args.action != "prepare" and not args.confirm_policy_change:
        parser.error("Explicit --confirm-policy-change required")
    local = os.environ.get("LOCALAPPDATA")
    if not local or not Path(local).is_absolute():
        parser.error("Local profile directory unavailable")
    journal = Path(local) / "video-watermark-trace" / "audit-pending.json"
    try:
        if args.action == "prepare":
            print(json.dumps({"scope": "system_removable_storage", "seconds": DURATION,
                              "pending_recovery": journal.exists(), "preflight": snapshot()}, indent=2))
        elif args.action == "run":
            return run(journal, args.read_target) or 0
        else:
            restore(journal)
    except KeyboardInterrupt:
        return 130
    except (ExperimentError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, ExperimentError) else type(exc).__name__,
                          "check_recovery_record": True}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
