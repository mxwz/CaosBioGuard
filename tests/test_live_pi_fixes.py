"""树莓派真机实测发现并修复的问题回归测试（v0.10.23-dev）。

1. CSI 被主识别占用时，后台机位枚举与桌面管理台探测不得二次打开 CSI：
   - 根因：``probe_cameras`` 的 ``skip`` 仅作用于 USB 整数序号，无空闲 USB 时兜底
     直接 ``CSISource`` 打开已被占用的 CSI，实机日志刷出 ``Camera __init__ sequence
     did not complete.`` 并争用 ISP；
   - 同时修复 ``auto`` 配置下 ``_active_camera_key`` 误把当前 CSI 当 USB 的问题。
2. 同步事件投影记录设备 IP 改用 ``TrustedProxyMiddleware`` 清洗后的 ``remote_addr``，
   不再取原始 ``X-Forwarded-For`` 最左段导致可伪造。

全部摄像头句柄与数据库写入均在测试替身/隔离环境中执行，不碰真实硬件与真实库。
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# 1. probe_cameras / probe_camera_options 的 skip_backends 契约
# ---------------------------------------------------------------------------


def test_probe_cameras_skip_csi_never_opens_csisource():
    from sideUI.kiosk import camera as cam_mod

    fake_source = SimpleNamespace(
        info=SimpleNamespace(describe=lambda: 'CSI'),
        release=lambda: None,
        read=lambda: None,
    )
    with patch.object(cam_mod, 'IS_LINUX', True), \
         patch.object(cam_mod, '_linux_candidates', return_value=[]), \
         patch.object(cam_mod, '_picamera2_available', return_value=True), \
         patch.object(cam_mod, 'CSISource', return_value=fake_source) as csi_cls:
        out = cam_mod.probe_cameras(skip_backends=('csi',))
    assert out == []
    csi_cls.assert_not_called()


def test_probe_cameras_default_still_probes_csi_backward_compat():
    from sideUI.kiosk import camera as cam_mod

    fake_source = SimpleNamespace(
        info=SimpleNamespace(describe=lambda: 'CSI 480p'),
        release=lambda: None,
    )
    with patch.object(cam_mod, 'IS_LINUX', True), \
         patch.object(cam_mod, '_linux_candidates', return_value=[]), \
         patch.object(cam_mod, '_picamera2_available', return_value=True), \
         patch.object(cam_mod, 'CSISource', return_value=fake_source) as csi_cls:
        out = cam_mod.probe_cameras()
    csi_cls.assert_called_once()
    assert out == [('csi', 'CSI 480p')]


def test_probe_cameras_skip_backends_usb_keeps_csi_eligible():
    from sideUI.kiosk import camera as cam_mod

    fake_source = SimpleNamespace(
        info=SimpleNamespace(describe=lambda: 'CSI'),
        release=lambda: None,
    )
    with patch.object(cam_mod, 'IS_LINUX', True), \
         patch.object(cam_mod, '_linux_candidates', return_value=[0, 1]), \
         patch.object(cam_mod, '_picamera2_available', return_value=True), \
         patch.object(cam_mod, 'CVSource') as cv_cls, \
         patch.object(cam_mod, 'CSISource', return_value=fake_source) as csi_cls:
        out = cam_mod.probe_cameras(skip_backends=('USB',))  # 大小写不敏感
    cv_cls.assert_not_called()
    csi_cls.assert_called_once()
    assert out == [('csi', 'CSI')]


def test_probe_camera_options_forwards_skip_backends_end_to_end():
    from sideUI.terminal.camera import probe_camera_options
    from sideUI.kiosk import camera as cam_mod

    with patch.object(cam_mod, 'IS_LINUX', True), \
         patch.object(cam_mod, '_linux_candidates', return_value=[]), \
         patch.object(cam_mod, '_picamera2_available', return_value=True), \
         patch.object(cam_mod, 'CSISource', side_effect=AssertionError('不应打开 CSI')) as csi_cls:
        out = probe_camera_options(max_index=4, skip=(), skip_backends=('csi',))
    assert out == []
    csi_cls.assert_not_called()


def test_probe_camera_options_compatible_with_legacy_probe_signature():
    """第三方/旧测试替换的 probe_cameras 只接受 (max_index, skip) 时不报错退出。"""
    from sideUI.terminal.camera import probe_camera_options
    from sideUI.kiosk import camera as cam_mod

    def _legacy_probe(max_index=4, skip=()):
        return []

    with patch.object(cam_mod, 'probe_cameras', side_effect=_legacy_probe):
        out = probe_camera_options(max_index=4, skip=(), skip_backends=('csi',))
    assert out == []


# ---------------------------------------------------------------------------
# 2. 边缘机位蓝图：CSI 正在使用时探测不碰 CSI，但仍返回「使用中」条目
# ---------------------------------------------------------------------------


def _make_edge_app(base_dir: Path, camera_cfg: dict):
    from flask import Flask
    from web_admin.edge_camera import create_edge_camera_blueprint

    cfg = SimpleNamespace(
        get_section=lambda name: dict(camera_cfg) if name == 'Camera' else {},
    )
    app = Flask(__name__)
    app.register_blueprint(create_edge_camera_blueprint(cfg, base_dir))
    return app


def test_edge_cameras_endpoint_never_reopens_active_csi(tmp_path):
    live = tmp_path / 'dd' / 'live'
    live.mkdir(parents=True)
    (live / 'active.json').write_text(json.dumps({
        'backend': 'csi', 'index': 0, 'mode': 'live', 'ts': time.time(),
    }), encoding='utf-8')

    secret = 'edge-secret'
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), ts.encode() + b'.', hashlib.sha256).hexdigest()

    from sideUI.kiosk import camera as cam_mod
    app = _make_edge_app(tmp_path, {'backend': 'auto', 'index': '0'})
    with patch.dict('os.environ', {'CAOS_SYNC_HMAC_SECRET': secret}), \
         patch.object(cam_mod, 'probe_cameras', return_value=[]) as inner_probe:
        resp = app.test_client().get(
            '/api/edge/cameras?refresh=1',
            headers={'X-Sync-Timestamp': ts, 'X-Sync-Signature': sig},
        )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['ok'] is True
    assert data['error'] == '', f'探测报错（参数透传异常？）: {data["error"]}'
    assert data['active'] == {'backend': 'csi', 'index': 0}
    inner_probe.assert_called_once()
    kwargs = inner_probe.call_args.kwargs
    assert tuple(kwargs.get('skip_backends') or ()) == ('csi',)
    assert tuple(kwargs.get('skip') or ()) == ()

    actives = [c for c in data['cameras'] if c.get('active')]
    assert len(actives) == 1 and actives[0]['backend'] == 'csi' and actives[0]['index'] == 0


# ---------------------------------------------------------------------------
# 3. 桌面终端 CameraProbeWorker 与 AdminPanel 当前机位键
# ---------------------------------------------------------------------------


def test_camera_probe_worker_forwards_skip_arguments(qapp):
    from sideUI.terminal.camera import CameraProbeWorker, probe_camera_options  # noqa: F401

    fake_opt = SimpleNamespace(backend='usb', index=2, label='USB #2', detail='ok')
    worker = None
    try:
        with patch('sideUI.terminal.camera.probe_camera_options', return_value=[fake_opt]) as p:
            worker = CameraProbeWorker(max_index=3, skip=(0,), skip_backends=('csi',))
            # 直接同步调用 run（信号无跨线程阻塞），验证透传参数
            worker.run()
        p.assert_called_once_with(3, skip=(0,), skip_backends=('csi',))
    finally:
        if worker is not None:
            worker.deleteLater()
            qapp.processEvents()


def _make_admin_stub(config_backend: str, config_index: int):
    class _Cfg:
        def get(self, sec, key, default=None):
            if sec == 'Camera' and key == 'backend':
                return config_backend
            return default

        def get_int(self, sec, key, default=0):
            if sec == 'Camera' and key == 'index':
                return config_index
            return default

    return SimpleNamespace(config=_Cfg())


def test_admin_active_camera_key_prefers_fresh_live_meta_over_auto_config(tmp_path):
    from sideUI.terminal import livefeed
    from sideUI.terminal.admin import AdminConsole

    meta_file = tmp_path / 'active.json'
    meta_file.write_text(json.dumps({
        'backend': 'csi', 'index': 0, 'mode': 'live', 'ts': time.time(),
    }), encoding='utf-8')

    stub = _make_admin_stub('auto', 0)
    with patch.object(livefeed, 'META_PATH', meta_file):
        assert AdminConsole._active_camera_key(stub) == ('csi', 0)

    # 配置写 usb:1、实时快照 backend=usb index=2 时同样以正在采集的为准
    meta_file.write_text(json.dumps({
        'backend': 'usb', 'index': 2, 'mode': 'live', 'ts': time.time(),
    }), encoding='utf-8')
    stub2 = _make_admin_stub('auto', 0)
    with patch.object(livefeed, 'META_PATH', meta_file):
        assert AdminConsole._active_camera_key(stub2) == ('usb', 2)


def test_admin_active_camera_key_falls_back_when_meta_stale_or_demo(tmp_path):
    from sideUI.terminal import livefeed
    from sideUI.terminal.admin import AdminConsole

    meta_file = tmp_path / 'active.json'
    meta_file.write_text(json.dumps({
        'backend': 'csi', 'index': 0, 'mode': 'demo', 'ts': time.time(),
    }), encoding='utf-8')
    stub = _make_admin_stub('usb', 3)
    with patch.object(livefeed, 'META_PATH', meta_file):
        assert AdminConsole._active_camera_key(stub) == ('usb', 3)


# ---------------------------------------------------------------------------
# 4. _project_sync_event 只采信 TrustedProxyMiddleware 核验后的 remote_addr
# ---------------------------------------------------------------------------


def _get_web_app_module():
    mod = sys.modules.get('web_admin.app') or sys.modules.get('app')
    if mod is None:
        import web_admin.app as mod  # noqa: PLC0415
    return mod


@pytest.mark.parametrize(
    'environ_extra,expected_ip',
    [
        # 可信回环代理 + 正确代理令牌：客户端伪造 XFF 前缀 6.6.6.6，代理追加真实 IP；
        # 落库必须是真实远端 198.51.100.7，而不是最左伪造段 6.6.6.6。
        ({
            'REMOTE_ADDR': '127.0.0.1',
            'HTTP_X_CAOS_PROXY_TOKEN': 'proxy-token',
            'HTTP_X_FORWARDED_FOR': '6.6.6.6, 198.51.100.7',
        }, '198.51.100.7'),
        # 外部客户端直连后台 + 伪造 XFF + 无合法回环来源：一律忽略 XFF，记真实 socket IP。
        ({
            'REMOTE_ADDR': '192.168.0.244',
            'HTTP_X_CAOS_PROXY_TOKEN': 'proxy-token',
            'HTTP_X_FORWARDED_FOR': '1.2.3.4',
        }, '192.168.0.244'),
        # 本机回环边缘上报（无代理转发头）：保持原有回环替换为本机局域网 IP 逻辑。
        ({
            'REMOTE_ADDR': '127.0.0.1',
        }, '10.20.30.40'),
    ],
)
def test_project_sync_event_uses_verified_remote_addr(environ_extra, expected_ip):
    web_app = _get_web_app_module()
    mw_cls = web_app.TrustedProxyMiddleware
    captured = {}

    def _inner(environ, start_response):
        with web_app.app.request_context(environ):
            web_app._project_sync_event('dev-probe-001', 'heartbeat', {}, time.time())
        start_response('200 OK', [('Content-Type', 'application/json')])
        return [b'{}']

    mw = mw_cls(_app=_inner, trusted_proxies='127.0.0.1,::1',
                expected_token=lambda: 'proxy-token')

    with patch.object(web_app.db_manager, 'touch_device',
                      side_effect=lambda did, ip='': captured.update(device_id=did, ip=ip)), \
         patch('managers.detect_lan_ip', return_value='10.20.30.40'):
        env = {
            'REQUEST_METHOD': 'POST',
            'PATH_INFO': '/api/sync/events',
            'SERVER_NAME': 'localhost',
            'SERVER_PORT': '6100',
            'SERVER_PROTOCOL': 'HTTP/1.1',
            'wsgi.version': (1, 0),
            'wsgi.url_scheme': 'http',
            'wsgi.input': io.BytesIO(b''),
            'wsgi.errors': io.StringIO(),
            'wsgi.multithread': False,
            'wsgi.multiprocess': False,
            'wsgi.run_once': False,
        }
        env.update(environ_extra)
        body = b''.join(mw(env, lambda s, h: None))

    assert body == b'{}'
    assert captured.get('device_id') == 'dev-probe-001'
    assert captured.get('ip') == expected_ip


# ---------------------------------------------------------------------------
# 5. 关于页 README 预览不请求外网徽章（修复外网图片挂起 window.onload）
# ---------------------------------------------------------------------------


def test_about_page_rewrites_all_images_to_local_sources():
    import re
    web_app = _get_web_app_module()
    with web_app.app.test_request_context('/settings/about'):
        html_out = web_app.settings_about()
    srcs = re.findall(r'<img[^>]+src="([^"]+)"', html_out)
    assert len(srcs) >= 15, f'关于页图片数量异常少: {len(srcs)}'
    external = [s for s in srcs if s.startswith(('http://', 'https://'))]
    assert external == [], f'关于页仍存在外网图片请求: {external}'
    assert '/about-badges/ci.svg' in srcs
    assert '/about-badges/python.svg' in srcs
    assert any(s.startswith('/about-assets/docs/screenshots/') for s in srcs)
    assert '/static/logo.png' in srcs


def test_about_badge_svg_endpoint_serves_safe_local_svg():
    web_app = _get_web_app_module()
    client = web_app.app.test_client()
    # 与 /static/logo.png 一致的公开静态图形资源：常量内容、nosniff + default-src 'none'
    r = client.get('/about-badges/ci.svg')
    assert r.status_code == 200
    assert 'image/svg+xml' in (r.headers.get('Content-Type') or '')
    assert r.headers.get('X-Content-Type-Options') == 'nosniff'
    assert r.headers.get('Content-Security-Policy') == "default-src 'none'"
    text = r.get_data(as_text=True)
    assert '<svg' in text and 'GitHub Actions' in text
    assert 'passing' not in text.lower(), '离线设备不应伪造实时 CI passing 状态'
    assert client.get('/about-badges/BAD!.svg').status_code == 404


def test_rewrite_about_content_urls_handles_markdown_images_and_external_links():
    web_app = _get_web_app_module()
    out = web_app._rewrite_about_content_urls(
        '<img alt="m" src="docs/screenshots/readme/a.png"> '
        '<img src="https://example.com/x.png"> '
        '<a href="https://example.com/page">site</a>'
    )
    assert 'src="/about-assets/docs/screenshots/readme/a.png"' in out
    assert 'src="https://example.com/x.png"' not in out
    assert 'target="_blank"' in out and 'rel="noopener noreferrer"' in out


# ---------------------------------------------------------------------------
# 6. Waitress 生产服务器不得吞掉 X-Forwarded-*（实机发现：REMOTE_ADDR 恒回环、scheme 恒 http）
# ---------------------------------------------------------------------------


def test_create_waitress_server_disables_pre_stripping_and_keeps_trusted_proxy_none(monkeypatch):
    web_app = _get_web_app_module()
    captured = {}

    def fake_create_server(wsgi_app, **kw):
        captured['app'] = wsgi_app
        captured.update(kw)
        return SimpleNamespace(kw=kw)

    monkeypatch.setattr('waitress.create_server', fake_create_server)
    sentinel_sock = object()
    sentinel_app = object()
    out = web_app._create_waitress_server(sentinel_sock, 8, sentinel_app, start=False)
    assert out.kw['threads'] == 8
    assert captured['app'] is sentinel_app
    assert captured['sockets'] == [sentinel_sock]
    # 关键：Waitress 不得自行改写 REMOTE_ADDR（trusted_proxy=None），也不得提前删头
    # （clear_untrusted_proxy_headers=False），交由带令牌校验的 TrustedProxyMiddleware 裁决。
    assert captured['trusted_proxy'] is None
    assert captured['clear_untrusted_proxy_headers'] is False
    assert captured['_start'] is False
    assert captured['max_request_body_size'] >= 1024


def test_real_waitress_socket_preserves_proxy_headers_only_with_valid_token():
    """用真实 Waitress TCP 服务验证中间件链（此前只测 wsgiref/单测，漏掉了 Waitress 删头层）。"""
    import contextlib
    import http.client
    import socket
    import threading

    web_app = _get_web_app_module()

    def _echo(environ, start_response):
        body = json.dumps({
            'remote_addr': environ.get('REMOTE_ADDR'),
            'scheme': environ.get('wsgi.url_scheme'),
            'https': environ.get('HTTPS', ''),
        }).encode('utf-8')
        start_response('200 OK', [('Content-Type', 'application/json'), ('Content-Length', str(len(body)))])
        return [body]

    mw = web_app.TrustedProxyMiddleware(
        _app=_echo, trusted_proxies='127.0.0.1,::1', expected_token=lambda: 'pi-waitress-tok',
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('127.0.0.1', 0))
    sock.listen(16)
    port = sock.getsockname()[1]
    server = web_app._create_waitress_server(sock, 4, mw)
    th = threading.Thread(target=server.run, daemon=True)

    def _get(headers):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            conn.request('GET', '/probe', headers=headers)
            resp = conn.getresponse()
            assert resp.status == 200
            return json.loads(resp.read().decode('utf-8'))
        finally:
            conn.close()

    try:
        th.start()
        # 1) 可信回环代理 + 正确令牌：真实客户端 IP 与 https scheme 均生效
        r1 = _get({
            'X-Caos-Proxy-Token': 'pi-waitress-tok',
            'X-Forwarded-For': '6.6.6.6, 203.0.113.50',
            'X-Forwarded-Proto': 'https',
        })
        assert r1 == {'remote_addr': '203.0.113.50', 'scheme': 'https', 'https': 'on'}, r1

        # 2) 多值 X-Forwarded-Proto：取最右侧最近可信代理声明的一跳
        r2 = _get({
            'X-Caos-Proxy-Token': 'pi-waitress-tok',
            'X-Forwarded-For': '203.0.113.51',
            'X-Forwarded-Proto': 'http, https',
        })
        assert r2['remote_addr'] == '203.0.113.51' and r2['scheme'] == 'https', r2

        # 3) 错误令牌 / 缺失令牌：XFF 与 X-Forwarded-Proto 一律拒绝
        for bad_headers in (
            {'X-Caos-Proxy-Token': 'forged', 'X-Forwarded-For': '1.2.3.4', 'X-Forwarded-Proto': 'https'},
            {'X-Forwarded-For': '1.2.3.4', 'X-Forwarded-Proto': 'https'},
        ):
            rb = _get(bad_headers)
            assert rb['remote_addr'] == '127.0.0.1' and rb['scheme'] == 'http', rb
    finally:
        with contextlib.suppress(Exception):
            server.close()
        with contextlib.suppress(Exception):
            for s in list(getattr(server, 'sockets', []) or []):
                s.close()
        with contextlib.suppress(Exception):
            sock.close()
        if getattr(server, 'task_dispatcher', None) is not None:
            with contextlib.suppress(Exception):
                server.task_dispatcher.shutdown()
        if th.ident is not None:
            th.join(timeout=5)
    assert not th.is_alive(), 'Waitress 测试线程未在关闭后退出'


def test_trusted_proxy_rejects_when_tcp_peer_not_in_trusted_spec():
    web_app = _get_web_app_module()
    mw = web_app.TrustedProxyMiddleware(
        _app=lambda e, sr: [b'ok'],
        trusted_proxies='127.0.0.2',
        expected_token=lambda: 'tok-x',
    )
    env = {
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_X_FORWARDED_FOR': '203.0.113.99',
        'HTTP_X_FORWARDED_PROTO': 'https',
        'HTTP_X_CAOS_PROXY_TOKEN': 'tok-x',
        'wsgi.url_scheme': 'http',
    }
    mw(env, lambda s, h: None)
    assert env['REMOTE_ADDR'] == '127.0.0.1' and env['wsgi.url_scheme'] == 'http'


# ---------------------------------------------------------------------------
# 7. 树莓派实景截图发现：亮墙背景下终端左上角副标题与时钟日期几乎不可见（对比度 ~1.1:1）
# ---------------------------------------------------------------------------


@pytest.fixture(scope='module')
def qapp():
    import os
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def test_camera_stage_top_scrim_protects_header_zone_over_bright_background(qapp):
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor, QImage, QPainter
    from sideUI.terminal.widgets import CameraStage

    stage = CameraStage()
    try:
        stage._timer.stop()
        stage.set_scrim(80, 170)  # view.py 识别页实际传入的顶部 alpha
        img = QImage(320, 800, QImage.Format_RGB32)
        img.fill(QColor('#d8d4c8'))  # 实机亮墙背景色
        p = QPainter(img)
        stage._paint_scrims(p, QRectF(0, 0, 320, 800))
        p.end()
        # 副标题所在高度（y≈48px，原线性渐变衰减处背景 R 约 190+）：
        # 修复后顶部托底应使亮度显著压暗（R <= 150），为浅色文字提供足够对比底。
        r_sub = img.pixelColor(120, 48).red()
        assert r_sub <= 150, f'顶部副标题区域暗度托底不足: R={r_sub}'
        # 底部中心区域不应被顶部渐变额外污染
        assert img.pixelColor(120, 300).red() > 195
    finally:
        stage.close()
        stage.deleteLater()
        qapp.processEvents()


def test_brand_and_clock_overlay_text_have_halo_and_readable_colors(qapp):  # noqa: ARG001
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QFont, QImage, QPainter
    from PySide6.QtWidgets import QLabel
    from sideUI.terminal import widgets as wmod
    from sideUI.terminal.tokens import Metrics

    brand = wmod.BrandMark()
    brand.resize(360, 64)
    captured = []
    orig_draw = wmod._draw_with_halo

    def _spy_draw(p, rect, text, align, color, halo_alpha=190):
        captured.append((text, color.name(), color.alpha(), halo_alpha))
        return orig_draw(p, rect, text, align, color, halo_alpha)

    try:
        bimg = QImage(360, 64, QImage.Format_RGB32)
        bimg.fill(QColor('#d8d4c8'))
        with patch.object(wmod, '_draw_with_halo', side_effect=_spy_draw):
            # 通过 Qt 官方 render(QPaintDevice) 进入绘制生命周期，禁止直接调 paintEvent(None)
            brand.render(bimg)
        by_text = {t: (hex_c, a, ha) for t, hex_c, a, ha in captured}
        assert 'MULTIMODAL ACCESS TERMINAL' in by_text
        sub_hex, sub_a, sub_ha = by_text['MULTIMODAL ACCESS TERMINAL']
        theme = wmod.THEME_MANAGER.current
        assert sub_hex == QColor(theme.text_muted).name(), f'副标题未提亮为 text_muted: {sub_hex}'
        assert sub_a >= 230 and sub_ha >= 180
    finally:
        brand.close()
        brand.deleteLater()

    clock = wmod.ClockBlock()
    lbl = None
    try:
        clock.set_metrics(Metrics())
        assert isinstance(clock.time, QLabel) and isinstance(clock.date, QLabel)
        clock.tick()
        assert len(clock.time.text()) == 8 and '周' in clock.date.text()
        faint_hex = QColor(theme.text_faint).name()
        assert faint_hex not in clock.date.styleSheet(), '日期仍在使用低对比 text_faint'

        # 用 QWidget.render 渲染到带亮底色的 QImage 上：验证 4 次 Python 光晕调用 + 原生 QLabel.paintEvent
        # （Qt C++ 的 QLabel 内部绘制直接走 C++ QPainter::drawText，不经 Python 包装，因此分别断言）
        lbl = wmod._HaloLabel('TEST')
        lbl.resize(120, 32)
        lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        lbl.setFont(wmod._font(20, QFont.Weight.Bold))
        lbl.setStyleSheet('color: #ffffff;')
        real_dt = QPainter.drawText
        halo_calls = []
        super_calls = []

        def _spy_qt_draw(self_p, *args):
            halo_calls.append(args)
            return real_dt(self_p, *args)

        real_base_paint = QLabel.paintEvent

        def _spy_base_paint(self_l, ev):
            super_calls.append(self_l)
            return real_base_paint(self_l, ev)

        img = QImage(120, 32, QImage.Format_RGB32)
        img.fill(QColor('#d8d4c8'))
        with patch.object(QPainter, 'drawText', _spy_qt_draw), \
             patch.object(QLabel, 'paintEvent', _spy_base_paint):
            lbl.render(img)
        assert len(halo_calls) == 4, f'_HaloLabel 4 向光晕绘制次数异常: {len(halo_calls)}'
        assert lbl in super_calls and len(super_calls) >= 1, '未调用原生 QLabel.paintEvent'
        colors = {img.pixelColor(x, y).name() for x in range(0, 120) for y in range(0, 32)}
        assert any(QColor(c).red() > 220 for c in colors), '亮字前景缺失'
        assert any(QColor(c).red() < 110 for c in colors), '深色光晕未体现'
        assert any(QColor(c).red() > 200 for c in colors), '亮背景被错误整块填充'
    finally:
        if lbl is not None:
            lbl.close()
            lbl.deleteLater()
        clock.close()
        clock.deleteLater()
        qapp.processEvents()
