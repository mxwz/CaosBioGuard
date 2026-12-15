"""消息渲染：把模型输出的 Markdown 转成后台可直接插入的 HTML。

安全策略：先整体做 HTML 转义，再交给 Markdown 渲染，避免模型输出 ``<script>``
等标签在管理后台执行；``javascript:`` 链接统一降级为 ``#``。
"""
from __future__ import annotations

import html
import re

try:
    import markdown as _markdown
except ImportError:  # pragma: no cover - 精简部署缺库时降级为纯文本
    _markdown = None

_MD_EXTENSIONS = ['fenced_code', 'tables', 'sane_lists', 'nl2br']


def render_markdown(text: str) -> str:
    if not text:
        return ''
    escaped = html.escape(str(text), quote=False)
    if _markdown is not None:
        try:
            rendered = _markdown.markdown(escaped, extensions=_MD_EXTENSIONS)
        except Exception:
            rendered = '<p>' + escaped.replace('\n', '<br>') + '</p>'
    else:
        rendered = '<p>' + escaped.replace('\n', '<br>') + '</p>'
    rendered = re.sub(r'href\s*=\s*["\']javascript:', 'href="#"', rendered, flags=re.IGNORECASE)
    rendered = rendered.replace('<a href="', '<a target="_blank" rel="noopener noreferrer" href="')
    return rendered