"""VideoFlow CLI - Video auto editing and publishing system."""

import argparse
import sys

from . import trimmer
from .publish import web as publish_web
from .manage import web as manage_web


def main():
    parser = argparse.ArgumentParser(
        description="VideoFlow - Video auto editing and publishing system.",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # trim subcommand
    trim_parser = subparsers.add_parser(
        "trim",
        help="Detect and remove frozen/black/white/low-motion frames, then split into segments",
    )
    trimmer._build_parser(trim_parser)

    # publish subcommand
    publish_parser = subparsers.add_parser(
        "publish",
        help="Publish videos to platforms (Bilibili, etc.)",
    )
    publish_subparsers = publish_parser.add_subparsers(dest="publish_command", help="Publish subcommands")

    # publish web (B站 Web UI)
    web_parser = publish_subparsers.add_parser(
        "web",
        help="Start web UI for Bilibili video upload",
    )
    web_parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    web_parser.add_argument("--port", type=int, default=5000, help="Bind port (default: 5000)")
    web_parser.add_argument("--debug", action="store_true", default=True, help="Enable debug mode")

    # download subcommand (redirects to manage web on port 5001)
    download_parser = subparsers.add_parser(
        "download",
        help="Bilibili video download (integrated in management UI on port 5001)",
    )
    download_parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    download_parser.add_argument("--port", type=int, default=5001, help="Bind port (default: 5001)")
    download_parser.add_argument("--debug", action="store_true", default=True, help="Enable debug mode")

    # manage subcommand
    manage_parser = subparsers.add_parser(
        "manage",
        help="Video management system (scan, clip, publish workflow)",
    )
    manage_subparsers = manage_parser.add_subparsers(dest="manage_command", help="Manage subcommands")

    manage_web_parser = manage_subparsers.add_parser(
        "web",
        help="Start web management UI",
    )
    manage_web_parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    manage_web_parser.add_argument("--port", type=int, default=5001, help="Bind port (default: 5001)")
    # 默认关闭 debug，避免 Flask 重载器在系统启动时创建父子两个服务进程，
    # 进而重复启动刷播队列。需要调试时显式传 --debug。
    manage_web_parser.add_argument("--debug", action="store_true", default=False, help="Enable debug mode")

    if len(sys.argv) == 1:
        parser.print_help()
        sys.exit(1)

    args = parser.parse_args()

    if args.command == "trim":
        trimmer._execute(args)
    elif args.command == "publish":
        if args.publish_command == "web":
            publish_web.run(host=args.host, port=args.port, debug=args.debug)
        else:
            publish_parser.print_help()
    elif args.command == "download":
        print("📥 下载功能已整合到管理后台 (端口 5001)")
        print(f"   访问 http://{args.host}:{args.port}/download")
        manage_web.run(host=args.host, port=args.port, debug=args.debug)
    elif args.command == "manage":
        if args.manage_command == "web":
            manage_web.run(host=args.host, port=args.port, debug=args.debug)
        else:
            manage_parser.print_help()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
