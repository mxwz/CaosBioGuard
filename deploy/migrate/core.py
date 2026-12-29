"""迁移核心：备份、打包、校验、恢复。

设计原则：

- 只迁“配置 + 运行时数据”，不迁源码和 `.venv`；
- SQLite 优先用 backup API，避免正在写时复制出坏库；
- 恢复前默认先给目标机做一份 rollback 包；
- 目标机有实例在跑时拒绝覆盖，除非显式 ``--force``；
- 所有路径相对仓库根，跨 Windows/Linux 可用。
"""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import FORMAT_VERSION

# 这些是运行时数据；代码和 .venv 不在迁移范围。
DATA_DIRS: Tuple[Tuple[str, str], ...] = (
    ("dd", "dd"),
    ("sideUI/dd", "sideUI/dd"),
    ("sideUI/face_images", "sideUI/face_images"),
    ("web_admin/uploads", "web_admin/uploads"),
)
EXCLUDE_NAMES = {
    "instance.lock",
    "instance.json",
    "launcher_blocked.json",
}
SQLITE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
SQLITE_SIDE_SUFFIXES = {".db-wal", ".db-shm", ".db-journal", ".sqlite-wal", ".sqlite-shm"}

# 现行配置为拆分的 edge.ini / cloud.ini；config.ini 仅兼容未迁移的旧现场与旧迁移包。
SPLIT_CONFIG_NAMES: Tuple[str, ...] = ("edge.ini", "cloud.ini")
LEGACY_CONFIG_NAME = "config.ini"


class MigrationError(RuntimeError):
    pass


