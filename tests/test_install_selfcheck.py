"""部署自检脚本 deploy/install.py 的模型 LFS 指针识别与角色依赖检查测试。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('deploy_install_selfcheck', ROOT / 'deploy' / 'install.py')
install = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(install)


def _write_fake_models(model_dir: Path, pointer: bool) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    names = ('1k3d68.onnx', '2d106det.onnx', 'det_10g.onnx', 'genderage.onnx', 'w600k_r50.onnx')
    for name in names:
        if pointer:
            content = (
                'version https://git-lfs.github.com/spec/v1\n'
                'oid sha256:' + '0' * 64 + '\n'
                'size 166000000\n'
            ).encode('ascii')
        else:
            content = b'\x08\x01' + b'\x00' * 200_000
        (model_dir / name).write_bytes(content)


def test_check_models_rejects_lfs_pointer_with_gitee_hint(tmp_path, monkeypatch, capsys):
    model_dir = tmp_path / 'models' / 'insightface' / 'buffalo_l'
    _write_fake_models(model_dir, pointer=True)
    monkeypatch.setattr(install, '_git_origin_url', lambda: 'https://gitee.com/hundunait/CaosBioGuard.git')

    assert install.check_models(model_dir) is False
    out = capsys.readouterr().out
    assert 'Git LFS' in out
    assert 'Gitee' in out
    assert '[ok] 人脸模型就绪' not in out


def test_check_models_accepts_real_sized_files(tmp_path, capsys):
    model_dir = tmp_path / 'models' / 'insightface' / 'buffalo_l'
    _write_fake_models(model_dir, pointer=False)
    assert install.check_models(model_dir) is True
    assert '[ok] 人脸模型就绪' in capsys.readouterr().out


def test_check_models_missing_dir_returns_false(tmp_path, capsys):
    assert install.check_models(tmp_path / 'nonexistent') is False
    assert '缺失' in capsys.readouterr().out


def test_local_ui_required_by_env_and_config(monkeypatch, tmp_path):
    monkeypatch.setenv('CAOS_NODE_SERVICES', 'cloud')
    assert install._local_ui_required() is False

    monkeypatch.setenv('CAOS_NODE_SERVICES', 'cloud,edge')
    assert install._local_ui_required() is True

    monkeypatch.delenv('CAOS_NODE_SERVICES', raising=False)
    ini = tmp_path / 'cloud.ini'
    ini.write_text('[Deployment]\nservices = cloud\n', encoding='utf-8')
    import config_paths
    monkeypatch.setattr(config_paths, 'node_config_path', lambda: ini)
    assert install._local_ui_required() is False


def test_check_deps_skips_pyside6_for_pure_cloud(monkeypatch):
    monkeypatch.setattr(install, '_can_import', lambda mod: mod != 'PySide6')
    assert install.check_deps(require_ui=False) == []
    assert install.check_deps(require_ui=True) == ['PySide6']
