"""在后端主机登记外发、生成和取出加密包。"""

import argparse
import getpass
import json
import os
import sqlite3
import sys
import warnings
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory

from .accounts import authenticate_token
from .config import load_settings
from .errors import ApiError
from .package_issuance import (
    bind_package_viewer, check_package_view, initialize_package_issues, open_package,
    register_package_issue, revoke_package, seal_package,
)
from .storage import publish_new_file


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error("参数无效，请使用 --help 查看用法。")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    register = commands.add_parser("register", help="为已核验的导出成品登记接收单位")
    register.add_argument("artifact_id")
    register.add_argument("--recipient", required=True)
    register.add_argument("--purpose", required=True)
    register.add_argument("--expires-at", required=True, help="带时区的 ISO 8601 截止时间")
    seal = commands.add_parser("seal", help="根据外发登记生成密码加密包")
    seal.add_argument("package_id")
    online = commands.add_parser("seal-online", help="用封包密码和服务端密钥生成外发包")
    online.add_argument("package_id")
    copy = commands.add_parser("copy", help="将有效期内的加密包复制到新文件")
    copy.add_argument("package_id")
    copy.add_argument("output", type=Path)
    revoke = commands.add_parser("revoke", help="撤销外发登记，停止封包和取包")
    revoke.add_argument("package_id")
    bind = commands.add_parser("bind-viewer", help="绑定有权查看外发包的个人账号")
    bind.add_argument("package_id")
    bind.add_argument("account_id")
    check = commands.add_parser("check-view", help="核对当前个人账号的查看资格")
    check.add_argument("package_id")
    return parser


def _prompt(label: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(label)


def _require_exporter(data_dir: Path, token: str) -> str:
    account = authenticate_token(data_dir, token)
    if account is None or "watermark:embed" not in account.permissions:
        raise ApiError(403, "package_forbidden", "个人凭证无效或账号没有导出权限。")
    return account.account_id


def copy_package(
    data_dir: Path, owner: str, package_id: str, output: Path, *, now: datetime | None = None,
) -> int:
    if os.path.lexists(output):
        raise FileExistsError(output)
    stream, size = open_package(data_dir, owner=owner, package_id=package_id, now=now)
    with stream, TemporaryDirectory(prefix=".vwt-package-", dir=output.parent) as directory:
        staged = Path(directory) / "package"
        with staged.open("wb") as target:
            copyfileobj(stream, target, 1024 * 1024)
            if target.tell() != size:
                raise OSError("Package size changed during copying.")
        publish_new_file(staged, output)
    return size


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = load_settings()
        data_dir = settings.data_dir
        if settings.auth_mode != "local" or not (data_dir / "assets.sqlite3").is_file():
            raise ApiError(403, "local_account_required", "请使用已初始化个人账号的 local 配置。")
        token = _prompt("个人凭证: ")
        if args.command == "check-view":
            account = authenticate_token(data_dir, token)
            if account is None:
                raise ApiError(403, "package_forbidden", "个人凭证无效。")
            initialize_package_issues(data_dir)
            expires_at = check_package_view(data_dir, viewer=account.account_id, package_id=args.package_id)
            print(json.dumps({"package_id": args.package_id, "eligible": True, "expires_at": expires_at}))
            return 0
        owner = _require_exporter(data_dir, token)
        initialize_package_issues(data_dir)
        if args.command == "copy":
            size = copy_package(data_dir, owner, args.package_id, args.output)
            print(json.dumps({"package_id": args.package_id, "size_bytes": size}))
            return 0
        if args.command == "register":
            expires_at = datetime.fromisoformat(args.expires_at.replace("Z", "+00:00"))
            issue = register_package_issue(data_dir, owner=owner, artifact_id=args.artifact_id,
                                           recipient=args.recipient, purpose=args.purpose, expires_at=expires_at)
        elif args.command == "revoke":
            issue = revoke_package(data_dir, owner=owner, package_id=args.package_id)
        elif args.command == "bind-viewer":
            issue = bind_package_viewer(data_dir, owner=owner, package_id=args.package_id, viewer=args.account_id)
        else:
            server_key = None
            if args.command == "seal-online":
                configured = os.environ.get("VWT_PACKAGE_SERVER_KEY", "")
                if len(configured) != 64:
                    raise ApiError(503, "package_server_key_unavailable", "请配置 32 字节十六进制服务端密钥。")
                try:
                    server_key = bytes.fromhex(configured)
                    if len(server_key) != 32:
                        raise ValueError
                except ValueError:
                    raise ApiError(503, "package_server_key_unavailable", "服务端密钥格式无效。") from None
            password = _prompt("封包密码: ")
            if password != _prompt("确认封包密码: "):
                raise ApiError(422, "password_mismatch", "两次输入的封包密码不一致。")
            owner = _require_exporter(data_dir, token)
            issue = seal_package(data_dir, owner=owner, package_id=args.package_id,
                                 password=password.encode("utf-8"), server_key=server_key)
    except ApiError as error:
        print(f"vwt-package: {error}", file=sys.stderr)
        return 1
    except ImportError:
        print("vwt-package: 缺少封包依赖，请安装 cryptography>=44。", file=sys.stderr)
        return 1
    except (ValueError, OSError, sqlite3.Error, EOFError, getpass.GetPassWarning):
        print("vwt-package: 无法完成操作，请检查输入、配置、数据库和文件权限。", file=sys.stderr)
        return 1
    result = asdict(issue)
    del result["filename"]
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
