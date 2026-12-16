"""AI 助手持久化层。

四类数据统一落在一个 SQLite 文件（默认 ``web_admin/data/assistant.db``）：
- ``providers``     模型提供商（Base URL / 模型 / 加密后的 API Key）；
- ``conversations`` 会话与消息（含工具调用轨迹，便于回放与审计）；
- ``mcp_servers``   外部 MCP 服务与最近一次拉取到的工具清单；
- ``settings``      界面级配置（Dify 嵌入、默认提供商等）。

设计约束：
- API Key 与 MCP Token 只以 Fernet 密文落库，读取时才解密，接口层永远返回掩码；
- 每个方法独立开连接，避免 Flask 多线程共享 sqlite 连接导致 ``check_same_thread`` 异常；
- 不依赖 Web 框架，可单独做单元测试。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # pragma: no cover - 运行环境缺库时给出明确报错
    Fernet = None
    InvalidToken = Exception


class StoreError(Exception):
    """存储层错误（含密钥不可用、数据校验失败）。"""


def _now() -> float:
    return time.time()


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _flag(value: Any, default: bool = True) -> int:
    """把 JSON 布尔、表单字符串统一成 0/1（大小写不敏感）。"""
    if value is None:
        return 1 if default else 0
    if isinstance(value, bool):
        return 1 if value else 0
    return 0 if str(value).strip().lower() in ('0', 'false', 'off', 'no', '') else 1


def _json_loads(text: Any, default: Any) -> Any:
    if not text:
        return default
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


class SecretBox:
    """复用系统加密密钥（CAOS_ENCRYPTION_KEY / [Security] EncryptionKey）加解密凭据。"""

    PREFIX = 'enc:v1:'

    def __init__(self, config_manager=None):
        self._config_manager = config_manager
        self._fernet = None
        self._lock = threading.Lock()

    def _cipher(self):
        if self._fernet is not None:
            return self._fernet
        with self._lock:
            if self._fernet is not None:
                return self._fernet
            if Fernet is None:
                raise StoreError('缺少 cryptography 依赖，无法加密保存 API Key')
            key = None
            if self._config_manager is not None:
                key = self._config_manager.get_encryption_key()
            if not key:
                raise StoreError('未配置加密密钥（CAOS_ENCRYPTION_KEY 或 [Security] EncryptionKey），拒绝明文保存 API Key')
            self._fernet = Fernet(key)
            return self._fernet

    def encrypt(self, text: str) -> str:
        if not text:
            return ''
        return self.PREFIX + self._cipher().encrypt(text.encode('utf-8')).decode('ascii')

    def decrypt(self, token: str) -> str:
        if not token:
            return ''
        if not token.startswith(self.PREFIX):
            # 兼容历史明文（手工写库），读出后由上层决定是否重新加密
            return token
        try:
            return self._cipher().decrypt(token[len(self.PREFIX):].encode('ascii')).decode('utf-8')
        except InvalidToken:
            raise StoreError('凭据解密失败：加密密钥已变更，请在「模型服务」里重新填写 API Key')

    @staticmethod
    def mask(secret: str) -> str:
        if not secret:
            return ''
        if len(secret) <= 8:
            return '****'
        return f'{secret[:3]}****{secret[-4:]}'


_SCHEMA = """
CREATE TABLE IF NOT EXISTS providers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'openai',
    base_url TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    models TEXT NOT NULL DEFAULT '[]',
    api_key TEXT NOT NULL DEFAULT '',
    temperature REAL NOT NULL DEFAULT 0.3,
    max_tokens INTEGER NOT NULL DEFAULT 2048,
    vision INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    is_default INTEGER NOT NULL DEFAULT 0,
    extra TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '新对话',
    provider_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, created_at);

CREATE TABLE IF NOT EXISTS mcp_servers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    token TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    requires_confirmation INTEGER NOT NULL DEFAULT 1,
    tools TEXT NOT NULL DEFAULT '[]',
    last_sync REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    mime TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'file',
    text TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS web_search_providers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'tavily',
    endpoint TEXT NOT NULL DEFAULT '',
    api_key TEXT NOT NULL DEFAULT '',
    max_results INTEGER NOT NULL DEFAULT 5,
    timeout INTEGER NOT NULL DEFAULT 15,
    enabled INTEGER NOT NULL DEFAULT 1,
    is_default INTEGER NOT NULL DEFAULT 0,
    extra TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""


