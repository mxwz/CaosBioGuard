"""云边同步与设备准入的统一守卫（供 app.py、sync_server.py、edge_auth.py 共用）。

解决的问题：
1. 原先三处验签各自为政、只签 ``timestamp.body``，不签 method / URL path / query，
   且无 nonce 防重放；这里统一走 ``biometrics.sync.verify_request_signature`` V2，
   并合并所有合法候选密钥（env + Sync.hmac_secret + Sync.secret + Security.sync_hmac_secret），
   避免出现「客户端拿 Sync.secret 签、接口只验 hmac_secret」导致跨机同步不通。
2. 多边缘（A云+B/C/D边）共享 ``Sync.secret`` 与 Bearer token 时，仅靠共享密钥无法区分
   是哪一台边缘：本模块结合 Ed25519 设备私钥签名（``X-Device-*``）与 ``cloud_devices``
   审批名单做设备级准入与归属校验：
   - 先验 Ed25519 签名再 ``touch`` 登记，杜绝伪造 UID 垃圾请求刷爆待审批名单；
   - 防止已批准设备把显示标签 ``device_id`` 改成其他已登记设备以冒领其数据/命令；
   - 黑名单 ``blocked`` / 静默 ``silent`` / 待审批 ``pending`` 设备按用途严格拦截；
   - 已登记设备拒绝无设备私钥签名的 legacy 访问（防「去掉 X-Device-UID 头降级绕过」）。
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

from biometrics.sync import (
    allow_legacy_signature,
    verify_device_signature_headers,
    verify_request_signature,
)

logger = logging.getLogger(__name__)


def secret_candidates(config_manager: Any = None) -> List[str]:
    """按优先级汇总全部非空同步签名密钥候选（去重，保留顺序）。"""
    raw_items: List[Any] = [
        os.environ.get('CAOS_SYNC_HMAC_SECRET'),
        os.environ.get('CAOS_HMAC_SECRET'),
        os.environ.get('CAOS_SYNC_SECRET'),
    ]
    if config_manager is not None:
        for getter in (
            lambda cm: (cm.get_section('Sync') or {}).get('hmac_secret'),
            lambda cm: (cm.get_section('Security') or {}).get('sync_hmac_secret'),
            lambda cm: (cm.get_section('Sync') or {}).get('secret'),
        ):
            try:
                raw_items.append(getter(config_manager))
            except Exception:
                pass
    out: List[str] = []
    for item in raw_items:
        val = str(item or '').strip()
        if val and val not in out:
            out.append(val)
    return out


def verify_flask_request_signature(config_manager: Any, req: Any,
                                   body_bytes: Optional[bytes] = None) -> Tuple[bool, str]:
    """对当前 Flask 请求做统一 V2 验签（默认拒绝 legacy V1）。"""
    if body_bytes is None:
        body_bytes = req.get_data(cache=True)
    raw_q = req.query_string.decode('utf-8', errors='replace') if req.query_string else ''
    target = req.path + (f'?{raw_q}' if raw_q else '')
    return verify_request_signature(
        secret_candidates(config_manager),
        req.method,
        target,
        body_bytes,
        req.headers,
        allow_legacy=allow_legacy_signature(config_manager),
        path_decoded=True,
    )


def _registry():
    from web_admin import cloud_devices
    return cloud_devices


def lookup_record_by_device_id(device_id: str) -> Tuple[dict, str]:
    """按 key/uid 或显示标签 ``device_id`` 查名单记录；未登记返回 ``({}, 'unregistered')``。"""
    cd = _registry()
    dev = str(device_id or '').strip()
    if not dev:
        return {}, 'unregistered'
    rec = cd.get(dev)
    if rec:
        st = cd.status(dev)
        return rec, st
    for r in cd.all_devices():
        if str(r.get('device_id') or '') == dev:
            st = str(r.get('status') or 'pending')
            return r, st
    return {}, 'unregistered'


def request_device_id_param(req: Any) -> str:
    return str(
        req.args.get('device_id')
        or req.form.get('device_id')
        or req.headers.get('X-Device-ID')
        or ''
    ).strip()


def _label_collision(cd: Any, device_id_param: str, uid: str) -> bool:
    """判断请求的 ``device_id`` 标签是否已被名单里「另一台设备」（不同 uid）占用。"""
    if not device_id_param or device_id_param == uid:
        return False
    for r in cd.all_devices():
        other_uid = str(r.get('uid') or '').strip()
        other_key = str(r.get('key') or '').strip()
        if (other_uid and other_uid == uid) or (not other_uid and other_key == uid):
            continue
        if str(r.get('device_id') or '').strip() == device_id_param:
            return True
    return False


def evaluate_device_access(req: Any, device_id_param: Optional[str] = None) -> Tuple[str, bool, str, Dict[str, Any]]:
    """统一计算请求的设备审批与可信度，返回 ``(state, trusted, reason, info)``。

    ``device_id_param`` 可由调用方显式传入（例如 JSON body 里的 ``device_id``），未传则从
    query / form / X-Device-ID 读取。结果按 ``device_id_param`` 缓存在请求 environ，
    同一请求同一参数多次调用不重复写盘。
    兼容 ``_device_access()`` 三元组语义：非 approved 状态 trusted=True（由调用方按用途
    判断 pending/blocked/silent 是否放行），approved 状态需公钥/指纹/私钥签名全部匹配。
    """
    cache_key = (str(device_id_param) if device_id_param is not None
                 else '\x00auto:' + request_device_id_param(req))
    cache_map = req.environ.setdefault('_caos_device_access_map', {})
    if cache_key in cache_map:
        return cache_map[cache_key]

    def _store(res):
        cache_map[cache_key] = res
        return res

    uid = str(req.headers.get('X-Device-UID') or '').strip()
    dev_param = (str(device_id_param or '').strip() if device_id_param is not None
                 else request_device_id_param(req))
    if not uid:
        return _store(('legacy', True, 'legacy',
                       {'uid': '', 'device_id': dev_param, 'legacy': True}))

    # 1) 先验设备私钥签名：伪造 UID + 假签名的垃圾请求直接丢弃，不写 cloud_devices.json
    sig_ok, sig_reason = verify_device_signature_headers(req.headers)
    if not sig_ok:
        return _store(('invalid', False, sig_reason, {'uid': uid, 'device_id': dev_param}))

    pubkey = str(req.headers.get('X-Device-PubKey') or '').strip()
    hardware = str(req.headers.get('X-Device-Hardware') or '').strip()
    board = str(req.headers.get('X-Device-Board') or '').strip()
    sig_ver = str(req.headers.get('X-Device-SigVer') or '').strip()
    hw_alt_list = [h.strip() for h in str(req.headers.get('X-Device-Hardware-Alt') or '').split(',') if h.strip()]

    cd = _registry()
    # 2) 防标签冒用：改名撞上名单中其他 uid 的 device_id 时拒绝覆盖/冒领
    if _label_collision(cd, dev_param, uid):
        return _store(('collision', False,
                       f'device_id "{dev_param}" 已被名单中的其他设备占用',
                       {'uid': uid, 'device_id': dev_param}))

    rec_before = cd.get(uid) or {}
    touch_label = (dev_param
                   or str(rec_before.get('device_id') or '').strip()
                   or uid)
    state = cd.touch(touch_label, uid=uid,
                     pubkey=pubkey, hardware=hardware, board=board)
    record = cd.get(uid) or {}
    info = {'uid': uid, 'device_id': str(record.get('device_id') or dev_param or uid),
            'record': record, 'legacy': False}

    # 硬件指纹 v2 无感迁移（仅已审批 + 私钥签名 v2 绑定指纹/主板/候选 才允许）：
    # - 若本机主板哈希与登记一致（物理机未换，只是 WiFi 开关/网卡集合变化导致 v2 初算不同），直接迁移；
    # - 或登记无 board 且请求方签名声明的旧公式候选指纹里包含登记的旧指纹（证明同一台机当年就是用旧算法登记的）。
    # 迁移一次后新指纹与旧指纹都进别名，之后任何网络切换都直接命中、零写盘。
    hw_aliases = [str(x or '').strip() for x in (record.get('hardware_aliases') or []) if str(x or '').strip()]
    if state == 'approved' and sig_ver == '2' and hardware:
        rec_hw = str(record.get('hardware') or '').strip()
        rec_board = str(record.get('board') or '').strip()
        pubkey_ok = bool(record.get('pubkey')) and record.get('pubkey') == pubkey
        board_blocks = bool(rec_board) and rec_board != board
        is_new_hw = hardware != rec_hw and hardware not in hw_aliases
        can_migrate = False
        if is_new_hw and pubkey_ok and not board_blocks:
            if rec_board and rec_board == board:
                can_migrate = True
            elif not rec_board and rec_hw and rec_hw in hw_alt_list:
                can_migrate = True
            elif not rec_hw:
                can_migrate = True
        if can_migrate:
            try:
                if cd.update_hardware(uid, hardware, aliases=hw_alt_list[:10], board=board or None):
                    record = cd.get(uid) or record
                    info['record'] = record
                    info['hardware_migrated'] = True
                    logger.info('设备硬件指纹无感迁移完成 uid=%s dev=%s（已保留旧指纹别名，网络切换免重审）',
                                uid[:8], touch_label)
            except Exception as exc:
                logger.warning('设备硬件指纹迁移写盘失败（本次按原规则校验）: %s', exc)
            hw_aliases = [str(x or '').strip() for x in (record.get('hardware_aliases') or []) if str(x or '').strip()]

    if state != 'approved':
        return _store((state, True, state, info))

    if not record.get('pubkey') or record.get('pubkey') != pubkey:
        result = (state, False, 'device public key mismatch', info)
    elif not record.get('hardware') or (hardware != record.get('hardware') and hardware not in hw_aliases):
        result = (state, False, 'device hardware mismatch', info)
    elif record.get('board') and record.get('board') != board:
        result = (state, False, 'device board mismatch', info)
    else:
        if board and not record.get('board'):
            cd.set_board(uid, board)
        result = (state, True, 'ok', info)

    return _store(result)


def _allowed_local_labels(uid: str, bound_dev: str, req_dev: str) -> Optional[list]:
    """返回该私钥设备允许访问的本地标签集合；若 ``req_dev`` 属于名单中另一台设备则返回 ``None``。

    允许同一台边缘使用自己在 ``cloud_devices`` 未登记的本机别名（例如本机 DB 的 device_id 与
    edge.ini ``Sync.device_id`` 不一致时的本机别名），但绝不允许借用另一台已登记设备的标签。
    """
    labels: list = []
    for val in (bound_dev, req_dev):
        v = str(val or '').strip()
        if v and v not in labels:
            labels.append(v)
    if req_dev and req_dev != bound_dev:
        rec, st = lookup_record_by_device_id(req_dev)
        if st != 'unregistered':
            owner = str(rec.get('uid') or rec.get('key') or '').strip()
            if owner and owner != uid:
                return None
    return labels or [str(uid or '')]


def check_sync_operation(req: Any, *, purpose: str,
                         device_id_param: Optional[str] = None) -> Tuple[bool, int, str, Dict[str, Any]]:
    """按业务用途校验设备名单状态与归属。

    ``purpose`` 取值：
    - ``pull_meta``：允许 pending/blocked/silent 返回 200 空清单 + X-Device-Status（保 probe 状态灯），
      只有 approved+trusted 才返回真实 meta；legacy 未登记设备需带非空 device_id 且只能拿本设备 meta。
    - ``pull_all`` / ``pull_one``：拉取人脸特征与照片，必须 approved+trusted（legacy 仅限完全未在名单登记的 device_id）。
    - ``push_face`` / ``config`` / ``delete_face``：写/删/改配置，规则同 pull_all，且 device_id 须与绑定标签一致。
    - ``commands`` / ``ack``：拉取/确认冲突裁决命令——强制要求 approved+trusted 的 X-Device-UID 设备私钥签名，
      不开放共享 HMAC 下的 legacy 无 UID 模式（彻底杜绝 B 边缘拉走/冒领 C 边缘命令）。
    - ``events`` / ``conflict``：事件/冲突上报——blocked/silent 403；携带 X-Device-UID 时必须签名有效且
      非 pending（未审批设备不能写入业务同步事件）；legacy 无 UID 时若 device_id 已登记到 approved/pending 记录则 403。
    """
    state, trusted, reason, info = evaluate_device_access(req, device_id_param=device_id_param)
    uid_present = bool(str(req.headers.get('X-Device-UID') or '').strip())
    req_dev = (request_device_id_param(req) if device_id_param is None
               else str(device_id_param or '').strip())
    info = dict(info)
    info['effective_device_id'] = req_dev or info.get('device_id') or ''

    # 名单状态（含 legacy 按 device_id 查到的名单状态）
    if not uid_present and req_dev:
        _, rstate = lookup_record_by_device_id(req_dev)
        info['registry_state'] = rstate
    else:
        info['registry_state'] = state

    reg_state = info['registry_state']
    strict_legacy_ok = not uid_present and reg_state == 'unregistered' and bool(req_dev)

    if purpose == 'pull_meta':
        if not trusted and state in ('approved', 'invalid', 'collision'):
            return False, 401, reason, info
        # 名单上的未审批/拉黑/静默：一律 200 + 状态头 + 空 meta（不泄露任何姓名与模板）
        if state in ('pending', 'blocked', 'silent', 'collision'):
            info['meta_status'] = state
            info['reveal_meta'] = False
            return True, 200, 'ok', info
        if uid_present and state == 'approved' and trusted:
            info['meta_status'] = 'approved'
            info['reveal_meta'] = True
            return True, 200, 'ok', info
        # legacy 未登记设备：必须有明确非空 device_id，防止一次拉全库清单
        if not uid_present and strict_legacy_ok:
            info['effective_device_id'] = req_dev
            info['meta_status'] = 'legacy'
            info['reveal_meta'] = True
            return True, 200, 'ok', info
        return False, 400, 'device_id 不能为空（防止未授权拉取全量人脸名单）', info

    if purpose in ('commands', 'ack'):
        # 命令队列与确认强制私钥级设备身份 + 白名单 approved
        if not uid_present:
            return False, 403, '拉取/确认同步命令必须携带设备私钥签名（X-Device-*）', info
        if not trusted:
            return False, 403, reason or '设备身份未通过校验', info
        if state != 'approved':
            return False, 403, f'设备当前状态为 {state}，未通过云端白名单审批，拒绝下发/确认命令', info
        bound_dev = str((info.get('record') or {}).get('device_id') or '').strip() or str(info.get('uid') or '')
        labels = _allowed_local_labels(str(info.get('uid') or ''), bound_dev, req_dev)
        if labels is None:
            return False, 403, '请求 device_id 属于名单中的其他设备，禁止越权拉取/确认命令', info
        info['effective_device_id'] = req_dev if (req_dev and req_dev in labels) else bound_dev
        info['allowed_device_ids'] = labels
        return True, 200, 'ok', info

    if purpose in ('events', 'conflict'):
        if state in ('blocked', 'silent', 'collision') or reg_state in ('blocked', 'silent'):
            return False, 403, f'设备已被限制同步（{state if state in ("blocked", "silent") else reg_state}）', info
        if not trusted:
            return False, 403, reason or '设备身份签名校验失败', info
        if uid_present:
            if state != 'approved':
                return False, 403, f'设备尚未通过云端白名单审批（当前 {state}），拒绝写入同步事件', info
            bound_dev = str((info.get('record') or {}).get('device_id') or '').strip() or str(info.get('uid') or '')
            labels = _allowed_local_labels(str(info.get('uid') or ''), bound_dev, req_dev)
            if labels is None:
                return False, 403, '请求 device_id 属于名单中的其他设备，禁止冒名上报', info
            info['effective_device_id'] = req_dev if (req_dev and req_dev in labels) else bound_dev
            return True, 200, 'ok', info
        # legacy 无 UID：已登记设备（含 approved/pending）必须带私钥签名，防 B 冒充 C 上报
        if reg_state in ('approved', 'pending'):
            return False, 403, '该 device_id 已在设备名单登记，须携带设备私钥签名上报', info
        return True, 200, 'legacy', info

    # 其余用途：pull_all / pull_one / push_face / config / delete_face
    if not trusted:
        return False, 401, reason, info
    if purpose in ('push_face', 'delete_face') and not uid_present:
        return False, 403, '推送/删除人脸必须携带已审批设备的私钥签名（X-Device-*）', info
    if state in ('blocked', 'silent'):
        return False, 403, f'设备当前状态为 {state}，拒绝访问', info
    if uid_present:
        if state != 'approved':
            return False, 403, f'设备未在云端白名单审批通过（当前 {state}）', info
        bound_dev = str((info.get('record') or {}).get('device_id') or '').strip() or str(info.get('uid') or '')
        labels = _allowed_local_labels(str(info.get('uid') or ''), bound_dev, req_dev)
        if labels is None:
            return False, 403, '请求 device_id 属于名单中的其他设备，禁止越权访问', info
        if purpose == 'push_face':
            # 云端人脸归属统一落绑定标签，杜绝冒名写入
            info['effective_device_id'] = bound_dev
        else:
            info['effective_device_id'] = req_dev if (req_dev and req_dev in labels) else bound_dev
        info['allowed_device_ids'] = labels
        if purpose in ('config', 'pull_all', 'pull_one', 'delete_face') and not info['effective_device_id']:
            return False, 400, 'device_id 不能为空', info
        return True, 200, 'ok', info

    # legacy（无 X-Device-UID）
    if strict_legacy_ok:
        info['effective_device_id'] = req_dev
        return True, 200, 'legacy', info
    if not req_dev:
        return False, 400, 'device_id 不能为空且必须携带设备私钥签名', info
    return False, 403, '该设备已登记在名单或缺少设备私钥签名，拒绝以 legacy 方式访问', info


def is_admin_session(session: Any, base_dir: str = '') -> bool:
    """判断当前 session 是否为管理员（超管 admin 或 admin_roles 中登记的管理员）。

    普通员工登录（``session['user']`` 为普通姓名且无 admin 角色）返回 False。
    调用方若允许 Bearer 令牌管理通道，应在传 session 前自行确认 Bearer 有效。
    """
    user = str((session or {}).get('user') or '').strip()
    if not user:
        return False
    if user == 'admin':
        return True
    try:
        from web_admin.admin_roles import get_role
        role = get_role(base_dir, user)
        return bool(role and role.get('is_admin', True))
    except Exception:
        return False
