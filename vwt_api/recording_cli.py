"""在后端主机登记历史录像并管理个人账号授权。"""

import argparse
import getpass
import json
import sqlite3
import sys
from datetime import datetime

from .config import load_settings
from .playback import set_playback_access
from .recordings import initialize_recordings, register_recording, set_recording_access


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    register = commands.add_parser("register", help="登记原片目录内的相对路径")
    register.add_argument("relative_path")
    register.add_argument("--camera", required=True)
    register.add_argument("--start", required=True, help="带时区的 ISO 8601 录像起始时间")
    register.add_argument("--end", required=True, help="带时区的 ISO 8601 录像结束时间")
    for command, description in (
        ("grant", "授予录像导出权"),
        ("revoke", "撤销录像导出权"),
        ("grant-playback", "授予录像调阅权"),
        ("revoke-playback", "撤销录像调阅权"),
    ):
        entry = commands.add_parser(command, help=description)
        entry.add_argument("recording_id")
        entry.add_argument("account_id")
    return parser


def _timestamp(text: str) -> datetime:
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = load_settings()
        if args.command == "register":
            if settings.recordings_root is None:
                print("请先在后端配置设置 recordings_root。", file=sys.stderr)
                return 1
            starts_at, ends_at = _timestamp(args.start), _timestamp(args.end)
            initialize_recordings(settings.data_dir)
            recording = register_recording(settings.data_dir, settings.recordings_root, args.relative_path,
                                           args.camera, starts_at, ends_at)
            result = {"recording_id": recording.recording_id, "camera_id": recording.camera_id,
                      "starts_at": recording.starts_at.isoformat().replace("+00:00", "Z"),
                      "ends_at": recording.ends_at.isoformat().replace("+00:00", "Z")}
        else:
            if not (settings.data_dir / "assets.sqlite3").is_file():
                print("请确认数据目录并先登记录像。", file=sys.stderr)
                return 1
            allowed = args.command in ("grant", "grant-playback")
            if args.command in ("grant-playback", "revoke-playback"):
                initialize_recordings(settings.data_dir)
                set_playback_access(settings.data_dir, args.recording_id, args.account_id, allowed=allowed,
                                    actor=getpass.getuser())
            else:
                set_recording_access(settings.data_dir, args.recording_id, args.account_id, allowed=allowed)
            result = {"recording_id": args.recording_id, "account_id": args.account_id, "allowed": allowed}
    except ValueError:
        print("配置、录像路径、时段或目标编号无效。", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, RuntimeError, OverflowError):
        print("无法操作录像目录，请检查数据目录、初始化状态和访问权限。", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
