"""通过本机命令管理个人账号和访问凭证。"""

import argparse
import getpass
import json
import sqlite3
import sys
from datetime import datetime

from . import accounts
from .config import load_settings


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unknown arguments, which may contain a pasted token.
        super().error("参数无效，请使用 --help 查看用法。")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="创建账号")
    create.add_argument("--name", required=True, help="显示名称")
    create.add_argument("--roles", required=True, nargs="+", choices=("exporter", "investigator"))
    commands.add_parser("list", help="查询全部账号，不显示凭证")
    roles = commands.add_parser("set-roles", help="替换账号的角色")
    roles.add_argument("account_id")
    roles.add_argument("--roles", required=True, nargs="+", choices=("exporter", "investigator"))
    for command, description in (("disable", "停用账号"), ("enable", "启用账号"),
                                 ("issue-token", "按配置有效期签发凭证，明文仅显示一次"),
                                 ("list-tokens", "查询账号的凭证状态，不显示明文或摘要")):
        child = commands.add_parser(command, help=description)
        child.add_argument("account_id")
    revoke = commands.add_parser("revoke-token", help="撤销指定凭证")
    revoke.add_argument("credential_id")
    return parser


def _account_result(person: accounts.LocalAccount) -> dict:
    return {"account_id": person.account_id, "display_name": person.display_name,
            "roles": person.roles, "permissions": person.permissions, "enabled": person.enabled}


def _timestamp(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = load_settings()
        data_dir = settings.data_dir
        # Only creation initializes a store. Queries and failed target lookups must
        # not silently create a database at a mistaken configuration path.
        if args.command == "create":
            accounts.initialize_accounts(data_dir)
        elif not (data_dir / "assets.sqlite3").is_file():
            raise ValueError("Account store not initialized.")

        if args.command == "list":
            result = {"accounts": [_account_result(person) for person in accounts.list_accounts(data_dir)]}
        elif args.command == "list-tokens":
            result = {"credentials": [
                {"credential_id": item.credential_id, "account_id": item.account_id,
                 "created_at": _timestamp(item.created_at), "expires_at": _timestamp(item.expires_at),
                 "revoked_at": _timestamp(item.revoked_at), "status": item.status}
                for item in accounts.list_tokens(data_dir, args.account_id)
            ]}
        else:
            actor = getpass.getuser()
            if args.command == "create":
                result = _account_result(accounts.create_account(data_dir, args.name, args.roles, actor=actor))
            elif args.command == "set-roles":
                result = _account_result(accounts.set_account_roles(data_dir, args.account_id, args.roles, actor=actor))
            elif args.command in ("enable", "disable"):
                result = _account_result(accounts.set_account_enabled(data_dir, args.account_id,
                                                                      args.command == "enable", actor=actor))
            elif args.command == "issue-token":
                issued = accounts.issue_token(data_dir, args.account_id, ttl_hours=settings.auth_token_ttl_hours,
                                               actor=actor)
                result = {"credential_id": issued.credential_id, "account_id": issued.account_id,
                          "created_at": _timestamp(issued.created_at), "expires_at": _timestamp(issued.expires_at),
                          "token": issued.token}
            else:  # argparse constrains the remaining command to revoke-token.
                accounts.revoke_token(data_dir, args.credential_id, actor=actor)
                result = {"credential_id": args.credential_id, "revoked": True}
        print(json.dumps(result, ensure_ascii=False))
        if args.command == "issue-token":
            print("凭证明文仅显示一次，请妥善保存；列表不提供明文找回。", file=sys.stderr)
    except ValueError:
        print("vwt-accounts: 参数或配置无效，或目标账号/凭证不可用，请检查配置和输入。", file=sys.stderr)
        return 1
    except sqlite3.Error:
        print("vwt-accounts: 数据库操作失败，请检查数据目录、账号初始化和数据库状态。", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, KeyError):
        print("vwt-accounts: 无法访问配置、数据、系统用户名或命令输出，请检查本机环境。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
