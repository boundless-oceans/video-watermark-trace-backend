"""Offline Windows HCNetSDK preflight. No login or network address required."""

import argparse
import ctypes
import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path


# Only check availability here. Device calls require the matching vendor headers.
DEVICE_EXPORTS = (
    "NET_DVR_Login_V40", "NET_DVR_Logout", "NET_DVR_GetDVRConfig",
    "NET_DVR_FindFile_V40", "NET_DVR_FindNextFile_V40", "NET_DVR_FindClose_V30",
    "NET_DVR_GetFileByTime_V40", "NET_DVR_PlayBackControl_V40",
    "NET_DVR_GetDownloadPos", "NET_DVR_StopGetFile",
)


def inspect_sdk(lib):
    for name, result in (("NET_DVR_Init", ctypes.c_int32), ("NET_DVR_Cleanup", ctypes.c_int32),
                         ("NET_DVR_GetLastError", ctypes.c_uint32), ("NET_DVR_GetSDKBuildVersion", ctypes.c_uint32)):
        fn = getattr(lib, name, None)
        if fn is None:
            return {"status": "missing_export", "symbol": name}
        fn.argtypes = []
        fn.restype = result

    if not lib.NET_DVR_Init():
        return {"status": "init_failed", "sdk_error": lib.NET_DVR_GetLastError()}
    try:
        version = lib.NET_DVR_GetSDKBuildVersion()
        missing = [name for name in DEVICE_EXPORTS if not hasattr(lib, name)]
    finally:
        cleaned = lib.NET_DVR_Cleanup()
    if not cleaned:
        return {"status": "cleanup_failed", "sdk_error": lib.NET_DVR_GetLastError()}
    if not version:
        return {"status": "version_unavailable"}
    return {"status": "missing_device_exports" if missing else "sdk_ready",
            "sdk_build_raw": f"0x{version:08x}", "missing": missing}


def _child(dll):
    # Keep native code and SDK output out of the API, Worker and CLI processes.
    try:
        with os.add_dll_directory(str(dll.parent)):
            return inspect_sdk(ctypes.WinDLL(str(dll)))
    except OSError as exc:
        return {"status": "load_failed", "winerror": getattr(exc, "winerror", None)}


def _dll_machine(path):
    # Read just the DOS pointer and PE signature/machine before loading native code.
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            return None
        offset = int.from_bytes(header[60:], "little")
        if offset < 64:
            return None
        stream.seek(offset)
        prefix = stream.read(6)
    if len(prefix) != 6 or prefix[:4] != b"PE\0\0":
        return None
    return {0x14C: "win32", 0x8664: "win-amd64", 0xAA64: "win-arm64"}.get(
        int.from_bytes(prefix[4:], "little"), "unknown"
    )


def probe(directory, timeout):
    if directory is None:
        return {"status": "not_configured"}
    if sys.platform != "win32":
        return {"status": "unsupported_platform"}
    if not directory.is_absolute() or directory.drive.startswith("\\\\"):
        return {"status": "invalid_directory"}
    try:
        dll = directory / "HCNetSDK.dll"
        platform = sysconfig.get_platform()
        for library in (dll, directory / "HCCore.dll"):
            if not library.is_file():
                return {"status": "dll_not_found", "library": library.name}
            if library.resolve(strict=True) != library:
                return {"status": "invalid_directory"}
            machine = _dll_machine(library)
            if machine is None:
                return {"status": "invalid_dll_header", "library": library.name}
            if machine != platform:
                return {"status": "architecture_mismatch", "library": library.name,
                        "python_platform": platform, "dll_platform": machine}
        process = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), "--child", str(dll)],
            cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={k: v for k, v in os.environ.items() if not k.upper().startswith("VWT_")},
            timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    except (OSError, RuntimeError):
        return {"status": "probe_failed"}
    if process.returncode:
        return {"status": "probe_failed"}
    for line in reversed(process.stdout.splitlines()):
        if line.startswith(b"VWT_SDK_RESULT="):
            try:
                result = json.loads(line.split(b"=", 1)[1])
                if isinstance(result, dict) and isinstance(result.get("status"), str):
                    return result
            except ValueError:
                pass
            break
    return {"status": "probe_failed"}


def main(argv=None):
    from .config import load_settings

    parser = argparse.ArgumentParser(description="离线检查 Windows 海康设备网络 SDK，不登录设备。")
    parser.add_argument("--sdk-dir", type=Path, help="包含官方 HCNetSDK.dll 的可信目录绝对路径")
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
    except ValueError:
        result = {"status": "invalid_config"}
    else:
        result = probe(args.sdk_dir or settings.hcnet_sdk_dir, settings.probe_timeout_seconds)
    print(json.dumps({**result, "python_bits": ctypes.sizeof(ctypes.c_void_p) * 8, "device_verified": False}))
    return 0 if result["status"] == "sdk_ready" else 1


if __name__ == "__main__":
    if __package__ is None and len(sys.argv) == 3 and sys.argv[1] == "--child":
        print("\nVWT_SDK_RESULT=" + json.dumps(_child(Path(sys.argv[2]))), flush=True)
    else:
        raise SystemExit(main())