@dataclass
class BackupResult:
    archive: Path
    checksum: Path
    manifest: Dict
    warnings: List[str]


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _now_tag() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _safe_name(text: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", (text or "").strip())
    return text.strip(".-") or "unknown"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_config_info(root: Path) -> Dict[str, str]:
    """只读取迁移需要的非敏感字段，绝不把 secret/password 写进 manifest。

    与 config_paths.node_config_path() 一致：优先 edge.ini，其次 cloud.ini，最后旧 config.ini。
    """
    info = {"services": "", "cloud_id": "", "device_id": ""}
    path = None
    for name in (*SPLIT_CONFIG_NAMES, LEGACY_CONFIG_NAME):
        candidate = root / name
        if candidate.exists():
            path = candidate
            break
    if path is None:
        return info
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    try:
        parser.read(path, encoding="utf-8")
        if parser.has_section("Deployment"):
            info["services"] = parser.get("Deployment", "services", fallback="").strip()
            info["cloud_id"] = parser.get("Deployment", "cloud_id", fallback="").strip()
        if not info["services"]:
            # 与 deployment._parse_services / deploy/launch.py 一致：旧配置缺省按旧开关推断。
            cloud_enabled = parser.get("Cloud", "enabled", fallback="false").strip().lower() in {"1", "true", "yes", "on"}
            topology = parser.get("Deployment", "topology", fallback="").strip().lower()
            info["services"] = "edge" if (topology == "separated" or cloud_enabled) else "cloud,edge"
        if parser.has_section("Sync"):
            info["device_id"] = parser.get("Sync", "device_id", fallback="").strip()
        if not info["device_id"] and parser.has_section("Kiosk"):
            info["device_id"] = parser.get("Kiosk", "device_id", fallback="").strip()
    except Exception:
        pass
    return info


def _read_version(root: Path) -> str:
    path = root / "version.py"
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
        match = re.search(
            r"CURRENT_VERSION\s*=\s*VersionInfo\((\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*ReleaseType\.(\w+)\)",
            text,
        )
        if match:
            suffix = {"DEV": "-dev", "BETA": "-beta", "RELEASE": ""}.get(match.group(4), "")
            return f"v{match.group(1)}.{match.group(2)}.{match.group(3)}{suffix}"
    except Exception:
        pass
    return ""


def _sqlite_backup(src: Path, dst: Path) -> None:
    """在线备份 SQLite，包含 WAL 中尚未落盘的数据。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _stage_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    suffix = src.suffix.lower()
    if suffix in SQLITE_SUFFIXES:
        _sqlite_backup(src, dst)
    elif suffix in SQLITE_SIDE_SUFFIXES:
        return
    else:
        shutil.copy2(src, dst)


def _stage_dir(src: Path, dst: Path, warnings: List[str]) -> None:
    if not src.exists():
        return
    for path in src.rglob("*"):
        if path.is_dir():
            continue
        if path.name in EXCLUDE_NAMES or path.name.endswith(("-wal", "-shm", "-journal")):
            continue
        rel = path.relative_to(src)
        target = dst / rel
        try:
            _stage_file(path, target)
        except Exception as exc:
            if path.suffix.lower() in SQLITE_SUFFIXES:
                # 数据库备份失败不能静默跳过，否则会得到“看起来成功但缺库”的包。
                raise MigrationError(f"数据库备份失败：{path}: {exc}") from exc
            # 非数据库文件（例如临时图片）失败只记录 warning。
            warnings.append(f"{path}: {exc}")


def _copy_config(root: Path, payload: Path) -> List[str]:
    """复制现行拆分配置 edge.ini / cloud.ini（都不存在时才回退复制旧 config.ini）。"""
    copied: List[str] = []
    names = [name for name in SPLIT_CONFIG_NAMES if (root / name).exists()]
    if not names and (root / LEGACY_CONFIG_NAME).exists():
        names = [LEGACY_CONFIG_NAME]
    for name in names:
        src = root / name
        dst = payload / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        try:
            os.chmod(dst, 0o600)
        except OSError:
            pass
        copied.append(name)
    return copied


def _file_entries(payload: Path) -> List[Dict]:
    entries = []
    for path in sorted(payload.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(payload).as_posix()
        entries.append({"path": rel, "size": path.stat().st_size, "sha256": _sha256(path)})
    return entries


def create_backup(
    root: Path,
    output_dir: Optional[Path] = None,
    include_logs: bool = False,
    prefix: str = "caos-migrate",
) -> BackupResult:
    """生成迁移包；不修改源数据，可重复执行。"""
    root = Path(root).resolve()
    output_dir = Path(output_dir or (root / "migrations")).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    warnings: List[str] = []
    staging = Path(tempfile.mkdtemp(prefix=".caos-migrate-", dir=str(output_dir)))
    payload = staging / "payload"
    payload.mkdir(parents=True, exist_ok=True)
    try:
        config_files = _copy_config(root, payload)
        for archive_rel, source_rel in DATA_DIRS:
            _stage_dir(root / source_rel, payload / "data" / archive_rel, warnings)
        if include_logs:
            _stage_dir(root / "logs", payload / "logs", warnings)

        info = _read_config_info(root)
        manifest = {
            "format": FORMAT_VERSION,
            "tool": "caos-migrate",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source": {
                "hostname": socket.gethostname(),
                "platform": sys.platform,
                "platform_detail": platform.platform(),
                "python": platform.python_version(),
                "repo": str(root),
                "version": _read_version(root),
                **info,
                "config_included": bool(config_files),
                "config_files": list(config_files),
            },
            "options": {"include_logs": bool(include_logs)},
            "files": _file_entries(payload),
            "warnings": warnings,
        }
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        role = _safe_name(info.get("services") or "unknown").replace(",", "-")
        host = _safe_name(socket.gethostname())
        name = f"{prefix}-{host}-{role}-{_now_tag()}.tar.gz"
        archive = output_dir / name
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(staging / "manifest.json", arcname="manifest.json")
            tf.add(payload, arcname="payload")

        checksum = archive.with_suffix(archive.suffix + ".sha256")
        checksum.write_text(f"{_sha256(archive)}  {archive.name}\n", encoding="utf-8")
        try:
            os.chmod(archive, 0o600)
            os.chmod(checksum, 0o600)
        except Exception:
            pass
        return BackupResult(archive=archive, checksum=checksum, manifest=manifest, warnings=warnings)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _read_manifest(archive: Path) -> Dict:
    with tarfile.open(archive, "r:gz") as tf:
        try:
            member = tf.getmember("manifest.json")
        except KeyError:
            raise MigrationError("迁移包缺少 manifest.json，可能不是本工具生成的")
        fh = tf.extractfile(member)
        if fh is None:
            raise MigrationError("manifest.json 无法读取")
        data = json.loads(fh.read().decode("utf-8"))
    if int(data.get("format", 0)) != FORMAT_VERSION:
        raise MigrationError(f"不支持的迁移包格式：{data.get('format')}")
    return data


def inspect_backup(archive: Path) -> Dict:
    return _read_manifest(Path(archive).resolve())


def _extract_member(tf: tarfile.TarFile, member: tarfile.TarInfo, target: Path) -> None:
    """兼容 3.10/3.12+；禁止用 tar 里的链接/设备文件。"""
    try:
        tf.extract(member, target, filter="data")
    except TypeError:  # Python < 3.12 没有 filter 参数
        tf.extract(member, target)


def _safe_extract(archive: Path, target: Path) -> None:
    """只允许 payload/ 下的普通文件/目录，拒绝绝对路径、.. 和链接。"""
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            name = member.name
            if name == "manifest.json":
                continue
            if name == "payload":
                _extract_member(tf, member, target)
                continue
            if not name.startswith("payload/"):
                raise MigrationError(f"迁移包含非法路径：{name}")
            parts = Path(name).parts
            if ".." in parts or Path(name).is_absolute():
                raise MigrationError(f"迁移包含路径穿越：{name}")
            if member.issym() or member.islnk():
                raise MigrationError(f"迁移包含链接，拒绝恢复：{name}")
            _extract_member(tf, member, target)


def _verify(payload: Path, manifest: Dict) -> None:
    for item in manifest.get("files", []):
        rel = item.get("path", "")
        path = payload / rel
        if not path.is_file():
            raise MigrationError(f"迁移包缺少文件：{rel}")
        if path.stat().st_size != int(item.get("size", -1)):
            raise MigrationError(f"文件大小不一致：{rel}")
        if _sha256(path) != item.get("sha256"):
            raise MigrationError(f"文件校验失败：{rel}")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # 不要用 os.kill(pid, 0)：Windows 上它可能把控制事件发给进程组。
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _instance_running(root: Path) -> Optional[int]:
    path = root / "dd" / "instance.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0))
    except Exception:
        return None
    return pid if _pid_alive(pid) else None


def restore_backup(
    root: Path,
    archive: Path,
    with_config: bool = True,
    force: bool = False,
    rollback: bool = True,
    yes: bool = False,
) -> Dict:
    """把迁移包恢复到 root；默认恢复 edge.ini / cloud.ini（旧包兼容 config.ini），先做目标 rollback 包。"""
    root = Path(root).resolve()
    archive = Path(archive).resolve()
    if not archive.exists():
        raise MigrationError(f"迁移包不存在：{archive}")

    manifest = _read_manifest(archive)
    pid = _instance_running(root)
    if pid and not force:
        raise MigrationError(
            f"目标机已有实例在运行（pid={pid}）。先停止 launch.py，或确认后加 --force。"
        )

    if rollback:
        create_backup(root, root / "migrations", prefix="caos-rollback")

    (root / "migrations").mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".caos-restore-", dir=str(root / "migrations")))
    try:
        _safe_extract(archive, staging)
        payload = staging / "payload"
        _verify(payload, manifest)

        restored: List[str] = []
        for archive_rel, target_rel in DATA_DIRS:
            src = payload / "data" / archive_rel
            if not src.exists():
                continue
            dst = root / target_rel
            if dst.exists():
                shutil.rmtree(dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst)
            restored.append(target_rel)

        warnings_out = list(manifest.get("warnings", []))
        retired: List[str] = []
        retired_dir: Optional[Path] = None

        if with_config:
            has_split_in_pkg = any((payload / name).exists() for name in SPLIT_CONFIG_NAMES)
            if has_split_in_pkg:
                for name in SPLIT_CONFIG_NAMES:
                    src_cfg = payload / name
                    dst_cfg = root / name
                    if src_cfg.exists():
                        shutil.copy2(src_cfg, dst_cfg)
                        try:
                            os.chmod(dst_cfg, 0o600)
                        except OSError:
                            pass
                        restored.append(name)
                    elif dst_cfg.exists():
                        # 目标机多出的 ini（例如纯云端包恢复到曾跑过边缘的旧机器）若留在原地，
                        # 会因 node_config_path() 优先 edge.ini 而抢占角色，移入备份目录退休。
                        if retired_dir is None:
                            retired_dir = root / "migrations" / f"retired-config-{_now_tag()}"
                            retired_dir.mkdir(parents=True, exist_ok=True)
                        target_path = retired_dir / name
                        seq = 1
                        while target_path.exists():
                            target_path = retired_dir / f"{name}.{seq}.bak"
                            seq += 1
                        shutil.move(str(dst_cfg), str(target_path))
                        retired.append(name)
                if retired and retired_dir is not None:
                    warnings_out.append(
                        "目标机原有配置未包含在迁移包内，已移出根目录备份到 "
                        f"{retired_dir}（不再参与运行）：{', '.join(retired)}"
                    )
            # 旧格式包（包内只有 config.ini）保持原有恢复行为，兼容历史备份。
            src_legacy = payload / LEGACY_CONFIG_NAME
            if src_legacy.exists():
                shutil.copy2(src_legacy, root / LEGACY_CONFIG_NAME)
                restored.append(LEGACY_CONFIG_NAME)
            if not has_split_in_pkg and (root / LEGACY_CONFIG_NAME).exists() and LEGACY_CONFIG_NAME in restored:
                warnings_out.append(
                    "该迁移包为旧格式（仅含 config.ini）；现行程序默认读取 edge.ini / cloud.ini，"
                    "请恢复后执行 python deploy/split_config.py 拆分生成。"
                )

        # 恢复出来的锁/熔断标记不能带走。
        for rel in ("dd/instance.lock", "dd/instance.json", "dd/launcher_blocked.json"):
            try:
                (root / rel).unlink()
            except FileNotFoundError:
                pass

        return {
            "ok": True,
            "archive": str(archive),
            "restored": restored,
            "retired_configs": retired,
            "source": manifest.get("source", {}),
            "warnings": warnings_out,
        }
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ---------------------------------------------------------------------------
# 直推目标机
# ---------------------------------------------------------------------------
def _which(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise MigrationError(f"找不到 {name}；请安装 OpenSSH 客户端，或改用 backup 手动拷贝")
    return path


SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]


def _remote_cd(path: str) -> str:
    if path.startswith("~/"):
        return f"cd {path}"
    return f"cd {shlex_quote(path)}"


def shlex_quote(text: str) -> str:
    import shlex
    return shlex.quote(str(text))


def push_backup(
    root: Path,
    target: str,
    target_dir: str = "~/CaosBioGuard",
    apply: bool = False,
    stop_remote: bool = False,
    remote_python: str = "python3",
    with_config: bool = True,
    include_logs: bool = False,
    output_dir: Optional[Path] = None,
) -> Dict:
    """先打包，再尝试 scp 到目标机；任何一步失败都保留本机迁移包。"""
    if "@" not in target:
        raise MigrationError("target 必须是 user@host 形式")

    # 关键：先打包。这样 SSH/SCP 不可达时也一定有可搬运的包。
    result = create_backup(root, output_dir=output_dir, include_logs=include_logs)
    remote_name = result.archive.name
    remote_path = f"~/.caos-migrations/{remote_name}"
    info = {
        "ok": False,
        "archive": str(result.archive),
        "checksum": str(result.checksum),
        "target": target,
        "remote": f"{target}:{remote_path}",
        "applied": False,
        "message": "",
    }

    try:
        ssh = _which("ssh")
        scp = _which("scp")
    except MigrationError as exc:
        info["message"] = f"已生成迁移包，但本机没有 SSH/SCP：{exc}。请手动拷贝 archive。"
        info["manual"] = (
            f"把 {result.archive} 拷到目标机后，在目标仓库执行："
            f"python -m deploy.migrate restore <包路径> --yes"
        )
        return info

    try:
        subprocess.run(
            [ssh, *SSH_OPTS, target, "mkdir -p ~/.caos-migrations"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [scp, *SSH_OPTS, str(result.archive), f"{target}:{remote_path}"],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        info["message"] = f"已生成迁移包，但传到目标机失败：{detail}。可手动拷贝 archive。"
        info["manual"] = (
            f"把 {result.archive} 拷到目标机后，在目标仓库执行："
            f"python -m deploy.migrate restore <包路径> --yes"
        )
        return info

    info["ok"] = True
    if not apply:
        info["message"] = "已传到目标机；未执行恢复。可运行 command 或加 --apply。"
        info["command"] = (
            f"ssh {target} '{_remote_cd(target_dir)} && "
            f"{remote_python} deploy/migrate/__main__.py restore ~/.caos-migrations/{remote_name} "
            f"{'' if with_config else '--no-config '}--yes'"
        )
        return info

    if stop_remote:
        subprocess.run(
            [ssh, *SSH_OPTS, target, f"{_remote_cd(target_dir)} && bash deploy/pi/stop_all.sh"],
            check=False,
            capture_output=True,
            text=True,
        )
    restore_args = "" if with_config else " --no-config"
    cmd = (
        f"{_remote_cd(target_dir)} && {remote_python} deploy/migrate/__main__.py "
        f"restore ~/.caos-migrations/{remote_name}{restore_args} --yes"
    )
    proc = subprocess.run([ssh, *SSH_OPTS, target, cmd], text=True, capture_output=True)
    info["applied"] = proc.returncode == 0
    info["remote_output"] = (proc.stdout or "").strip()
    info["remote_error"] = (proc.stderr or "").strip()
    if proc.returncode != 0:
        info["ok"] = False
        info["message"] = (
            "已传到目标机，但远程恢复失败；包保留在目标机 ~/.caos-migrations/，可手动恢复。"
        )
        info["command"] = (
            f"ssh {target} '{_remote_cd(target_dir)} && "
            f"{remote_python} deploy/migrate/__main__.py restore ~/.caos-migrations/{remote_name} "
            f"{'' if with_config else '--no-config '}--yes'"
        )
    return info
