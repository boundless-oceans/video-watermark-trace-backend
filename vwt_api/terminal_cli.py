"""Administer local terminal write-audit credentials."""

import argparse
import json
import sqlite3
import sys

from . import terminal_audit
from .config import load_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    register = commands.add_parser("register")
    register.add_argument("account_id")
    register.add_argument("--source", choices=("terminal", "simulation"), default="terminal")
    commands.add_parser("issue-token").add_argument("terminal_id")
    commands.add_parser("revoke-token").add_argument("credential_id")
    commands.add_parser("disable").add_argument("terminal_id")
    for name in ("allow-volume", "revoke-volume"):
        volume = commands.add_parser(name)
        volume.add_argument("terminal_id")
        volume.add_argument("fingerprint")
    commands.add_parser("list-volumes").add_argument("terminal_id")
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
        data_dir = settings.data_dir
        if settings.auth_mode != "local" or not (data_dir / "assets.sqlite3").is_file():
            raise ValueError("Initialize the local account store first.")
        terminal_audit.initialize_terminal_audit(data_dir)
        if args.command == "register":
            result = {"terminal_id": terminal_audit.register_terminal(data_dir, args.account_id, args.source)}
        elif args.command == "list-volumes":
            result = {"terminal_id": args.terminal_id, "items": terminal_audit.list_volumes(data_dir, args.terminal_id)}
        elif args.command in ("allow-volume", "revoke-volume"):
            allowed = args.command == "allow-volume"
            terminal_audit.set_volume_allowed(data_dir, args.terminal_id, args.fingerprint, allowed=allowed)
            result = {"terminal_id": args.terminal_id, "fingerprint": args.fingerprint, "allowed": allowed}
        elif args.command == "issue-token":
            result = terminal_audit.issue_credential(data_dir, args.terminal_id, settings.auth_token_ttl_hours)
        elif args.command == "revoke-token":
            terminal_audit.revoke_credential(data_dir, args.credential_id)
            result = {"credential_id": args.credential_id, "revoked": True}
        else:
            terminal_audit.disable_terminal(data_dir, args.terminal_id)
            result = {"terminal_id": args.terminal_id, "disabled": True}
        print(json.dumps(result))
    except (OSError, OverflowError, ValueError, sqlite3.Error):
        print("终端配置或数据库操作失败，请检查终端、账号与本地配置。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
