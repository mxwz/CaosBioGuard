"""一键启动：先做部署预检，再交给统一启动器。

只做三件事，不自动装依赖、不自动改配置：

1. 读 ``edge.ini`` / ``cloud.ini``，校验 ``[Deployment] services``；
2. 打印本机角色、UI、端口、警告/错误；
3. 无阻断错误时调用 ``deploy/launch.py``。

用法::

    python deploy/start.py --check     # 只看配置和角色
    python deploy/start.py             # 预检 + 启动
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="CaosBioGuard 一键启动（带预检）")
    parser.add_argument("--check", action="store_true", help="只校验，不启动")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出预检结果")
    args = parser.parse_args()

    from deployment import DeploymentProfile
    from managers import ConfigManager
    from config_paths import ensure_runtime_configs, node_config_path

    ensure_runtime_configs()
    profile = DeploymentProfile.from_config(ConfigManager(str(node_config_path())))
    data = profile.to_dict()

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"[start] services={','.join(profile.services)} "
              f"ui={'terminal' if profile.has_edge else 'none'} "
              f"cloud={profile.has_cloud} edge={profile.has_edge}")
        for warning in profile.warnings:
            print(f"[warn] {warning}")
        for error in profile.errors:
            print(f"[error] {error}")

    if not profile.ok:
        print("[start] 配置有阻断错误，已停止启动", flush=True)
        return 2
    if args.check:
        return 0

    launch = ROOT / "deploy" / "launch.py"
    return subprocess.call([sys.executable, str(launch)], cwd=str(ROOT))


if __name__ == "__main__":
    raise SystemExit(main())
