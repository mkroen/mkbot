"""mkbot 本地实例的命令行入口。"""

import argparse
import asyncio
import json
import os
import secrets
from pathlib import Path

import uvicorn

from mkbot.api.app import create_app
from mkbot.domain.errors import MkbotError
from mkbot.runtime.kernel import Kernel
from mkbot.storage.backups import BackupStore


def admin_token(data_dir: Path) -> str:
    if value := os.environ.get("MKBOT_ADMIN_TOKEN"):
        if len(value) < 16:
            raise ValueError("MKBOT_ADMIN_TOKEN 至少需要 16 个字符")
        return value
    path = data_dir / "admin-token"
    data_dir.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(secrets.token_urlsafe(32))
    value = path.read_text(encoding="utf-8").strip()
    if len(value) < 16:
        raise ValueError("管理令牌文件无效，请检查实例目录")
    return value


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mkbot", description="自主角色运行框架")
    parser.add_argument("--data-dir", type=Path, default=Path(".data"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="初始化本地实例及管理令牌")

    backup = commands.add_parser("backup", help="保存当前实例完整快照")
    backup.add_argument("archive", type=Path, help="独立于实例目录的备份目录")
    status = commands.add_parser("backup-status", help="查看当前快照状态")
    status.add_argument("archive", type=Path)
    verify = commands.add_parser("backup-verify", help="校验快照数据库与附件完整性")
    verify.add_argument("archive", type=Path)
    verify.add_argument("--point", help="核对指定快照 SHA-256")
    restore = commands.add_parser("restore", help="从快照还原到一个暂停的新实例目录")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--to", type=Path, required=True, help="尚未创建的目标目录")
    restore.add_argument("--point", help="使用指定快照还原，省略时先保存当前实例快照")

    replay = commands.add_parser("memory-replay", help="在隔离临时实例回放记忆不变量场景")
    replay.add_argument("--suite", type=Path, help="自定义 JSON 回放文件，默认使用内置场景")
    replay.add_argument("--output", type=Path, help="将报告保存为 UTF-8 JSON")

    commands.add_parser("plugins", help="列出当前实例的插件、消息渠道和 MCP 服务器")

    serve = commands.add_parser("serve", help="启动服务与内置私聊工作台")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8096)
    args = parser.parse_args(argv)

    if args.command in ("backup", "backup-status", "backup-verify", "restore"):
        store = BackupStore(args.archive)
        try:
            if args.command == "backup":
                result = store.capture(args.data_dir)
            elif args.command == "backup-status":
                result = store.status()
            elif args.command == "backup-verify":
                result = store.verify(args.point)
            else:
                result = store.restore(
                    args.to, source=None if args.point else args.data_dir, expected=args.point
                )
        except (MkbotError, ValueError, OSError) as exc:
            parser.exit(1, f"{exc}\n")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.command == "memory-replay":
        from mkbot.memory.replay import DEFAULT_SUITE, load_suite, run_suite

        try:
            if args.output and args.output.resolve() == (args.suite or DEFAULT_SUITE).resolve():
                parser.error("报告路径不能覆盖回放场景文件")
            report = asyncio.run(run_suite(load_suite(args.suite)))
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(text + "\n", encoding="utf-8")
            print(
                f"记忆回放 {report['passed']}/{report['cases']} 通过。"
                f"报告保存在 {args.output.resolve()}"
            )
        else:
            print(text)
        if report["failed"] or report.get("incomplete"):
            raise SystemExit(1)
        return

    data_dir = args.data_dir.resolve()
    token = admin_token(data_dir)
    if args.command == "init":
        instance = Kernel(data_dir)
        instance.close()
        print(f"mkbot 实例已初始化：{data_dir}")
        if os.environ.get("MKBOT_ADMIN_TOKEN"):
            print("已使用环境变量 MKBOT_ADMIN_TOKEN。")
        else:
            print(f"管理令牌已保存到 {data_dir / 'admin-token'}。")
        return

    if args.command == "plugins":
        instance = Kernel(data_dir)
        try:
            report = {
                "plugins": [
                    {
                        "id": p["id"],
                        "name": p["name"],
                        "version": p["version"],
                        "status": p["status"],
                        "source": p["source"],
                        "tools": p["tools"],
                    }
                    for p in instance.plugins.catalog()
                ],
                "channels": instance.channels.inventory(),
                "mcp_servers": instance.mcp.servers(),
            }
        finally:
            instance.close()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    app = create_app(data_dir, token)
    uvicorn.run(app, host=args.host, port=args.port)
