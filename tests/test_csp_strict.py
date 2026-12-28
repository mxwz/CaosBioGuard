"""严格 script-src CSP 改造回归测试（v0.10.18-dev）。

覆盖：
1. 所有 HTML 模板无内联 <script>、无内联 on* 事件属性，Jinja 语法可解析；
2. CSP 响应头默认 script-src 'self'（不含 unsafe-inline / unsafe-eval），并可通过开关一键回退；
3. 外置 page JS 文件真实存在、通过 node --check 语法检查、无 eval/new Function/内联事件字符串；
4. data-ca-click / data-ca-change / data-ca-submit 动作全部在 csp_actions.js 显式注册（不用 eval 解析代码）；
5. 使用真实 Flask test_client 渲染在线页面，逐页验证 CSP 头与 <script src> data-* 引导参数契约闭合。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_ADMIN = REPO_ROOT / 'web_admin'
TPL_DIR = WEB_ADMIN / 'templates'
JS_DIR = WEB_ADMIN / 'static' / 'js'
for p in (str(REPO_ROOT), str(WEB_ADMIN)):
    if p not in sys.path:
        sys.path.insert(0, p)

EVENT_ATTR_NAMES = {
    'onclick', 'onchange', 'onsubmit', 'onerror', 'onload', 'oninput', 'oninput',
    'onmouseover', 'onmouseout', 'onkeyup', 'onkeydown', 'onblur', 'onfocus',
}


class _CSPHTMLAuditParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.script_tags = []
        self.inline_scripts = []
        self.bad_event_attrs = []
        self.ca_actions = set()
        self.external_srcs = []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == 'script':
            self.script_tags.append(d)
            if not d.get('src'):
                self.inline_scripts.append(d)
        for k, v in attrs:
            kl = k.lower()
            if kl in EVENT_ATTR_NAMES:
                self.bad_event_attrs.append((tag, kl, (v or '')[:80]))
        for attr, kind in (('data-ca-click', 'click'), ('data-ca-change', 'change'), ('data-ca-submit', 'submit')):
            if d.get(attr):
                self.ca_actions.add(d[attr])


def _registered_action_keys() -> set[str]:
    text = (JS_DIR / 'csp_actions.js').read_text(encoding='utf-8')
    return set(re.findall(r"^\s*'([^']+)'\s*:\s*function\s*\(", text, flags=re.M))


def _script_dataset_keys(js_text: str) -> set[str]:
    """Return required HTML data-* attribute names referenced by the JS."""
    keys = {f'data-{k}' for k in re.findall(r"__J_[0-9a-f]+\('([^']+)'\)", js_text)}
    for camel in re.findall(r'__DS_[0-9a-f]+\.([A-Za-z][A-Za-z0-9]*)', js_text):
        kebab = re.sub(r'(?<!^)(?=[A-Z])', '-', camel).lower()
        keys.add(f'data-{kebab}')
    return keys


def _parse_script_src_pages(js_pages_dir: Path):
    return sorted(p for p in js_pages_dir.glob('*.js'))


def test_all_templates_free_of_inline_scripts_and_handlers():
    import jinja2

    env = jinja2.Environment(autoescape=True)
    templates = sorted(TPL_DIR.rglob('*.html'))
    assert len(templates) >= 30
    for p in templates:
        text = p.read_text(encoding='utf-8')
        env.parse(text)  # 语法错误直接抛异常
        parser = _CSPHTMLAuditParser()
        parser.feed(text)
        assert not parser.inline_scripts, f'{p.name} 仍有内联 <script>'
        assert not parser.bad_event_attrs, f'{p.name} 仍有内联事件: {parser.bad_event_attrs}'


def test_csp_header_strict_and_rollback(monkeypatch):
    import app as web_app

    monkeypatch.setenv('CAOS_STRICT_CSP', '1')
    with web_app.app.test_request_context('/'):
        resp = web_app._apply_cors_policy(web_app.app.response_class(''))
    csp = resp.headers['Content-Security-Policy']
    directives = {part.split()[0]: part.split()[1:] for part in csp.split(';') if part.strip()}
    assert directives.get('script-src') == ["'self'"], f'script-src 非严格白名单: {directives}'
    assert 'unsafe-inline' not in directives['script-src'] and 'unsafe-eval' not in directives['script-src']
    assert 'unsafe-eval' not in directives.get('default-src', [])
    assert directives.get('object-src') == ["'none'"]
    assert directives.get('frame-ancestors') == ["'self'"]

    # 一键回退开关（环境变量）
    monkeypatch.setenv('CAOS_STRICT_CSP', '0')
    with web_app.app.test_request_context('/'):
        resp2 = web_app._apply_cors_policy(web_app.app.response_class(''))
    assert resp2.headers['Content-Security-Policy'] == "frame-ancestors 'self'"

    # cloud.ini [Security] strict_csp = false 回退（走配置管理器路径）
    monkeypatch.delenv('CAOS_STRICT_CSP')
    web_app._STRICT_CSP_CACHE['at'] = 0.0
    monkeypatch.setattr(
        web_app.config_manager,
        'get_section',
        lambda name: {'strict_csp': 'false'} if name == 'Security' else {},
        raising=False,
    )
    with web_app.app.test_request_context('/'):
        resp3 = web_app._apply_cors_policy(web_app.app.response_class(''))
    assert resp3.headers['Content-Security-Policy'] == "frame-ancestors 'self'"
    web_app._STRICT_CSP_CACHE['at'] = 0.0


def test_extracted_js_syntax_and_no_eval_or_inline_attrs():
    node = shutil.which('node')
    js_files = _parse_script_src_pages(JS_DIR / 'pages') + [JS_DIR / 'csp_actions.js']
    assert len(js_files) >= 30
    for f in js_files:
        txt = f.read_text(encoding='utf-8')
        assert 'eval(' not in txt and 'new Function(' not in txt, f'{f.name} 包含 eval/new Function'
        assert not re.search(r'(?<=[\s])on(?:click|change|submit|error)\s*=\s*["\']', txt, re.I), f'{f.name} 包含内联事件字符串'
        assert 'javascript:' not in txt
        if node:
            r = subprocess.run([node, '--check', str(f)], capture_output=True, text=True, timeout=20)
            assert r.returncode == 0, f'{f.name} node --check 失败: {r.stderr}'


def test_all_ca_action_attributes_registered_in_dispatcher():
    registered = _registered_action_keys()
    assert 'confirmMsg' in registered and 'viewDetailsUser' in registered
    used = set()
    for p in TPL_DIR.rglob('*.html'):
        parser = _CSPHTMLAuditParser()
        parser.feed(p.read_text(encoding='utf-8'))
        used |= parser.ca_actions
    # 动态 innerHTML 里的 data-ca-change="..." / data-ca-click="..."
    for f in (JS_DIR / 'pages').glob('*.js'):
        txt = f.read_text(encoding='utf-8')
        used |= set(re.findall(r'data-ca-(?:click|change|submit)="([A-Za-z0-9_]+)"', txt))
    missing = used - registered
    assert not missing, f'存在未在 csp_actions.js 注册的动作: {missing}'


LIVE_PAGE_URLS = [
    '/login',
    '/',
    '/ai_assistant',
    '/agent_reports',
    '/statistics',
    '/device_management',
    '/run_logs',
    '/features',
    '/feature_compare',
    '/modality_availability',
    '/records',
    '/agents',
    '/models/providers',
    '/models/services',
    '/models/search',
    '/models/dify',
    '/models/tools',
    '/settings/general',
    '/settings/enums',
    '/settings/business_templates',
    '/settings/conflicts',
    '/settings/database',
    '/settings/storage',
    '/settings/security',
    '/settings/notify',
    '/settings/about',
]


@pytest.mark.parametrize('url', LIVE_PAGE_URLS)
def test_live_pages_render_strict_csp_clean(url, monkeypatch):
    import app as web_app

    monkeypatch.setenv('CAOS_STRICT_CSP', '1')
    client = web_app.app.test_client()
    is_login = (url == '/login')
    if not is_login:
        with client.session_transaction() as s:
            s['logged_in'] = True
            s['user'] = 'admin'
            s['last_active'] = time.time()
            s.permanent = True

    resp = client.get(url, follow_redirects=False)
    assert resp.status_code == 200, f'{url} 未返回 200 HTML（status={resp.status_code}, location={resp.headers.get("Location")}）'
    assert 'text/html' in resp.content_type

    csp = resp.headers.get('Content-Security-Policy', '')
    directives = {part.split()[0]: part.split()[1:] for part in csp.split(';') if part.strip()}
    assert directives.get('script-src') == ["'self'"], f'{url} script-src 非严格: {csp}'

    html = resp.get_data(as_text=True)
    parser = _CSPHTMLAuditParser()
    parser.feed(html)
    assert not parser.inline_scripts, f'{url} 渲染后仍含内联 <script>: {parser.inline_scripts}'
    assert not parser.bad_event_attrs, f'{url} 渲染后仍含内联事件属性: {parser.bad_event_attrs[:5]}'

    registered = _registered_action_keys()
    missing_actions = parser.ca_actions - registered
    assert not missing_actions, f'{url} 含未注册动作: {missing_actions}'

    page_scripts_checked = 0
    for sc in parser.script_tags:
        src = sc.get('src') or ''
        assert src, f'{url} 存在无 src 的 script'
        if '/static/js/pages/' not in src:
            continue
        rel = src.split('/static/', 1)[1].split('?', 1)[0]
        js_path = WEB_ADMIN / 'static' / rel
        assert js_path.is_file(), f'{url} 引用的页面脚本不存在: {src}'
        required_keys = _script_dataset_keys(js_path.read_text(encoding='utf-8'))
        for rk in sorted(required_keys):
            assert rk in sc and sc[rk] is not None, f'{url} <script {src}> 缺少引导属性 {rk}'
        page_scripts_checked += 1



def test_helper_identifiers_unique_across_scripts():
    """Ensure no two externalized scripts declare the same top-level config helper const name."""
    ds_names = []
    j_names = []
    for f in (JS_DIR / 'pages').glob('*.js'):
        txt = f.read_text(encoding='utf-8')
        ds_names.extend(re.findall(r'^const\s+(__DS_[0-9a-f]+)\s*=', txt, flags=re.M))
        j_names.extend(re.findall(r'^function\s+(__J_[0-9a-f]+)\s*\(', txt, flags=re.M))
    assert len(ds_names) == len(set(ds_names)), 'Duplicate __DS_xxx const helper names would cause SyntaxError'
    assert len(j_names) == len(set(j_names)), 'Duplicate __J_xxx function helper names found'


def test_script_dataset_helpers_unique_per_file():
    """Guard against duplicate top-level const names across pages (layout_onboarding + page script)."""
    pages_dir = REPO_ROOT / 'web_admin' / 'static' / 'js' / 'pages'
    helpers = set()
    for f in sorted(pages_dir.glob('*.js')):
        text = f.read_text(encoding='utf-8')
        for m in re.finditer(r'\bconst\s+(__DS_[0-9a-f]{8})\b', text):
            assert m.group(1) not in helpers, f'duplicate helper {m.group(1)} in {f.name}'
            helpers.add(m.group(1))
    assert helpers
