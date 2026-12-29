"""命令行入口。

用法（在仓库根目录）：

    python -m deploy.migrate backup
    python -m deploy.migrate inspect migrations/xxx.tar.gz
    python -m deploy.migrate restore migrations/xxx.tar.gz --yes
    python -m deploy.migrate push pi@192.168.1.20 --apply
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 允许 ``python deploy/migrate/__main__.py`` 直接运行（目标机可能这样调用）。
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.migrate import core  # noqa: E402


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_backup(args) -> int:
    result = core.create_backup(
        root=core.repo_root(),
        output_dir=Path(args.output) if args.output else None,
        include_logs=args.include_logs,
    )
    _print(
        {
            "ok": True,
            "archive": str(result.archive),
            "checksum": str(result.checksum),
            "source": result.manifest.get("source", {}),
            "files": len(result.manifest.get("files", [])),
            "warnings": result.warnings,
        }
    )
    return 0


def cmd_inspect(args) -> int:
    manifest = core.inspect_backup(Path(args.archive))
    files = manifest.get("files", [])
    _print(
        {
            "format": manifest.get("format"),
            "created_at": manifest.get("created_at"),
            "source": manifest.get("source", {}),
            "file_count": len(files),
            "total_bytes": sum(int(item.get("size", 0)) for item in files),
            "warnings": manifest.get("warnings", []),
            "files": [item.get("path") for item in files],
        }
    )
    return 0


def cmd_restore(args) -> int:
    if not args.yes:
        answer = input(
            f"将把 {args.archive} 恢复到 {core.repo_root()}，并覆盖同名数据。继续？[y/N] "
        ).strip().lower()
        if answer not in {"y", "yes"}:
            print("已取消")
            return 1
    result = core.restore_backup(
        root=core.repo_root(),
        archive=Path(args.archive),
        with_config=not args.no_config,
        force=args.force,
        rollback=not args.no_rollback,
        yes=args.yes,
    )
    _print(result)
    return 0


def cmd_push(args) -> int:
    result = core.push_backup(
        root=core.repo_root(),
        target=args.target,
        target_dir=args.target_dir,
        apply=args.apply,
        stop_remote=args.stop_remote,
        remote_python=args.remote_python,
        with_config=not args.no_config,
        include_logs=args.include_logs,
        output_dir=Path(args.output) if args.output else None,
    )
    _print(result)
    return 0 if result.get("ok") else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m deploy.migrate",
        description="CaosBioGuard 一键备份、打包、直推和恢复（不迁移源码/.venv）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("backup", help="只在本机生成迁移包")
    p.add_argument("--output", help="输出目录，默认仓库根 migrations/")
    p.add_argument("--include-logs", action="store_true", help="把 logs/ 也打进包（默认不包含）")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("inspect", help="查看迁移包摘要和文件清单")
    p.add_argument("archive")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("restore", help="把迁移包恢复到当前仓库")
    p.add_argument("archive")
    p.add_argument("--no-config", action="store_true", help="不覆盖目标机 edge.ini / cloud.ini（旧包则指 config.ini）")
    p.add_argument("--force", action="store_true", help="目标机检测到运行中实例也强制恢复")
    p.add_argument("--no-rollback", action="store_true", help="不先给目标机做 rollback 包")
    p.add_argument("--yes", action="store_true", help="不交互确认")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("push", help="打包后 scp 到目标机，可远程恢复")
    p.add_argument("target", help="user@host")
    p.add_argument("--target-dir", default="~/CaosBioGuard", help="目标机仓库目录")
    p.add_argument("--apply", action="store_true", help="传到目标机后立即执行 restore")
    p.add_argument("--stop-remote", action="store_true", help="恢复前先执行目标机 stop_all.sh")
    p.add_argument("--remote-python", default="python3", help="目标机 Python，Windows 可传 python")
    p.add_argument("--no-config", action="store_true", help="恢复时不覆盖目标机 edge.ini / cloud.ini（旧包则指 config.ini）")
    p.add_argument("--include-logs", action="store_true")
    p.add_argument("--output", help="本机输出目录")
    p.set_defaults(func=cmd_push)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except core.MigrationError as exc:
        print(f"[migrate] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"[migrate] 失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
