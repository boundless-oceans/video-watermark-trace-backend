"""Compare Windows primary-token users in a parent/child experiment."""

import argparse
import ctypes as c
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Snapshot:
    pid: int
    created: int
    sid: bytes = field(repr=False)


def _read(pid: int) -> Snapshot:
    if sys.platform != "win32" or not 0 < pid < 2**32:
        raise OSError("Invalid Windows process")
    kernel = c.WinDLL("kernel32", use_last_error=True)
    security = c.WinDLL("advapi32", use_last_error=True)
    handle, word = c.c_void_p, c.c_uint32
    stamp = c.c_uint64
    for fn, result, args in (
        (kernel.OpenProcess, handle, [word, c.c_int, word]),
        (kernel.GetProcessTimes, c.c_int, [handle] + [c.POINTER(stamp)] * 4),
        (kernel.WaitForSingleObject, word, [handle, word]),
        (kernel.CloseHandle, c.c_int, [handle]),
        (security.OpenProcessToken, c.c_int, [handle, word, c.POINTER(handle)]),
        (security.GetTokenInformation, c.c_int, [handle, word, handle, word, c.POINTER(word)]),
        (security.GetLengthSid, word, [handle]),
    ):
        fn.restype, fn.argtypes = result, args

    process = kernel.OpenProcess(0x1000 | 0x100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    if not process:
        raise c.WinError(c.get_last_error())
    try:
        times = [stamp() for _ in range(4)]
        if not kernel.GetProcessTimes(process, *(c.byref(t) for t in times)):
            raise c.WinError(c.get_last_error())
        token = handle()
        if not security.OpenProcessToken(process, 0x0008, c.byref(token)):  # TOKEN_QUERY
            raise c.WinError(c.get_last_error())
        try:
            length = word()
            query = security.GetTokenInformation
            if query(token, 1, None, 0, c.byref(length)) or c.get_last_error() != 122:
                raise c.WinError(c.get_last_error())
            data = c.create_string_buffer(length.value)
            if not query(token, 1, data, length, c.byref(length)):  # TokenUser
                raise c.WinError(c.get_last_error())
            # TOKEN_USER begins with SID_AND_ATTRIBUTES, whose first member is PSID.
            address = handle.from_buffer(data).value
            sid = c.string_at(address, security.GetLengthSid(address))
            if not sid or kernel.WaitForSingleObject(process, 0) != 258:  # WAIT_TIMEOUT
                raise OSError("No live process identity")
            return Snapshot(pid, times[0].value, sid)
        finally:
            kernel.CloseHandle(token)
    finally:
        kernel.CloseHandle(process)


def recheck(previous: Snapshot) -> str:
    try:
        current = _read(previous.pid)
    except OSError:
        return "unavailable"
    if current.created != previous.created:
        return "instance_changed"
    return "consistent" if current.sid == previous.sid else "account_changed"


def self_test():
    parent = _read(os.getpid())
    with subprocess.Popen([sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.buffer.read(1)"],
                          stdin=subprocess.PIPE) as child:
        try:
            first = _read(child.pid)
            live = recheck(first)
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                raise
        return {"same_account": parent.sid == first.sid, "live_check": live,
                "after_exit": recheck(first), "attribution_verified": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", required=True)
    parser.parse_args()
    if sys.platform != "win32":
        parser.error("Windows required")
    try:
        result = self_test()
    except (OSError, subprocess.TimeoutExpired):
        print(json.dumps({"status": "unavailable", "attribution_verified": False}))
        return 1
    print(json.dumps(result))
    return int(not result["same_account"] or result["live_check"] != "consistent"
               or result["after_exit"] != "unavailable")


if __name__ == "__main__":
    raise SystemExit(main())
