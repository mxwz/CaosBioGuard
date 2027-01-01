"""云端/本机健康检查：磁盘、运行时存储、日志错误突增检测。

慢循环按 ``health_interval_seconds`` 调用 :class:`HealthMonitor`；异常会作为
``health.*`` 事件投递给认知运行时（可被常设规则/通知升级消费），同时把最近一次
健康快照写入 ``mind_settings.last_health`` 供页面与指标接口展示。
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import time
from typing import Any, Dict, List, Optional

from . import qt_bridge

logger = logging.getLogger('mind.health')

_ERROR_RE = re.compile(r'\b(ERROR|CRITICAL)\b')
_MIN_FREE_BYTES = 200 * 1024 * 1024
_MIN_FREE_RATIO = 0.05


class HealthMonitor:
    def __init__(self, service: Any, base_dir: str = '', clock: Optional[Any] = None) -> None:
        self.service = service
        self.base_dir = base_dir or getattr(service, 'base_dir', '') or os.getcwd()
        self._clock = clock or getattr(service, '_clock', time.time)

    # ------------------------------------------------------------------
    # 调度
    # ------------------------------------------------------------------
    def maybe_run(self, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        now = float(now if now is not None else self._clock())
        interval = float(self.service._get('health_interval_seconds') or 300)
        last = float(self.service.store.get_setting('last_health_at', 0) or 0)
        if last and 0 < last <= now and now - last < max(10.0, interval):
            return None
        result = self.run(now)
        self.service.store.set_setting('last_health_at', now, now=now)
        self.service.store.set_setting('last_health', result, now=now)
        return result

    def log_dir(self) -> str:
        env_dir = os.environ.get('CAOS_MIND_LOG_DIR', '').strip()
        candidates = [env_dir] if env_dir else []
        candidates += [
            os.path.join(self.base_dir, 'logs'),
            os.path.join(self.base_dir, 'web_admin', 'logs'),
        ]
        for candidate in candidates:
            if candidate and os.path.isdir(candidate):
                return candidate
        return candidates[0] if candidates else os.path.join(self.base_dir, 'logs')

    # ------------------------------------------------------------------
    # 实际检查
    # ------------------------------------------------------------------
    def run(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else self._clock())
        anomalies: List[Dict[str, Any]] = []
        # 1) 存储可用性
        store_ok = True
        store_error = ''
        store_stats: Dict[str, Any] = {}
        try:
            store_stats = self.service.store.stats(now=now)
        except Exception as exc:  # noqa: BLE001
            store_ok = False
            store_error = str(exc)[:200]
            anomalies.append({'kind': 'store_error', 'detail': store_error})
            try:
                self.service.ingest(
                    'system.error',
                    {'component': 'mind_store', 'detail': store_error, 'kind': 'store_error'},
                    node='cloud', source='health',
                    ts=now, dedupe_key=f'health:store:{int(now // 300)}',
                )
            except Exception:  # noqa: BLE001
                logger.warning('投递存储异常事件失败', exc_info=True)

        # 2) 磁盘空间
        disk: Dict[str, Any] = {}
        try:
            usage = shutil.disk_usage(self.base_dir if os.path.isdir(self.base_dir) else os.getcwd())
            free_bytes = int(usage.free)
            total_bytes = int(usage.total) or 1
            free_ratio = round(free_bytes / total_bytes, 4)
            disk = {
                'path': self.base_dir, 'free_bytes': free_bytes,
                'total_bytes': total_bytes, 'free_ratio': free_ratio,
                'low': bool(free_bytes < _MIN_FREE_BYTES or free_ratio < _MIN_FREE_RATIO),
            }
            if disk['low']:
                anomalies.append({'kind': 'disk_low', 'detail': f'磁盘剩余 {free_ratio:.1%}', **disk})
                try:
                    self.service.ingest(
                        'health.disk_low',
                        {'path': self.base_dir, 'free_bytes': free_bytes,
                         'free_ratio': free_ratio},
                        node='cloud', source='health',
                        ts=now, dedupe_key=f'health:disk:{int(now // 3600)}',
                    )
                except Exception:  # noqa: BLE001
                    logger.warning('投递磁盘告警事件失败', exc_info=True)
        except Exception as exc:  # noqa: BLE001
            disk = {'error': str(exc)[:160]}

        # 3) 日志 ERROR/CRITICAL 突增（逐文件追加偏移，避免每次全量扫描）
        log_summary, log_anomalies = self._check_logs(now)
        anomalies.extend(log_anomalies)
        for item in log_anomalies:
            try:
                self.service.ingest(
                    'health.log_error_spike', item,
                    node='cloud', source='health', ts=now,
                    dedupe_key=f"health:log:{item.get('file')}:{int(now // 600)}",
                )
            except Exception:  # noqa: BLE001
                logger.warning('投递日志突增事件失败', exc_info=True)

        recordings: Dict[str, Any] = {}
        try:
            recordings = self.service.actions.cleanup_retained_recordings(now)
        except Exception as exc:  # noqa: BLE001
            logger.warning('清理过期现场录音失败：%s', exc)
            recordings = {'error': str(exc)[:120]}
        return {
            'ts': now, 'ok': not anomalies, 'anomalies': anomalies,
            'store': {'ok': store_ok, 'error': store_error,
                      'events': store_stats.get('events'), 'memories': store_stats.get('memories')},
            'disk': disk, 'logs': log_summary, 'recordings': recordings,
        }

    def _check_logs(self, now: float) -> tuple[Dict[str, Any], List[Dict[str, Any]]]:
        directory = self.log_dir()
        threshold = max(5, int(self.service._get('log_error_threshold') or 20))
        summary: Dict[str, Any] = {'dir': directory, 'files': 0, 'new_errors': 0, 'threshold': threshold}
        anomalies: List[Dict[str, Any]] = []
        if not directory or not os.path.isdir(directory):
            return summary, anomalies
        cursors = self.service.store.get_setting('log_error_cursors', {})
        if not isinstance(cursors, dict):
            cursors = {}
        try:
            names = sorted(f for f in os.listdir(directory)
                           if f.endswith('.log') or f.endswith('.log.1'))
        except OSError:
            return summary, anomalies
        changed = False
        for name in names[:60]:
            path = os.path.join(directory, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            summary['files'] += 1
            prev = cursors.get(path) if isinstance(cursors.get(path), dict) else {}
            offset = int(prev.get('offset', 0) or 0)
            errors = int(prev.get('errors', 0) or 0)
            if size < offset:
                offset, errors = 0, 0
            if size > offset:
                try:
                    with open(path, 'rb') as fh:
                        fh.seek(offset)
                        chunk = fh.read(min(size - offset, 2 * 1024 * 1024))
                except OSError:
                    chunk = b''
                text = chunk.decode('utf-8', 'replace')
                new_errors = len(_ERROR_RE.findall(text))
                if new_errors:
                    errors += new_errors
                    summary['new_errors'] += new_errors
                offset = offset + len(chunk)
                cursors[path] = {'offset': offset, 'errors': errors, 'updated_at': now}
                changed = True
            if errors >= threshold:
                anomalies.append({'kind': 'log_error_spike', 'file': name, 'errors': errors,
                                  'threshold': threshold, 'dir': directory})
                cursors[path] = {'offset': offset, 'errors': 0, 'updated_at': now}
                changed = True
        if len(cursors) > 120:
            cursors = dict(sorted(cursors.items(), key=lambda kv: float((kv[1] or {}).get('updated_at') or 0))[-120:])
            changed = True
        if changed:
            self.service.store.set_setting('log_error_cursors', cursors, now=now)
        return summary, anomalies

    # ------------------------------------------------------------------
    # 边缘 Qt 旁路事件
    # ------------------------------------------------------------------
    def drain_qt(self, now: Optional[float] = None) -> Dict[str, Any]:
        if not bool(self.service._get('qt_events_enabled')):
            return {'skipped': True}
        try:
            return qt_bridge.drain_qt_events(self.service)
        except Exception:  # noqa: BLE001
            logger.warning('消费 Qt 旁路事件失败', exc_info=True)
            return {'error': 'failed'}
