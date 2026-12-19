"""Read-only snapshot for planning a Windows removable-disk isolation test."""

import ctypes
import json
import sys


VERSION = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
STORAGE = r"SOFTWARE\Policies\Microsoft\Windows\RemovableStorageDevices"
DISKS = STORAGE + r"\{53f5630d-b6bf-11d0-94f2-00a0c91efb8b}"


def _read(reg, hive, path, name, kind):
    try:
        with reg.OpenKey(hive, path, 0, reg.KEY_QUERY_VALUE | reg.KEY_WOW64_64KEY) as key:
            value, actual = reg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None
    except OSError:
        return "unknown"
    return value if actual == kind else "unknown"


def _policies(reg, hive):
    def state(path, name):
        value = _read(reg, hive, path, name, reg.REG_DWORD)
        return {None: "not_configured", 0: "disabled", 1: "enabled"}.get(value, "unknown")

    return {"deny_all": state(STORAGE, "Deny_All"), "deny_disk_write": state(DISKS, "Deny_Write")}


def _assessment(edition, machine, user):
    if "enabled" in machine.values():
        return "machine_policy_may_block_service"
    if "unknown" in (*machine.values(), *user.values()):
        return "policy_unknown"
    if edition.startswith("Core"):
        return "home_policy_support_unconfirmed"
    if "enabled" not in user.values():
        return "no_user_restriction_detected"
    return "requires_two_identity_test"


def removable_drives():
    kernel = ctypes.windll.kernel32
    mask = kernel.GetLogicalDrives()
    if not mask:
        return None
    drives = []
    for i, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
        if mask & (1 << i):
            kind = kernel.GetDriveTypeW(letter + ":\\")
            if kind in (0, 1):
                return None
            if kind == 2:
                drives.append(letter + ":")
    return drives


def snapshot():
    if sys.platform != "win32":
        return {"platform": sys.platform, "assessment": "unsupported_platform", "isolation_verified": False}

    import winreg as reg

    def version(field):
        return _read(reg, reg.HKEY_LOCAL_MACHINE, VERSION, field, reg.REG_SZ) or "unknown"

    build = version("CurrentBuildNumber")
    edition = version("EditionID")
    family = "unknown"
    if version("InstallationType") == "Client" and build.isdecimal() and int(build) >= 10240:
        family = "Windows 11" if int(build) >= 22000 else "Windows 10"
    machine = _policies(reg, reg.HKEY_LOCAL_MACHINE)
    user = _policies(reg, reg.HKEY_CURRENT_USER)
    return {
        "platform": family, "build": build, "release": version("DisplayVersion"), "edition": edition,
        "process_admin": bool(ctypes.windll.shell32.IsUserAnAdmin()),
        "removable_drives": removable_drives(), "machine": machine, "current_user": user,
        "assessment": _assessment(edition, machine, user), "isolation_verified": False,
    }


if __name__ == "__main__":
    print(json.dumps(snapshot(), indent=2))
