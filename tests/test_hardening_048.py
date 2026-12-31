# -*- coding: utf-8 -*-
"""v0.10.48-dev：Web 登录页人脸范围误判与生物识别提示误导修复测试。

核心不变量：
1. 未声明 ``device_scope`` / ``bound_devices`` 的历史人脸镜像行按统一口径视为全局可用，
   不能因为 ``device_id`` 列登记的是边缘设备号（如 ``caos-terminal-01``）就排除 Web 后台登录。
2. 显式 ``device_scope='devices'`` 仍严格按 ``bound_devices`` 过滤（不含 WEB 则不可 Web 登录）。
3. Web 登录页在“无可用生物登录方式”时不再一刀切提示“未检测到摄像头或麦克风”，
   能区分「已录入但未启用」「未检测到对应硬件」「正在检测」。
"""
from __future__ import annotations

from pathlib import Path

from managers import _face_row_belongs_to_device

_ROOT = Path(__file__).resolve().parents[1]


def test_unscoped_legacy_face_row_is_global_for_web_and_devices():
    # 生产上边缘回填进 records.db 的历史人脸行：metadata 字符串 JSON，无 device_scope
    meta_str = '{"source": "edge_backfill", "is_admin": true}'
    assert _face_row_belongs_to_device('caos-terminal-01', meta_str, 'WEB') is True
    assert _face_row_belongs_to_device('caos-terminal-01', meta_str, 'PI5-KIOSK-01') is True
    assert _face_row_belongs_to_device('caos-terminal-01', {'source': 'kiosk_face_enroll'}, 'WEB') is True


def test_explicit_devices_scope_still_filters_web_and_other_devices():
    meta = {'device_scope': 'devices', 'bound_devices': ['pi-gate-A']}
    assert _face_row_belongs_to_device('pi-gate-A', meta, 'pi-gate-A') is True
    assert _face_row_belongs_to_device('pi-gate-A', meta, 'pi-gate-B') is False
    assert _face_row_belongs_to_device('pi-gate-A', meta, 'WEB') is False


def test_explicit_devices_scope_with_web_bound_allows_web_only():
    meta = {'device_scope': 'devices', 'bound_devices': ['pi-gate-A', 'WEB']}
    assert _face_row_belongs_to_device('WEB', meta, 'WEB') is True
    assert _face_row_belongs_to_device('pi-gate-A', meta, 'WEB') is True
    assert _face_row_belongs_to_device('WEB', meta, 'pi-gate-B') is False


def test_explicit_global_scope_allows_every_target():
    meta = {'device_scope': 'global', 'bound_devices': ['pi-gate-A']}
    assert _face_row_belongs_to_device('pi-gate-A', meta, 'WEB') is True
    assert _face_row_belongs_to_device('pi-gate-A', meta, 'pi-gate-B') is True


def test_login_page_hint_distinguishes_not_enabled_from_missing_hardware():
    js = (_ROOT / 'web_admin' / 'static' / 'js' / 'pages' / 'login_main.js').read_text(encoding='utf-8')
    assert '本机未检测到所需摄像头或麦克风，可改用密码、声纹口令或签名登录。' not in js
    assert '已录入的生物特征尚未启用后台登录' in js
    assert '管理员角色与后台登录钥匙' in js
    assert '未检测到可用的' in js
    assert '正在检测本机摄像头或麦克风' in js
