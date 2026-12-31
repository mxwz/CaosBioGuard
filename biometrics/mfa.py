"""可配置多因子认证（MFA）后端：有什么设置什么，设置什么用什么。

核心原则：
1. **按人独立策略**：每个 subject 可配置单因子或多因子组合（``rule='all'`` 全部通过，
   或 ``rule='any'`` 任一通过）。**未配置策略的存量人员返回 ``configured=False``**，
   由边缘端原有「人脸单因子」逻辑原样处理，零行为回归。
2. **按当前硬件与环境提供可设置项**：签名鼠标/触摸/触屏均可书写（不依赖触控屏探测）；
   声纹现场核验依赖麦克风（边缘无麦时不允许勾选为现场核验因子，避免配完无法开门；
   Web 端录音发生在用户浏览器端，故服务端麦克风状态仅作提示，并支持导入 WAV 录入）；
   人脸、指纹、虹膜等按引擎/摄像头可用性给出明确状态。
3. **跨端模板兼容**：Web（``device_id='WEB'``）与边缘终端（``device_id='EDGE-...'``）
   录入的模板统一按 ``subject + modality`` 匹配（``device_id=None``），同一身份在边缘端
   和 Web 端配置/核验结果一致。
4. **各因子独立阈值**：人脸用 ``engine.threshold``、签名用签名校准配置阈值、声纹用
   ``Biometrics.voiceprint_threshold``（默认 0.70，支持 ``evaluate_thresholds`` 校准），
   不用单一 ``FusionPolicy.threshold`` 一刀切不同量纲的分数。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .engines.voiceprint import find_v2_voice_template, has_any_voice_template
from .signature_workflow import sample_from_signature_dict, signature_calibration_settings
from .types import BioSample
from . import voice_challenge
from . import nfc as nfc_mod
from . import nfc_reader
from .hardware import (
    EDGE_LIVE_VERIFY_MODALITIES,
    LIVE_CAPABLE_VENDOR_MODALITIES,
    UNWIRED_VENDOR_MODALITIES,
    fingerprint_live_status,
    probe_camera_nodes,
    probe_fingerprint,
    probe_ir_camera,
)

# 因子定义：voice_challenge 与 voiceprint 共用 voiceprint 模板，但前者强制随机数字口令文本挑战
FACTOR_DEFS: List[Dict[str, Any]] = [
    {'key': 'face', 'modality': 'face', 'label': '人脸', 'kind': 'camera', 'group': 'builtin',
     'hint': '摄像头现场刷脸（含活体检测）；人脸录入走原有人脸管理流程'},
    {'key': 'voice_challenge', 'modality': 'voiceprint', 'label': '声纹·数字口令挑战',
     'kind': 'audio', 'group': 'builtin', 'challenge': True,
     'hint': '随机 6 位数字朗读：口令内容 + 说话人声纹双重核验，防录音回放'},
    {'key': 'signature', 'modality': 'signature', 'label': '手写签名',
     'kind': 'strokes', 'group': 'builtin',
     'hint': '鼠标、触摸板或触屏手写签名笔迹核验，无需专用硬件'},
    {'key': 'nfc', 'modality': 'nfc', 'label': 'NFC 门禁卡',
     'kind': 'nfc', 'group': 'credential',
     'hint': 'NFC/IC 门禁卡；支持普通卡号或 PC/SC、PN532 扇区密钥加密卡（卡内密钥 HMAC 挑战应答防复制）。两种模式均仅作辅助因子，须与人脸/签名/声纹数字口令组成 all，禁止单独放行或用于 any'},
    {'key': 'voiceprint', 'modality': 'voiceprint', 'label': '声纹·自由朗读',
     'kind': 'audio', 'group': 'builtin', 'challenge': False,
     'hint': '已禁止用于认证（不可作为核验/登录因子）；录入声纹模板仅作为「声纹·数字口令挑战」的说话人底库'},
    {'key': 'fingerprint', 'modality': 'fingerprint', 'label': '指纹',
     'kind': 'image', 'group': 'vendor', 'hint': '需指纹采集仪（外接模组可用时开启）'},
    {'key': 'palmprint', 'modality': 'palmprint', 'label': '掌纹',
     'kind': 'image', 'group': 'vendor', 'hint': '需掌纹采集设备'},
    {'key': 'vein', 'modality': 'vein', 'label': '指静脉',
     'kind': 'image', 'group': 'vendor', 'hint': '需指静脉模组（如 X2000 等外接设备接入后可用）'},
    {'key': 'iris', 'modality': 'iris', 'label': '虹膜',
     'kind': 'image', 'group': 'vendor', 'hint': '需虹膜采集模组'},
    {'key': 'retina', 'modality': 'retina', 'label': '视网膜',
     'kind': 'image', 'group': 'vendor', 'hint': '需专用视网膜采集设备'},
    {'key': 'gait', 'modality': 'gait', 'label': '步态',
     'kind': 'frames', 'group': 'vendor', 'hint': '需连续行走视频序列'},
]
FACTOR_MAP = {d['key']: d for d in FACTOR_DEFS}

# 这些模态没有配置专用硬件采集器时不建议作为现场核验因子（边缘端）
_EDGE_VENDOR_KEYS = {'fingerprint', 'palmprint', 'vein', 'iris', 'retina', 'gait'}

_POLICY_TABLE_READY: set = set()
_POLICY_DDL = '''
CREATE TABLE IF NOT EXISTS bio_auth_policies (
    subject TEXT PRIMARY KEY,
    rule TEXT NOT NULL DEFAULT 'all',
    factors_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    updated_by TEXT NOT NULL DEFAULT ''
)
'''
_HW_CACHE: Dict[str, Any] = {'ts': 0.0, 'mic': None}


def probe_mic_cached(ttl: float = 5.0) -> Dict[str, Any]:
    now = time.time()
    if _HW_CACHE['mic'] is not None and (now - float(_HW_CACHE['ts'])) < ttl:
        return dict(_HW_CACHE['mic'])
    try:
        from .hardware import probe_microphone
        mic = probe_microphone()
    except Exception as exc:
        mic = {'ok': False, 'detail': f'麦克风探测异常: {exc}', 'device': '—'}
    _HW_CACHE['mic'] = mic
    _HW_CACHE['ts'] = now
    return dict(mic)


def voice_settings(config_manager: Any = None) -> Dict[str, Any]:
    sec = {}
    if config_manager is not None:
        try:
            sec = {str(k).lower(): v for k, v in dict(config_manager.get_section('Biometrics') or {}).items()}
        except Exception:
            sec = {}
    return {
        'voice_threshold': float(sec.get('voiceprint_threshold', 0.73)),
        'content_threshold': float(sec.get('voice_content_threshold', voice_challenge.DEFAULT_CONTENT_THRESHOLD)),
        'challenge_length': int(float(sec.get('voice_challenge_length', voice_challenge.DEFAULT_DIGIT_COUNT))),
        'voice_liveness': str(sec.get('voice_liveness', 'false')).strip().lower() in ('1', 'true', 'yes', 'on'),
    }


def write_config_values(config_manager: Any, section: str, values: Dict[str, Any]) -> bool:
    """同时兼容云端 ``ConfigManager.set_section`` 与边缘 ``KioskData.set``。"""
    if config_manager is None:
        return False
    try:
        if hasattr(config_manager, 'set_section'):
            config_manager.set_section(section, values)
            return True
        if hasattr(config_manager, 'set'):
            for k, v in values.items():
                config_manager.set(section, k, v)
            save = getattr(config_manager, 'save', None)
            if callable(save):
                save()
            return True
    except Exception:
        return False
    return False


def factor_modality(key: str) -> str:
    d = FACTOR_MAP.get(str(key))
    return d['modality'] if d else str(key)


def subject_modality_enrolled(store: Any, subject: str, key: str) -> Tuple[bool, str]:
    """检查主体对应因子是否有可用模板（跨 device_id 匹配）。"""
    modality = factor_modality(key)
    if key in ('voice_challenge', 'voiceprint'):
        if find_v2_voice_template(store, subject) is not None:
            return True, ''
        if has_any_voice_template(store, subject):
            return False, '声纹模板为旧版格式（区分度不足），请重新录入新版声纹'
        return False, f'{FACTOR_MAP[key]["label"]} 尚未录入模板'
    if key == 'nfc':
        n = len(nfc_mod.list_nfc_cards(store, subject))
        return (n > 0), ('' if n > 0 else '尚未绑定 NFC 门禁卡（请先在 NFC 卡管理中绑定卡片）')
    entry = store.get_entry(subject, modality, device_id=None)
    return (entry is not None), ('' if entry is not None else f'{FACTOR_MAP[key]["label"]} 尚未录入模板')


class PolicyStore:
    """主体级多因子策略表（存于 ``biometrics.db`` 的独立表 ``bio_auth_policies``，不改原表结构）。"""

    def __init__(self, store: Any):
        self.store = store
        self._lock = threading.RLock()
        key = str(getattr(store, 'db_path', id(store)))
        if key not in _POLICY_TABLE_READY:
            with self._lock, self.store._lock, self.store._conn() as conn:
                conn.execute(_POLICY_DDL)
                conn.commit()
            _POLICY_TABLE_READY.add(key)

    def get(self, subject: str) -> Optional[Dict[str, Any]]:
        subject = str(subject or '').strip()
        if not subject:
            return None
        with self.store._lock, self.store._conn() as conn:
            row = conn.execute(
                'SELECT subject, rule, factors_json, enabled, updated_at, updated_by FROM bio_auth_policies WHERE subject=?',
                (subject,),
            ).fetchone()
        if not row:
            return None
        try:
            factors = json.loads(row['factors_json'] or '[]')
        except Exception:
            factors = []
        return {
            'subject': row['subject'], 'rule': row['rule'] if row['rule'] in ('all', 'any') else 'all',
            'factors': [str(f) for f in factors if str(f) in FACTOR_MAP],
            'enabled': bool(row['enabled']), 'configured': True,
            'updated_at': float(row['updated_at']), 'updated_by': row['updated_by'],
        }

    def list_all(self) -> List[Dict[str, Any]]:
        with self.store._lock, self.store._conn() as conn:
            rows = conn.execute(
                'SELECT subject, rule, factors_json, enabled, updated_at, updated_by FROM bio_auth_policies ORDER BY subject'
            ).fetchall()
        out = []
        for r in rows:
            try:
                factors = json.loads(r['factors_json'] or '[]')
            except Exception:
                factors = []
            out.append({
                'subject': r['subject'], 'rule': r['rule'] if r['rule'] in ('all', 'any') else 'all',
                'factors': [str(f) for f in factors if str(f) in FACTOR_MAP],
                'enabled': bool(r['enabled']), 'configured': True,
                'updated_at': float(r['updated_at']), 'updated_by': r['updated_by'],
            })
        return out

    def effective(self, subject: str) -> Dict[str, Any]:
        """核验侧唯一入口：未显式启用策略时返回 ``configured=False``，由调用方走原人脸流程。"""
        rec = self.get(subject)
        if not rec or not rec.get('enabled') or not rec.get('factors'):
            return {'subject': str(subject), 'configured': False, 'enabled': False,
                    'rule': 'all', 'factors': []}
        return rec

    def validate(self, factors: Sequence[str], rule: str,
                 check_enrolled_for: Optional[str] = None,
                 enforce_live_drivers: bool = True) -> List[str]:
        errors: List[str] = []
        if rule not in ('all', 'any'):
            errors.append('规则 rule 只能是 all（全部通过）或 any（任一通过）')
        clean: List[str] = []
        for f in factors or []:
            f = str(f)
            if f not in FACTOR_MAP:
                errors.append(f'未知认证因子: {f}')
            elif f not in clean:
                clean.append(f)
        if not clean:
            errors.append('至少选择一个认证因子（如仅人脸可删除策略恢复默认）')
        if enforce_live_drivers:
            def _vendor_unwired(f: str) -> bool:
                """未接实时采集驱动的厂商因子一律拦截；Live 20R 指纹在驱动+设备就绪时放行。"""
                modul = FACTOR_MAP[f]['modality']
                if modul not in UNWIRED_VENDOR_MODALITIES:
                    return False
                if modul in LIVE_CAPABLE_VENDOR_MODALITIES:
                    live_ok, _live_reason = fingerprint_live_status(None)
                    return not live_ok
                return True
            unwired = [f for f in clean if f in FACTOR_MAP and _vendor_unwired(f)]
            if unwired:
                names = '、'.join(f'{FACTOR_MAP[f]["label"]}({f})' for f in unwired)
                errors.append(
                    f'{names} 尚未接入边缘端实时核验采集驱动与现场核验控件，启用后现场无法完成该因子核验'
                    '（「全部通过」规则会锁死门禁）；当前仅支持导入采集器文件做模板联调，暂不开放为门禁策略因子'
                )
        # 安全铁律（不受 enforce_live_drivers 影响，任何环境一律强制）：
        # 1) 禁止自由朗读声纹作为认证因子（无口令内容校验，录音可重放/模仿）；
        # 2) NFC 卡号可被复制卡/手机模拟，只能作辅助因子，不能单独放行或放进 any 规则。
        if 'voiceprint' in clean:
            errors.append(
                '安全策略禁止「声纹·自由朗读」用于认证，请改用「声纹·数字口令挑战」(voice_challenge)；'
                '声纹模板仍可录入用于数字口令的说话人比对'
            )
        if set(clean) == {'nfc'}:
            errors.append('NFC 仅作辅助因子，不能作为唯一认证因子（请与人脸、签名或声纹数字口令组成全部通过 all）')
        if rule == 'any' and 'nfc' in clean:
            errors.append('NFC 卡号可被复制，不允许用于「任一通过 (any)」规则（请改用「全部通过 (all)」搭配生物特征因子）')
        if 'voice_challenge' in clean and 'voiceprint' in clean:
            errors.append('「声纹·数字口令挑战」与「声纹·自由朗读」共用声纹特征，不能同时勾选，请二选一')
        if check_enrolled_for:
            for f in clean:
                ok, msg = subject_modality_enrolled(self.store, check_enrolled_for, f)
                if not ok:
                    errors.append(msg)
        return errors

    def save(self, subject: str, factors: Sequence[str], rule: str = 'all',
             enabled: bool = True, updated_by: str = 'admin',
             enforce_enrolled: bool = True,
             enforce_live_drivers: bool = True) -> Dict[str, Any]:
        subject = str(subject or '').strip()
        if not subject:
            raise ValueError('subject 不能为空')
        clean: List[str] = []
        for f in factors or []:
            if str(f) in FACTOR_MAP and str(f) not in clean:
                clean.append(str(f))
        errors = self.validate(clean, rule,
                               check_enrolled_for=(subject if (enabled and enforce_enrolled) else None),
                               enforce_live_drivers=bool(enforce_live_drivers and enabled))
        if errors:
            raise ValueError('；'.join(errors))
        now = time.time()
        with self._lock, self.store._lock, self.store._conn() as conn:
            conn.execute(
                'INSERT INTO bio_auth_policies (subject, rule, factors_json, enabled, updated_at, updated_by) '
                'VALUES (?,?,?,?,?,?) ON CONFLICT(subject) DO UPDATE SET '
                'rule=excluded.rule, factors_json=excluded.factors_json, enabled=excluded.enabled, '
                'updated_at=excluded.updated_at, updated_by=excluded.updated_by',
                (subject, rule, json.dumps(clean, ensure_ascii=False), 1 if enabled else 0, now, str(updated_by or '')),
            )
            conn.commit()
        return self.get(subject) or {}

    def delete(self, subject: str) -> bool:
        subject = str(subject or '').strip()
        with self._lock, self.store._lock, self.store._conn() as conn:
            cur = conn.execute('DELETE FROM bio_auth_policies WHERE subject=?', (subject,))
            conn.commit()
            return int(cur.rowcount or 0) > 0


def factor_catalog(store: Any, subject: Optional[str] = None, *,
                   context: str = 'edge', registry: Any = None,
                   camera_ok: Optional[bool] = None,
                   config_manager: Any = None) -> List[Dict[str, Any]]:
    """返回当前环境可选因子清单及硬件状态（UI 与 API 共用，不硬编码某块模组）。

    - ``context='edge'``：现场核验发生在终端本机，声纹因子要求本机麦克风可用；
      签名只要有鼠标/触摸/触控板即可用（绝不因 ``probe_touch_panel`` 为 False 禁用）。
    - ``context='web'``：录音与签名发生在浏览器端，服务端麦克风状态仅作参考展示。
    """
    mic = probe_mic_cached()
    try:
        nfc_hw = nfc_reader.probe_nfc_cached(config_manager)
    except Exception as exc:
        nfc_hw = {'ok': False, 'hid_supported': True, 'summary': f'NFC 硬件探测异常（免驱键盘读卡器仍可用）：{exc}'}
    enrolled_cache: Dict[str, Dict[str, Any]] = {}
    for fdef in FACTOR_DEFS:
        k = fdef['key']
        if subject:
            ok, _ = subject_modality_enrolled(store, subject, k)
            enrolled_cache[k] = {'enrolled': bool(ok)}
        else:
            enrolled_cache[k] = {'enrolled': None}
    # 同时给出声纹是否仅有旧版模板，便于前端提示「需重录」
    legacy_voice = False
    if subject:
        legacy_voice = (find_v2_voice_template(store, subject) is None
                        and has_any_voice_template(store, subject))

    out = []
    for fdef in FACTOR_DEFS:
        k = fdef['key']
        hw_ok, hw_reason, selectable, note = True, '', True, ''
        enrollable_local = True
        hw_present_flag, engine_ok_flag, live_ver_supported = True, True, True
        if k == 'face':
            c_ok = True if camera_ok is None else bool(camera_ok)
            if context == 'edge' and not c_ok:
                hw_ok, selectable = False, False
                hw_present_flag = False
                hw_reason, note = '摄像头当前不可用', '摄像头恢复后可核验'
            enrollable_local = (context != 'web')
            if context == 'web':
                note = '人脸模板通过「人脸管理」或边缘端录入，此处仅配置是否作为因子'
        elif k == 'signature':
            hw_reason = '鼠标 / 触控板 / 触摸屏 / 手写笔任一可直接书写'
            note = '无需专用触控屏，鼠标或触控板即可录入与核验'
        elif k == 'nfc':
            hw_ok, selectable, enrollable_local = True, True, True
            hw_reason = str(nfc_hw.get('summary') or '')
            note = ('支持免驱 USB 键盘读卡器在输入框刷卡，接 PC/SC 或 PN532 读卡器也可自动感应。'
                    '普通 IC 卡号可被复制，推荐与「人脸」「手写签名」或声纹组成「全部通过 (all)」组合核验。')
        elif k in ('voice_challenge', 'voiceprint'):
            if context == 'edge':
                if not mic.get('ok'):
                    hw_ok, selectable = False, False
                    hw_present_flag = False
                    hw_reason = str(mic.get('detail') or '未检测到可用麦克风')
                    note = ('现场核验需本机麦克风硬件实采（边缘端不支持导入音频文件）；'
                            '请在配备麦克风的边缘终端录入，或在 Web 云端录入声纹（Web 支持导入 WAV）')
                else:
                    hw_reason = f'已检测到麦克风：{mic.get("device", "默认")}'
                    enrollable_local = True
                    note = '仅支持本机麦克风现场录音录入与核验（边缘端不支持导入音频文件）'
            else:
                enrollable_local = True
                hw_reason = '浏览器麦克风录音（服务端麦克风采不采用）：' + (
                    '服务器本机有麦' if mic.get('ok') else '服务器本机未接麦（不影响浏览器录音）')
                note = 'Web 端支持浏览器录音或导入 WAV 文件；现场核验终端若要用此因子，该终端需接麦克风实采'
        elif k in _EDGE_VENDOR_KEYS:
            # 三层分开：算法引擎(cv2)可用 ≠ 采集硬件在场 ≠ 现场核验有实时采集控件。
            # 旧代码把 cv2 可用当「模组可用」，导致无指纹传感器也允许勾指纹进门禁策略，现场无法提交而锁死。
            vendor_ok, vendor_reason = True, ''
            if registry is not None:
                try:
                    vendor_ok, vendor_reason = registry.resolve(factor_modality(k)).check_available()
                except Exception as exc:
                    vendor_ok, vendor_reason = False, str(exc)
            try:
                if k == 'fingerprint':
                    hp = probe_fingerprint(config_manager)
                elif k == 'gait':
                    hp = probe_camera_nodes()
                else:
                    hp = probe_ir_camera()
            except Exception as exc:  # noqa: BLE001
                hp = {'ok': False, 'detail': f'硬件探测异常：{exc}'}
            hw_present_flag = bool(hp.get('ok'))
            engine_ok_flag = bool(vendor_ok)
            live_ver_supported = False
            hw_ok = False
            selectable = False
            live_ok, live_reason = (False, '')
            if k in LIVE_CAPABLE_VENDOR_MODALITIES:
                live_ok, live_reason = fingerprint_live_status(config_manager)
            if k in LIVE_CAPABLE_VENDOR_MODALITIES and live_ok:
                # 已接入实时采集驱动且采集器在线可读写：按真实实时能力放行（目前仅 ZKTeco Live 20R 指纹）
                hw_ok = True
                selectable = True
                live_ver_supported = True
                hw_reason = (f"算法引擎{'可用' if vendor_ok else '未就绪'}；现场硬件：{hp.get('detail') or live_reason}；"
                             f'实时采集：{live_reason}')
                coll_name = ''
                try:
                    from biometrics.fingerprint_collectors import registry as _fp_reg
                    coll_name = _fp_reg.active_label()
                except Exception:
                    coll_name = ''
                coll_name = coll_name or 'ZKTeco Live 20R'
                note = (f'现场实时采集已接入（{coll_name}）：录入与核验均在本机按压采集器完成，'
                        '采集 300×400 灰度图交指纹引擎提取细节点模板；建议与人脸或声纹组成「全部通过」提升安全性。')
            else:
                hw_reason = (f"算法引擎{'可用' if vendor_ok else '未就绪'}；采集硬件：{hp.get('detail') or vendor_reason}；"
                             '实时核验控件：未接入')
                if live_reason:
                    hw_reason += f'（{live_reason}）'
                note = (
                    f'尚未接入{fdef["label"]}的现场实时采集驱动与核验控件：当前仅支持导入采集器导出文件做模板联调。'
                    '为避免配入门禁策略后现场无法完成核验（尤其「全部通过」锁死门禁），暂不开放勾选。'
                )
        item = dict(fdef)
        nfc_cards = nfc_mod.list_nfc_cards(store, subject) if (subject and k == 'nfc') else []
        policy_selectable = True
        policy_block_note = ''
        if k == 'voiceprint':
            policy_selectable = False
            policy_block_note = '（已禁止作为认证因子，仅可录入声纹模板供数字口令比对）'
        elif k == 'nfc':
            policy_block_note = '（仅作辅助因子：须与人脸/签名/声纹数字口令组成全部通过 all）'
        item.update({
            'enrolled': enrolled_cache[k]['enrolled'],
            'legacy_voice_only': legacy_voice if fdef['modality'] == 'voiceprint' else False,
            'hardware_ok': bool(hw_ok),
            'hardware_present': bool(hw_present_flag),
            'engine_ok': bool(engine_ok_flag),
            'live_verify_supported': bool(live_ver_supported),
            'hardware_detail': hw_reason,
            'selectable': bool(selectable),
            'policy_selectable': bool(policy_selectable),
            'enrollable_here': bool(enrollable_local),
            'note': (note + policy_block_note) if policy_block_note and policy_block_note not in note else note,
            'mic_probe': mic if fdef['modality'] == 'voiceprint' else None,
            'nfc_reader': nfc_hw if k == 'nfc' else None,
            'nfc_cards': nfc_cards,
            'nfc_card_count': len(nfc_cards),
        })
        out.append(item)
    return out


def _entry_for_factor(store: Any, subject: str, key: str, device_id: Optional[str] = None,
                      device_aliases: Optional[Dict[str, str]] = None):
    modality = factor_modality(key)
    if device_id and hasattr(store, '_conn'):
        from .device_scope import local_scope_allows
        from .types import BioTemplate as _BT
        with store._lock, store._conn() as _c:
            _rows = _c.execute(
                'SELECT template, meta FROM bio_templates WHERE subject=? AND modality=? '
                'ORDER BY quality DESC', (subject, modality)).fetchall()
        for _r in _rows:
            try:
                _sql_meta = json.loads(_r['meta'] or '{}')
            except Exception:
                _sql_meta = {}
            if not local_scope_allows(_sql_meta, device_id, device_aliases):
                continue
            try:
                _t = _BT.decode(store.cipher.decrypt(_r['template']))
            except Exception:
                continue
            if not local_scope_allows(getattr(_t, 'meta', None), device_id, device_aliases):
                continue
            if modality == 'voiceprint':
                from .engines.voiceprint import is_v2_voice_template as _is_v2
                if not _is_v2(_t):
                    continue
            return _t
        # 明确指定了发生设备时：本设备无授权模板即拒绝该因子，禁止回退到跨设备未过滤模板
        return None
    if modality == 'voiceprint':
        t = find_v2_voice_template(store, subject)
        return t  # BioTemplate 或 None
    e = store.get_entry(subject, modality, device_id=None)
    return e.template if e is not None else None


def sample_from_payload_for_factor(key: str, payload: Dict[str, Any]) -> Optional[BioSample]:
    """从 API 请求体构造某因子的 ``BioSample``（纯函数，供 Web/终端 API 复用）。"""
    sub = payload.get('sample') if isinstance(payload.get('sample'), dict) else payload
    if not isinstance(sub, dict):
        sub = {}
    modality = factor_modality(key)
    if modality == 'nfc':
        raw_uid = sub.get('uid') or sub.get('uid_hex') or sub.get('card_uid') or sub.get('uid_text')
        if not raw_uid:
            return None
        try:
            norm_uid = nfc_mod.normalize_uid(raw_uid)
        except Exception:
            return None
        out_nfc: Dict[str, Any] = {
            'uid': norm_uid,
            'label': str(sub.get('label') or sub.get('card_label') or '')[:40],
            'card_kind': str(sub.get('card_kind') or 'iso14443')[:40],
        }
        # 加密卡一次性挑战应答字段（公开随机数与 HMAC 摘要，非秘密；是否必需由库内卡片安全模式决定）
        for k in ('challenge_id', 'nonce', 'proof'):
            val = str(sub.get(k) or '').strip()
            if val:
                out_nfc[k] = val[:160]
        return BioSample('nfc', out_nfc)
    if modality == 'signature':
        if isinstance(sub.get('strokes'), (list, dict, str)) or sub.get('image_base64') or sub.get('image'):
            return sample_from_signature_dict(sub)
        return None
    if modality == 'voiceprint':
        from .engines.audio_utils import read_wav
        import base64
        raw = None
        b64 = sub.get('audio_base64') or sub.get('audio') or sub.get('wav_base64')
        if b64:
            s = str(b64)
            if ',' in s and s.strip().startswith('data:'):
                s = s.split(',', 1)[1]
            raw = base64.b64decode(s)
        # 安全：API 解析器不接受服务端本地文件路径（path），只接受 base64 数据，防止任意路径文件读取
        if not raw:
            return None
        wav, sr = read_wav(raw)
        return BioSample.audio(wav, sr)
    if modality in ('face', 'fingerprint', 'palmprint', 'vein', 'iris', 'retina'):
        import cv2
        import numpy as np
        import base64
        raw = None
        b64 = sub.get('image_base64') or sub.get('image')
        if b64:
            s = str(b64)
            if ',' in s and s.strip().startswith('data:'):
                s = s.split(',', 1)[1]
            raw = base64.b64decode(s)
        if not raw:
            return None
        img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        return BioSample.image(img) if img is not None else None
    return None


def evaluate_factors(
    service: Any,
    store: Any,
    subject: str,
    samples: Dict[str, Any],
    *,
    policy: Optional[Dict[str, Any]] = None,
    policy_store: Optional[PolicyStore] = None,
    challenge_digits: Optional[str] = None,
    config_manager: Any = None,
    require_face_liveness: Optional[bool] = None,
    signature_threshold: Optional[float] = None,
    pre_results: Optional[Dict[str, Dict[str, Any]]] = None,
    nfc_live_secret: Optional[bytes] = None,
    nfc_challenge_store: Any = None,
    device_id: Optional[str] = None,
    device_aliases: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """按主体策略评估已采集因子，支持分步核验（未提供的因子列入 ``missing`` 继续采集）。

    ``samples`` 为 ``{factor_key: BioSample 或 dict}``；仅对 policy.factors 中的键生效。
    ``pre_results`` 可传入本次会话中先前已经通过的因子结果（如主屏人脸已过），未重复提交样本时直接沿用。
    返回值中 ``passed=True`` 当且仅当按 ``rule`` 满足放行条件。
    """
    ps = policy_store or PolicyStore(store)
    pol = policy if policy is not None else ps.effective(subject)
    if not pol or not pol.get('configured', True) or not pol.get('enabled', True) or not pol.get('factors'):
        return {'subject': subject, 'configured': False, 'passed': False, 'done': False,
                'missing': [], 'results': {}, 'reason': '该人员未配置多因子策略，走默认人脸核验'}

    rule = pol.get('rule') if pol.get('rule') in ('all', 'any') else 'all'
    # 防御未知/历史遗留因子键：只评估受支持的因子，避免下方 FACTOR_MAP[f] 抛 KeyError
    required = [str(f) for f in (pol.get('factors') or []) if str(f) in FACTOR_MAP]
    if not required:
        return {'subject': subject, 'configured': False, 'passed': False, 'done': False,
                'missing': [], 'results': {}, 'reason': '策略中没有受支持的认证因子，走默认人脸核验'}

    # 运行时纵深防御（防数据库被手工塞入脏策略、防旧会话残留因子、防联调接口误放行自由朗读）：
    # 1) 自由朗读声纹 voiceprint 一律拒绝（包括 pre_results 里残留的已通过结果）；
    # 2) 非联调策略下，NFC 单因子或 any 含 NFC 一律 fail-closed。
    #    注：pol['override']=True 只由 Web 超管测试台 override_policy 分支内部打上（持久化策略表无此列），
    #    供超管单卡硬件联调用；该联调接口不签发会话、不开门禁锁。
    blocked_reason = ''
    if 'voiceprint' in required:
        blocked_reason = '安全策略已禁用「声纹·自由朗读」认证：认证必须朗读数字口令（voice_challenge）'
    elif not bool(pol.get('override')) and (set(required) == {'nfc'} or (rule == 'any' and 'nfc' in required)):
        blocked_reason = '安全策略拦截：NFC 仅作辅助因子，须与生物特征/声纹数字口令组成「全部通过 (all)」，禁止单独放行或用于任一通过规则'
    if blocked_reason:
        blocked_results = {
            f: {'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'fail',
                'passed': False, 'score': 0.0, 'reason': blocked_reason}
            for f in required
        }
        return {
            'subject': subject, 'configured': True, 'rule': rule, 'factors': required,
            'passed': False, 'done': True, 'missing': [],
            'results': blocked_results, 'reason': blocked_reason,
            'challenge_digits': None,
        }
    # 中央纵深防御：黑名单人员禁止通过任何多因子组合核验放行（Web 与 Qt 共用）
    if not bool(pol.get('override')) and str(subject or '').strip():
        try:
            from pathlib import Path as _P
            from .device_scope import is_blacklisted_subject
            _dbp = getattr(store, 'db_path', None)
            _dd = None
            if _dbp:
                _pp = _P(str(_dbp)).resolve().parent
                _dd = str(_pp if _pp.name.lower() == 'dd' else _pp)
            if is_blacklisted_subject(str(subject).strip(), db_dir=_dd, config_manager=config_manager):
                _br = '黑名单人员，禁止核验放行'
                return {
                    'subject': subject, 'configured': True, 'rule': rule, 'factors': required,
                    'passed': False, 'done': True, 'missing': [], 'blacklisted': True,
                    'results': {f: {'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'fail',
                                    'passed': False, 'score': 0.0, 'reason': _br} for f in required},
                    'reason': _br, 'challenge_digits': None,
                }
        except Exception:
            _er = '名单黑名单状态读取异常，安全起见禁止核验放行'
            return {
                'subject': subject, 'configured': True, 'rule': rule, 'factors': required,
                'passed': False, 'done': True, 'missing': [], 'blacklisted': False,
                'results': {f: {'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'fail',
                                'passed': False, 'score': 0.0, 'reason': _er} for f in required},
                'reason': _er, 'challenge_digits': None,
            }
    vset = voice_settings(config_manager)
    sig_th = float(signature_threshold) if signature_threshold is not None else float(
        signature_calibration_settings(config_manager)['threshold'])
    # 人脸活体默认开启：仅在服务端显式配置 liveness_mode=off 时才关闭；调用方未传（None）不降级
    if require_face_liveness is not None:
        face_live_default = bool(require_face_liveness)
    else:
        face_live_default = True
        if config_manager is not None:
            try:
                k_mode = str((config_manager.get_section('Kiosk') or {}).get('liveness_mode') or 'strict').strip().lower()
                w_mode = str((config_manager.get_section('WebAuth') or {}).get('face_liveness_mode') or '').strip().lower()
                face_live_default = ((w_mode or k_mode) != 'off')
            except Exception:
                face_live_default = True

    results: Dict[str, Any] = {}
    missing: List[str] = []
    pre_results = pre_results or {}
    for f in required:
        sample = samples.get(f)
        if sample is None:
            pre = pre_results.get(f)
            if pre and pre.get('passed'):
                results[f] = dict(pre)
                results[f].setdefault('factor', f)
                results[f].setdefault('label', FACTOR_MAP[f]['label'])
                results[f]['state'] = 'pass'
                results[f]['reason'] = pre.get('reason') or '已通过（本次会话内已完成）'
            else:
                missing.append(f)
                results[f] = {'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'missing',
                              'passed': False, 'score': 0.0, 'reason': '待采集该因子'}
            continue
        if isinstance(sample, dict) and 'kind' not in sample and 'modality' not in sample:
            # 允许传 raw dict 表示轨迹（signature）或自动按因子解析
            sample = sample_from_payload_for_factor(f, {'sample': sample})
        elif isinstance(sample, dict) and 'kind' in sample:
            sample = BioSample(sample['kind'], sample['data'], sample.get('meta') or {})
        if sample is None:
            missing.append(f)
            results[f] = {'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'missing',
                          'passed': False, 'score': 0.0, 'reason': '样本为空或格式无法解析'}
            continue

        try:
            if f == 'voice_challenge':
                # 安全铁律：文本挑战因子绝不允许因缺少口令文本而静默降级为「无防回放」的自由声纹比对
                if not str(challenge_digits or '').strip():
                    results[f] = {
                        'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'fail',
                        'passed': False, 'score': 0.0,
                        'threshold': float(vset['voice_threshold']), 'content_score': None,
                        'reason': '缺少本次随机数字口令，防回放校验拒绝降级；请重新下发口令后朗读',
                    }
                    continue
                audio_src = sample.data if isinstance(sample, BioSample) and sample.kind == 'audio' else sample
                if device_id:
                    from .device_scope import meta_allows_device
                    _vt = find_v2_voice_template(store, subject)
                    if _vt is not None and not meta_allows_device(_vt.meta, device_id, device_aliases):
                        results[f] = {
                            'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'fail',
                            'passed': False, 'score': 0.0, 'threshold': float(vset['voice_threshold']),
                            'reason': '声纹特征仅授权在指定设备使用，当前设备不在授权范围内',
                        }
                        continue
                out = voice_challenge.verify_voice_factor(
                    service, store, subject, audio_src,
                    target_digits=challenge_digits,
                    voice_threshold=vset['voice_threshold'],
                    content_threshold=vset['content_threshold'],
                    require_liveness=vset['voice_liveness'],
                )
                results[f] = {
                    'factor': f, 'label': FACTOR_MAP[f]['label'],
                    'state': 'pass' if out['passed'] else 'fail',
                    'passed': bool(out['passed']),
                    'score': float(out.get('voice_score') or 0.0),
                    'threshold': float(vset['voice_threshold']),
                    'voice_score': out.get('voice_score'),
                    'content_score': (out.get('content') or {}).get('score'),
                    'reason': out.get('reason') or ('' if out['passed'] else '声纹或口令内容未通过'),
                }
                continue

            if f == 'nfc':
                results[f] = nfc_mod.verify_nfc_for_subject(
                    store, subject, sample,
                    nfc_challenge_store=nfc_challenge_store,
                    _live_card_secret=nfc_live_secret,
                    device_id=device_id,
                    device_aliases=device_aliases,
                )
                continue

            if device_id:
                tmpl = _entry_for_factor(store, subject, f, device_id=device_id, device_aliases=device_aliases)
            else:
                tmpl = _entry_for_factor(store, subject, f)
            if tmpl is not None and device_id:
                from .device_scope import meta_allows_device
                if not meta_allows_device(getattr(tmpl, 'meta', {}) or {}, device_id, device_aliases):
                    results[f] = {
                        'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'fail',
                        'passed': False, 'score': 0.0, 'threshold': 0.0,
                        'reason': f'{FACTOR_MAP[f]["label"]}仅授权在指定设备使用，当前设备不在授权范围内',
                    }
                    continue
            if tmpl is None:
                extra = '（若为旧版声纹模板请重新录入）' if factor_modality(f) == 'voiceprint' else ''
                results[f] = {'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'fail',
                              'passed': False, 'score': 0.0,
                              'reason': f'{FACTOR_MAP[f]["label"]} 未录入可用模板{extra}'}
                continue

            modality = factor_modality(f)
            engine = service.registry.resolve(modality)
            if f == 'voiceprint':
                th = vset['voice_threshold']
            elif modality == 'signature':
                th = sig_th
            elif f == 'face':
                th = float(engine.threshold)
            else:
                th = float(engine.threshold)
            if modality == 'signature':
                if not isinstance(sample, BioSample) or sample.kind != 'strokes':
                    results[f] = {
                        'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'fail',
                        'passed': False, 'score': 0.0, 'threshold': float(th),
                        'reason': '手写签名核验须现场动态书写笔迹，不接受静态签名图片',
                    }
                    continue
                use_live = True
            elif f == 'face':
                use_live = face_live_default
            elif f == 'voiceprint':
                use_live = bool(vset.get('voice_liveness', False))
            else:
                use_live = False
            r = service.match_one(
                modality, sample, device_id=None,
                candidates=[(subject, tmpl)],
                threshold=th, require_liveness=use_live,
            )
            reason = '' if r.passed else (
                (r.details or {}).get('reason') if isinstance(r.details, dict) else ''
            ) or f'相似度 {r.score:.3f} 低于阈值 {th:.3f}'
            results[f] = {
                'factor': f, 'label': FACTOR_MAP[f]['label'],
                'state': 'pass' if r.passed else 'fail',
                'passed': bool(r.passed), 'score': float(r.score), 'threshold': float(th),
                'reason': reason,
            }
        except Exception as exc:
            results[f] = {'factor': f, 'label': FACTOR_MAP[f]['label'], 'state': 'error',
                          'passed': False, 'score': 0.0, 'reason': f'核验异常: {exc}'}

    pass_flags = [bool(results[f]['passed']) for f in required if f in results]
    if rule == 'any':
        passed = any(pass_flags)
        done = passed or not missing
    else:
        passed = (not missing) and all(bool(results[f]['passed']) for f in required)
        done = not missing

    if passed:
        reason = '多因子核验通过'
    elif missing:
        labels = '、'.join(FACTOR_MAP[m]['label'] for m in missing)
        failed_labels = '、'.join(FACTOR_MAP[k]['label'] for k in required if k not in missing and not results[k]['passed'])
        reason = (f'{failed_labels} 未通过；' if failed_labels else '') + f'还需完成：{labels}'
    else:
        failed_labels = '、'.join(FACTOR_MAP[k]['label'] for k in required if not results[k]['passed'])
        reason = f'未通过因子：{failed_labels}'

    return {
        'subject': subject, 'configured': True, 'rule': rule, 'factors': required,
        'passed': bool(passed), 'done': bool(done), 'missing': missing,
        'results': results, 'reason': reason,
        'challenge_digits': challenge_digits if 'voice_challenge' in required else None,
    }