class AssistantStore:
    """AI 助手 SQLite 存储。"""

    def __init__(self, db_path: str, config_manager=None):
        self.db_path = db_path
        self.secrets = SecretBox(config_manager)
        folder = os.path.dirname(os.path.abspath(db_path))
        if folder:
            os.makedirs(folder, exist_ok=True)
        self._init_schema()

    # ------------------------------------------------------------------
    # 基础
    # ------------------------------------------------------------------
    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript(_SCHEMA)

    # ------------------------------------------------------------------
    # 提供商
    # ------------------------------------------------------------------
    @staticmethod
    def _provider_row(row: sqlite3.Row, secret_box: SecretBox, with_key: bool = False) -> Dict[str, Any]:
        data = {
            'id': row['id'],
            'name': row['name'],
            'kind': row['kind'],
            'base_url': row['base_url'],
            'model': row['model'],
            'models': _json_loads(row['models'], []),
            'temperature': row['temperature'],
            'max_tokens': row['max_tokens'],
            'vision': bool(row['vision']),
            'enabled': bool(row['enabled']),
            'is_default': bool(row['is_default']),
            'extra': _json_loads(row['extra'], {}),
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'has_key': bool(row['api_key']),
        }
        if with_key:
            data['api_key'] = secret_box.decrypt(row['api_key'])
        else:
            try:
                data['api_key_mask'] = secret_box.mask(secret_box.decrypt(row['api_key']))
            except StoreError:
                data['api_key_mask'] = '（无法解密）'
        return data

    def list_providers(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT * FROM providers ORDER BY is_default DESC, created_at ASC'
            ).fetchall()
        return [self._provider_row(r, self.secrets) for r in rows]

    def get_provider(self, provider_id: str, with_key: bool = True) -> Optional[Dict[str, Any]]:
        if not provider_id:
            return None
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM providers WHERE id = ?', (provider_id,)).fetchone()
        if row is None:
            return None
        return self._provider_row(row, self.secrets, with_key=with_key)

    def get_default_provider(self) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                'SELECT * FROM providers WHERE enabled = 1 ORDER BY is_default DESC, created_at ASC LIMIT 1'
            ).fetchone()
        if row is None:
            return None
        return self._provider_row(row, self.secrets, with_key=True)

    def save_provider(self, data: Dict[str, Any], provider_id: str = '') -> Dict[str, Any]:
        """新增或更新提供商。``api_key`` 传空表示保留原值，传 ``-`` 表示清空。"""
        name = str(data.get('name') or '').strip()
        base_url = str(data.get('base_url') or '').strip().rstrip('/')
        model = str(data.get('model') or '').strip()
        if not name:
            raise StoreError('请填写提供商名称')
        if not base_url.lower().startswith(('http://', 'https://')):
            raise StoreError('Base URL 必须以 http:// 或 https:// 开头')
        if not model:
            raise StoreError('请填写模型名称')

        kind = str(data.get('kind') or 'openai').strip().lower()
        if kind not in ('openai', 'anthropic'):
            raise StoreError('不支持的接口类型')

        models = data.get('models') or []
        if isinstance(models, str):
            models = [m.strip() for m in models.replace('，', ',').split(',') if m.strip()]
        models = [str(m).strip() for m in models if str(m).strip()]
        if model not in models:
            models.insert(0, model)

        try:
            temperature = float(data.get('temperature', 0.3))
        except (TypeError, ValueError):
            temperature = 0.3
        temperature = min(max(temperature, 0.0), 2.0)

        try:
            max_tokens = int(data.get('max_tokens', 2048))
        except (TypeError, ValueError):
            max_tokens = 2048
        max_tokens = min(max(max_tokens, 64), 32768)

        api_key = data.get('api_key')
        is_default = _flag(data.get('is_default'), False)
        enabled = _flag(data.get('enabled'), True)

        now = _now()
        with self._connect() as conn:
            if provider_id:
                row = conn.execute('SELECT * FROM providers WHERE id = ?', (provider_id,)).fetchone()
                if row is None:
                    raise StoreError('提供商不存在')
                if api_key is None or api_key == '':
                    key_value = row['api_key']
                elif api_key == '-':
                    key_value = ''
                else:
                    key_value = self.secrets.encrypt(str(api_key).strip())
                conn.execute(
                    """UPDATE providers SET name=?, kind=?, base_url=?, model=?, models=?, api_key=?,
                       temperature=?, max_tokens=?, vision=?, enabled=?, is_default=?, extra=?, updated_at=?
                       WHERE id=?""",
                    (name, kind, base_url, model, json.dumps(models, ensure_ascii=False),
                     key_value, temperature, max_tokens,
                     _flag(data.get('vision'), True), enabled, is_default,
                     json.dumps(data.get('extra') or {}, ensure_ascii=False), now, provider_id),
                )
            else:
                provider_id = _new_id()
                key_value = self.secrets.encrypt(str(api_key).strip()) if api_key and api_key != '-' else ''
                conn.execute(
                    """INSERT INTO providers (id, name, kind, base_url, model, models, api_key,
                       temperature, max_tokens, vision, enabled, is_default, extra, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (provider_id, name, kind, base_url, model, json.dumps(models, ensure_ascii=False),
                     key_value, temperature, max_tokens, _flag(data.get('vision'), True),
                     enabled, is_default, json.dumps(data.get('extra') or {}, ensure_ascii=False),
                     now, now),
                )
            if is_default:
                conn.execute('UPDATE providers SET is_default = 0 WHERE id <> ?', (provider_id,))
        return self.get_provider(provider_id, with_key=False) or {}

    def delete_provider(self, provider_id: str) -> None:
        with self._connect() as conn:
            conn.execute('DELETE FROM providers WHERE id = ?', (provider_id,))

    def merge_provider_extra(self, provider_id: str, patch: Dict[str, Any]) -> None:
        """合并提供商 extra 字段（余额缓存、最近一次探测结果等）。"""
        if not provider_id or not isinstance(patch, dict):
            return
        with self._connect() as conn:
            row = conn.execute('SELECT extra FROM providers WHERE id = ?', (provider_id,)).fetchone()
            if row is None:
                return
            extra = _json_loads(row['extra'], {})
            if not isinstance(extra, dict):
                extra = {}
            extra.update(patch)
            conn.execute(
                'UPDATE providers SET extra = ?, updated_at = ? WHERE id = ?',
                (json.dumps(extra, ensure_ascii=False), _now(), provider_id),
            )

    def set_default_provider(self, provider_id: str) -> None:
        with self._connect() as conn:
            conn.execute('UPDATE providers SET is_default = 0')
            conn.execute('UPDATE providers SET is_default = 1 WHERE id = ?', (provider_id,))

    # ------------------------------------------------------------------
    # 联网搜索源
    # ------------------------------------------------------------------
    @staticmethod
    def _search_row(row: sqlite3.Row, secret_box: SecretBox, with_key: bool = False) -> Dict[str, Any]:
        data = {
            'id': row['id'],
            'name': row['name'],
            'provider': row['provider'],
            'endpoint': row['endpoint'],
            'max_results': row['max_results'],
            'timeout': row['timeout'],
            'enabled': bool(row['enabled']),
            'is_default': bool(row['is_default']),
            'extra': _json_loads(row['extra'], {}),
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'has_key': bool(row['api_key']),
        }
        if with_key:
            data['api_key'] = secret_box.decrypt(row['api_key'])
        else:
            try:
                data['api_key_mask'] = secret_box.mask(secret_box.decrypt(row['api_key']))
            except StoreError:
                data['api_key_mask'] = '（无法解密）'
        return data

    def list_web_search_providers(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT * FROM web_search_providers ORDER BY is_default DESC, created_at ASC'
            ).fetchall()
        return [self._search_row(r, self.secrets) for r in rows]

    def get_web_search_provider(self, provider_id: str, with_key: bool = True) -> Optional[Dict[str, Any]]:
        if not provider_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                'SELECT * FROM web_search_providers WHERE id = ?', (provider_id,)
            ).fetchone()
        if row is None:
            return None
        return self._search_row(row, self.secrets, with_key=with_key)

    def get_default_web_search_provider(self, with_key: bool = True) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                'SELECT * FROM web_search_providers WHERE enabled = 1 '
                'ORDER BY is_default DESC, created_at ASC LIMIT 1'
            ).fetchone()
        if row is None:
            return None
        return self._search_row(row, self.secrets, with_key=with_key)

    def save_web_search_provider(self, data: Dict[str, Any], provider_id: str = '') -> Dict[str, Any]:
        """新增/更新搜索源；``api_key`` 留空保留原值，``-`` 表示清空。"""
        name = str(data.get('name') or '').strip()
        provider = str(data.get('provider') or 'tavily').strip().lower()
        if not name:
            raise StoreError('请填写搜索源名称')
        if provider not in ('tavily', 'bocha', 'custom'):
            raise StoreError('不支持的搜索源类型')
        endpoint = str(data.get('endpoint') or '').strip().rstrip('/')
        if endpoint and not endpoint.lower().startswith(('http://', 'https://')):
            raise StoreError('搜索端点必须以 http:// 或 https:// 开头')
        api_key = data.get('api_key')
        try:
            max_results = int(data.get('max_results', 5))
        except (TypeError, ValueError):
            max_results = 5
        max_results = min(max(max_results, 1), 20)
        try:
            timeout = int(data.get('timeout', 15))
        except (TypeError, ValueError):
            timeout = 15
        timeout = min(max(timeout, 5), 60)
        enabled = _flag(data.get('enabled'), True)
        is_default = _flag(data.get('is_default'), False)
        extra = data.get('extra') if isinstance(data.get('extra'), dict) else {}
        now = _now()
        with self._connect() as conn:
            if provider_id:
                row = conn.execute(
                    'SELECT * FROM web_search_providers WHERE id = ?', (provider_id,)
                ).fetchone()
                if row is None:
                    raise StoreError('搜索源不存在')
                if api_key is None or api_key == '':
                    key_value = row['api_key']
                elif api_key == '-':
                    key_value = ''
                else:
                    key_value = self.secrets.encrypt(str(api_key).strip())
                conn.execute(
                    """UPDATE web_search_providers SET name=?, provider=?, endpoint=?, api_key=?,
                       max_results=?, timeout=?, enabled=?, is_default=?, extra=?, updated_at=?
                       WHERE id=?""",
                    (name, provider, endpoint, key_value, max_results, timeout,
                     enabled, is_default, json.dumps(extra, ensure_ascii=False), now, provider_id),
                )
            else:
                provider_id = _new_id()
                key_value = self.secrets.encrypt(str(api_key).strip()) if api_key and api_key != '-' else ''
                conn.execute(
                    """INSERT INTO web_search_providers
                       (id, name, provider, endpoint, api_key, max_results, timeout,
                        enabled, is_default, extra, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (provider_id, name, provider, endpoint, key_value, max_results, timeout,
                     enabled, is_default, json.dumps(extra, ensure_ascii=False), now, now),
                )
            if is_default:
                conn.execute('UPDATE web_search_providers SET is_default = 0 WHERE id <> ?', (provider_id,))
        return self.get_web_search_provider(provider_id, with_key=False) or {}

    def delete_web_search_provider(self, provider_id: str) -> None:
        with self._connect() as conn:
            conn.execute('DELETE FROM web_search_providers WHERE id = ?', (provider_id,))

    def set_default_web_search_provider(self, provider_id: str) -> None:
        with self._connect() as conn:
            conn.execute('UPDATE web_search_providers SET is_default = 0')
            conn.execute('UPDATE web_search_providers SET is_default = 1 WHERE id = ?', (provider_id,))

    def merge_web_search_extra(self, provider_id: str, patch: Dict[str, Any]) -> None:
        if not provider_id or not isinstance(patch, dict):
            return
        with self._connect() as conn:
            row = conn.execute(
                'SELECT extra FROM web_search_providers WHERE id = ?', (provider_id,)
            ).fetchone()
            if row is None:
                return
            extra = _json_loads(row['extra'], {})
            if not isinstance(extra, dict):
                extra = {}
            extra.update(patch)
            conn.execute(
                'UPDATE web_search_providers SET extra = ?, updated_at = ? WHERE id = ?',
                (json.dumps(extra, ensure_ascii=False), _now(), provider_id),
            )

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------
    def list_conversations(self, limit: int = 80, query: str = '') -> List[Dict[str, Any]]:
        keyword = (query or '').strip()
        with self._connect() as conn:
            if keyword:
                escaped = keyword.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                rows = conn.execute(
                    """SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
                       FROM conversations c
                       WHERE c.title LIKE ? ESCAPE '\\'
                       ORDER BY c.updated_at DESC LIMIT ?""",
                    (f'%{escaped}%', int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
                       FROM conversations c ORDER BY c.updated_at DESC LIMIT ?""",
                    (int(limit),),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_conversation(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM conversations WHERE id = ?', (conversation_id,)).fetchone()
        return dict(row) if row else None

    def create_conversation(self, title: str = '新对话', provider_id: str = '', model: str = '') -> Dict[str, Any]:
        conversation_id = _new_id()
        now = _now()
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO conversations (id, title, provider_id, model, created_at, updated_at) VALUES (?,?,?,?,?,?)',
                (conversation_id, title or '新对话', provider_id or '', model or '', now, now),
            )
        return self.get_conversation(conversation_id) or {}

    def rename_conversation(self, conversation_id: str, title: str) -> None:
        title = (title or '').strip()[:80] or '新对话'
        with self._connect() as conn:
            conn.execute(
                'UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?',
                (title, _now(), conversation_id),
            )

    def touch_conversation(self, conversation_id: str, provider_id: str = '', model: str = '') -> None:
        with self._connect() as conn:
            if provider_id or model:
                conn.execute(
                    'UPDATE conversations SET updated_at = ?, provider_id = ?, model = ? WHERE id = ?',
                    (_now(), provider_id, model, conversation_id),
                )
            else:
                conn.execute('UPDATE conversations SET updated_at = ? WHERE id = ?', (_now(), conversation_id))

    def delete_conversation(self, conversation_id: str) -> None:
        with self._connect() as conn:
            conn.execute('DELETE FROM messages WHERE conversation_id = ?', (conversation_id,))
            conn.execute('DELETE FROM conversations WHERE id = ?', (conversation_id,))

    # ------------------------------------------------------------------
    # 消息
    # ------------------------------------------------------------------
    def add_message(self, conversation_id: str, role: str, content: str,
                    meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        message_id = _new_id()
        now = _now()
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO messages (id, conversation_id, role, content, meta, created_at) VALUES (?,?,?,?,?,?)',
                (message_id, conversation_id, role, content or '',
                 json.dumps(meta or {}, ensure_ascii=False), now),
            )
        return self.get_message(message_id) or {}

    def get_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM messages WHERE id = ?', (message_id,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        data['meta'] = _json_loads(data.get('meta'), {})
        return data

    def update_message(self, message_id: str, content: Optional[str] = None,
                       meta: Optional[Dict[str, Any]] = None) -> None:
        sets = []
        values: List[Any] = []
        if content is not None:
            sets.append('content = ?')
            values.append(content)
        if meta is not None:
            sets.append('meta = ?')
            values.append(json.dumps(meta, ensure_ascii=False))
        if not sets:
            return
        values.append(message_id)
        with self._connect() as conn:
            conn.execute(f'UPDATE messages SET {", ".join(sets)} WHERE id = ?', values)

    def list_messages(self, conversation_id: str, limit: int = 400) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at ASC, rowid ASC LIMIT ?',
                (conversation_id, int(limit)),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item['meta'] = _json_loads(item.get('meta'), {})
            result.append(item)
        return result

    def count_messages(self, conversation_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                'SELECT COUNT(*) AS c FROM messages WHERE conversation_id = ?', (conversation_id,)
            ).fetchone()
        return int(row['c']) if row else 0

    def delete_message(self, message_id: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute('DELETE FROM messages WHERE id = ?', (message_id,))
            return cursor.rowcount > 0

    def clear_messages(self, conversation_id: str) -> int:
        """清空会话内的全部消息（保留会话本身）。"""
        with self._connect() as conn:
            cursor = conn.execute('DELETE FROM messages WHERE conversation_id = ?', (conversation_id,))
            conn.execute('UPDATE conversations SET updated_at = ? WHERE id = ?', (_now(), conversation_id))
            return cursor.rowcount

    # ------------------------------------------------------------------
    # MCP 服务
    # ------------------------------------------------------------------
    def list_mcp_servers(self, with_token: bool = False) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM mcp_servers ORDER BY created_at ASC').fetchall()
        result = []
        for row in rows:
            item = {
                'id': row['id'],
                'name': row['name'],
                'url': row['url'],
                'enabled': bool(row['enabled']),
                'requires_confirmation': bool(row['requires_confirmation']),
                'tools': _json_loads(row['tools'], []),
                'last_sync': row['last_sync'],
                'last_error': row['last_error'],
                'has_token': bool(row['token']),
                'created_at': row['created_at'],
                'updated_at': row['updated_at'],
            }
            if with_token:
                item['token'] = self.secrets.decrypt(row['token'])
            result.append(item)
        return result

    def get_mcp_server(self, server_id: str, with_token: bool = True) -> Optional[Dict[str, Any]]:
        for item in self.list_mcp_servers(with_token=with_token):
            if item['id'] == server_id:
                return item
        return None

    def save_mcp_server(self, data: Dict[str, Any], server_id: str = '') -> Dict[str, Any]:
        name = str(data.get('name') or '').strip()
        url = str(data.get('url') or '').strip()
        if not name:
            raise StoreError('请填写 MCP 服务名称')
        if not url.lower().startswith(('http://', 'https://')):
            raise StoreError('MCP 地址必须以 http:// 或 https:// 开头')
        token = data.get('token')
        enabled = _flag(data.get('enabled'), True)
        confirm = _flag(data.get('requires_confirmation'), True)
        now = _now()
        with self._connect() as conn:
            if server_id:
                row = conn.execute('SELECT * FROM mcp_servers WHERE id = ?', (server_id,)).fetchone()
                if row is None:
                    raise StoreError('MCP 服务不存在')
                if token is None or token == '':
                    token_value = row['token']
                elif token == '-':
                    token_value = ''
                else:
                    token_value = self.secrets.encrypt(str(token).strip())
                conn.execute(
                    """UPDATE mcp_servers SET name=?, url=?, token=?, enabled=?, requires_confirmation=?, updated_at=?
                       WHERE id=?""",
                    (name, url, token_value, enabled, confirm, now, server_id),
                )
            else:
                server_id = _new_id()
                token_value = self.secrets.encrypt(str(token).strip()) if token and token != '-' else ''
                conn.execute(
                    """INSERT INTO mcp_servers (id, name, url, token, enabled, requires_confirmation,
                       tools, last_sync, last_error, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,'[]',0,'',?,?)""",
                    (server_id, name, url, token_value, enabled, confirm, now, now),
                )
        return self.get_mcp_server(server_id, with_token=False) or {}

    def delete_mcp_server(self, server_id: str) -> None:
        with self._connect() as conn:
            conn.execute('DELETE FROM mcp_servers WHERE id = ?', (server_id,))

    def save_mcp_tools(self, server_id: str, tools: List[Dict[str, Any]], error: str = '') -> None:
        with self._connect() as conn:
            conn.execute(
                'UPDATE mcp_servers SET tools = ?, last_sync = ?, last_error = ?, updated_at = ? WHERE id = ?',
                (json.dumps(tools, ensure_ascii=False), _now(), error or '', _now(), server_id),
            )

    # ------------------------------------------------------------------
    # 上传附件
    # ------------------------------------------------------------------
    def add_upload(self, name: str, path: str, mime: str, size: int, kind: str, text: str = '') -> Dict[str, Any]:
        upload_id = _new_id()
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO uploads (id, name, path, mime, size, kind, text, created_at) VALUES (?,?,?,?,?,?,?,?)',
                (upload_id, name, path, mime, size, kind, text or '', _now()),
            )
        return self.get_upload(upload_id) or {}

    def get_upload(self, upload_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM uploads WHERE id = ?', (upload_id,)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # 通用设置（Dify 嵌入等）
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
        if row is None:
            return default
        return _json_loads(row['value'], default)

    def set_setting(self, key: str, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO settings (key, value) VALUES (?, ?) '
                'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                (key, payload),
            )