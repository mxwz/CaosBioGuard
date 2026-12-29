"""生物特征注册 + 原始样本版本落盘的一致性保障（写前快照、失败精确回滚）。

背景：
- ``BioTemplateStore.save`` 与 ``CaptureRepository.save_capture`` 分别在不同 SQLite
  文件中独立提交事务；``save_capture`` 内部先 ``conn.commit()`` 再 ``get_version``
  校验，若后者失败，新模板和已提交的 version=1 原始样本都可能残留在库里。
- 本模块在写入前对 ``(subject, modality, device_id)`` 下的 ``bio_templates`` 与
  ``bio_capture_versions`` 做**原始行级快照**（保留原 ``id``、密文 BLOB、时间戳、激活态），
  任一步失败即在各自数据库的**单事务**内删净当前行并原样插回快照行，恢复到写入前状态，
  不产生多余模板行或脏激活版本。

该封装同时被 Web ``/api/biometrics/enroll`` 与边缘 terminal 管理台录入调用，保证端云一致。
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional, Sequence

# 同进程内同一模态录入事务串行化，避免两个并发录入互相覆盖对方快照后误回滚
_ENROLL_TX_LOCK = threading.RLock()

_TEMPLATE_COLS = ('id', 'subject', 'modality', 'device_id', 'backend', 'template', 'quality',
                  'digest', 'version', 'meta', 'created_at', 'updated_at')
_CAPTURE_COLS = ('id', 'subject', 'modality', 'device_id', 'version', 'is_active', 'image',
                 'image_mime', 'template', 'quality', 'digest', 'meta', 'created_at', 'updated_at')


def snapshot_enrollment(store: Any, capture_repo: Any, subject: str, modality: str,
                        device_id: str) -> Dict[str, Any]:
    with store._lock, store._conn() as conn:
        trows = [dict(r) for r in conn.execute(
            'SELECT * FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
            (subject, modality, device_id),
        ).fetchall()]
    crows: List[Dict[str, Any]] = []
    if capture_repo is not None:
        with capture_repo._lock, capture_repo._conn() as conn:
            crows = [dict(r) for r in conn.execute(
                'SELECT * FROM bio_capture_versions WHERE subject=? AND modality=? AND device_id=?',
                (subject, modality, device_id),
            ).fetchall()]
    return {'templates': trows, 'captures': crows}


def _restore_rows(repo: Any, table: str, cols: Sequence[str], rows: List[Dict[str, Any]],
                  subject: str, modality: str, device_id: str) -> None:
    placeholders = ','.join('?' for _ in cols)
    col_sql = ','.join(cols)
    with repo._lock, repo._conn() as conn:
        conn.execute(f'DELETE FROM {table} WHERE subject=? AND modality=? AND device_id=?',
                     (subject, modality, device_id))
        for r in rows:
            conn.execute(
                f'INSERT INTO {table} ({col_sql}) VALUES ({placeholders})',
                tuple(r.get(c) for c in cols),
            )
        conn.commit()


def restore_enrollment(store: Any, capture_repo: Any, subject: str, modality: str,
                       device_id: str, snap: Dict[str, Any]) -> None:
    _restore_rows(store, 'bio_templates', _TEMPLATE_COLS, snap.get('templates') or [],
                  subject, modality, device_id)
    if capture_repo is not None:
        _restore_rows(capture_repo, 'bio_capture_versions', _CAPTURE_COLS, snap.get('captures') or [],
                      subject, modality, device_id)


def _row_fp(rows: Sequence[Dict[str, Any]]) -> List[tuple]:
    """行内容指纹（忽略加密随机 IV 的密文字节差异，比较业务字段与时间戳）。"""
    return sorted(
        (int(r.get('id') or 0), str(r.get('backend') or ''), str(r.get('digest') or ''),
         round(float(r.get('quality') or 0.0), 6), int(r.get('version') or 0),
         round(float(r.get('updated_at') or 0.0), 5))
        for r in rows
    )


def _templates_changed(store: Any, subject: str, modality: str, device_id: str,
                       snap: Dict[str, Any]) -> bool:
    with store._lock, store._conn() as conn:
        rows = [dict(r) for r in conn.execute(
            'SELECT * FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
            (subject, modality, device_id),
        ).fetchall()]
    return _row_fp(rows) != _row_fp(snap.get('templates') or [])


def _changed_template_rows(store: Any, subject: str, modality: str, device_id: str,
                           snap: Dict[str, Any]) -> List[Dict[str, Any]]:
    before_map = {(r.get('backend'), r.get('digest')): r for r in (snap.get('templates') or [])}
    before_ids = {int(r.get('id') or 0) for r in (snap.get('templates') or [])}
    with store._lock, store._conn() as conn:
        rows = [dict(r) for r in conn.execute(
            'SELECT * FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
            (subject, modality, device_id),
        ).fetchall()]
    out = []
    for r in rows:
        prev = before_map.get((r['backend'], r['digest']))
        if (int(r.get('id') or 0) not in before_ids or prev is None
                or float(r.get('updated_at') or 0) > float(prev.get('updated_at') or 0) + 1e-6
                or abs(float(r.get('quality') or 0) - float(prev.get('quality') or 0)) > 1e-6):
            out.append(r)
    return out


def pick_enrolled_entry(store: Any, subject: str, modality: str, device_id: str,
                        snap: Dict[str, Any]) -> Optional[Any]:
    """定位本次刚写入的 ``StoredTemplate``（只从本次真正新增/更新的行中挑选，绝不拿旧模板顶替）。

    若本次没有任何新增或更新的模板行，返回 ``None`` 交由上层按「未写入」处理并回滚。
    """
    changed = _changed_template_rows(store, subject, modality, device_id, snap)
    if not changed:
        return None
    pool = changed
    pool.sort(key=lambda r: (float(r.get('updated_at') or 0), float(r.get('quality') or 0)), reverse=True)
    chosen = pool[0]
    return store.get_entry(subject, modality, device_id=device_id, backend=chosen['backend'])


def enroll_with_capture(
    service: Any,
    store: Any,
    capture_repo: Any,
    subject: str,
    modality: str,
    samples: Sequence[Any],
    raw_source: Optional[bytes],
    *,
    device_id: str = 'admin',
    image_mime: str = 'application/octet-stream',
    min_quality: float = 0.45,
    replace_lower_quality: bool = True,
    capture_meta: Optional[Dict[str, Any]] = None,
    require_capture: bool = True,
) -> Dict[str, Any]:
    """执行带失败回滚的原子录入，返回统一结果字典（不抛异常给上层路由）。

    返回字段：``ok`` / ``code`` / ``error`` / ``result``（EnrollResult 或 None）/
    ``capture``（CaptureVersion 或 None）/ ``rolled_back`` / ``payload``（可直接 JSON 序列化）。
    """
    with _ENROLL_TX_LOCK:
        snap = snapshot_enrollment(store, capture_repo, subject, modality, device_id)
        try:
            result = service.enroll(
                subject, modality, samples, device_id=device_id, min_samples=1,
                min_quality=float(min_quality), use_liveness=False,
                replace_lower_quality=bool(replace_lower_quality),
            )
        except Exception as exc:
            if _templates_changed(store, subject, modality, device_id, snap):
                restore_enrollment(store, capture_repo, subject, modality, device_id, snap)
            return {'ok': False, 'code': 500, 'error': f'注册失败，已回滚: {exc}',
                    'result': None, 'capture': None, 'rolled_back': True, 'payload': None}

        if not result.ok:
            # service.enroll 的多后端/存储分支可能在返回 ok=False 前已部分写库：
            # 只有模板表相比快照确实发生变化时才回写快照，正常质量拒绝则零多余写库。
            if _templates_changed(store, subject, modality, device_id, snap):
                restore_enrollment(store, capture_repo, subject, modality, device_id, snap)
                msg = ('；'.join(str(i) for i in (result.issues or []) if i) or '注册未成功')
                return {'ok': False, 'code': 500,
                        'error': f'{msg}（检测到部分模板写入，已回滚至注册前状态）',
                        'result': result, 'capture': None, 'rolled_back': True,
                        'payload': {'status': 'error', 'error': msg, 'data': result.to_dict()}}
            return {'ok': False, 'code': 422, 'error': '',
                    'result': result, 'capture': None, 'rolled_back': False,
                    'payload': {'status': 'error', 'data': result.to_dict()}}

        entry = pick_enrolled_entry(store, subject, modality, device_id, snap)
        if entry is None:
            if not _templates_changed(store, subject, modality, device_id, snap):
                # fusion 引擎在全部 backend 的 store.save 均返回 False 时仍报 ok=True（saved_backends=[]）。
                # 绝不能把 capture 绑到旧模板上冒充本次录入成功。
                return {'ok': False, 'code': 422,
                        'error': '本次样本未写入模板（全部后端均低于已有模板质量或存储未更新），未保存原始样本',
                        'result': result, 'capture': None, 'rolled_back': False,
                        'payload': {'status': 'error', 'error': '模板未写入新内容，未保存原始样本',
                                    'data': result.to_dict()}}
            restore_enrollment(store, capture_repo, subject, modality, device_id, snap)
            return {'ok': False, 'code': 500, 'error': '模板已处理但读取入库模板失败，已回滚本次注册',
                    'result': result, 'capture': None, 'rolled_back': True, 'payload': None}

        capture = None
        if capture_repo is not None:
            if require_capture and not raw_source:
                restore_enrollment(store, capture_repo, subject, modality, device_id, snap)
                return {'ok': False, 'code': 400, 'error': '原始采集样本缺失，已回滚本次注册',
                        'result': result, 'capture': None, 'rolled_back': True, 'payload': None}
            if raw_source:
                try:
                    capture = capture_repo.save_capture(
                        subject, modality, raw_source, entry.template,
                        device_id=device_id, image_mime=image_mime,
                        meta=dict(capture_meta or {'source': 'biometric_api'}),
                    )
                    if capture is None:
                        raise RuntimeError('save_capture 未返回版本对象')
                except Exception as exc:
                    restore_enrollment(store, capture_repo, subject, modality, device_id, snap)
                    return {'ok': False, 'code': 500,
                            'error': f'原始样本加密保存失败，已回滚本次注册: {exc}',
                            'result': result, 'capture': None, 'rolled_back': True, 'payload': None}
                result.detail['capture'] = capture.to_dict()

        return {
            'ok': True, 'code': 200, 'error': '', 'result': result, 'capture': capture,
            'rolled_back': False,
            'payload': {'status': 'ok', 'data': result.to_dict()},
        }
