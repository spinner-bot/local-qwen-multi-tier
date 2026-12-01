"""Local management commands."""
import argparse

from .accounts import Accounts


def main():
    parser = argparse.ArgumentParser(description="本地 Qwen 管理系统")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [("issue", "创建用户并签发令牌"), ("rotate", "换发令牌"),
                            ("revoke", "撤销访问权限")]:
        commands.add_parser(name, help=help_text).add_argument("user")
    args = parser.parse_args()
    accounts = Accounts()
    try:
        if args.command == "revoke":
            if not accounts.revoke(args.user):
                parser.exit(1, "用户没有有效令牌\n")
        else:
            print(accounts.issue(args.user, rotate=args.command == "rotate"))
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
