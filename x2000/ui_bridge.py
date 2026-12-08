"""X2000 与端侧 UI 之间的最小桥接数据（不含 Qt）。

X2000 的采集与比对都在模组内部完成，主机拿不到逐帧视频，只有：

- ``device.face_state``：人脸/手掌是否在框内、远近、遮挡、方向；
- ``verify.result``：谁通过了、用什么方式通过、失败原因。

所以终端界面只需要两样东西：**引导文案** 和 **一次识别的标准化结果**。
这里集中做这两件事，Qt 线程/窗口只负责显示，方便离线测试。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Tuple

from . import constants as C
from .events import VerifyOutcome

# 引导语气：ok=可以继续（绿）/ warn=要调整（黄）/ idle=等待（灰）
TONE_OK = 'ok'
TONE_WARN = 'warn'
TONE_IDLE = 'idle'

IDLE_GUIDE = '请正对 X2000 模组 · 人脸 35–100cm / 掌静脉 15–35cm'
OFFLINE_GUIDE = 'X2000 模组未连接 · 检查串口与供电'


def _state_code(data: Any) -> int:
    if isinstance(data, dict):
        value = data.get('state', -1)
    else:
        value = getattr(data, 'state', -1)
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def face_guide(data: Any) -> Tuple[str, str]:
    """把一条 ``FACE_STATE`` 映射成终端引导语与语气。"""
    code = _state_code(data)
    if code == C.FACE_STATE_NORMAL:
        return '已检测到人脸 · 请保持不动', TONE_OK
    if code == C.FACE_STATE_HAND_NORMAL:
        return '掌静脉已就位 · 请保持手掌稳定', TONE_OK
    if code == C.FACE_STATE_NOFACE:
        return IDLE_GUIDE, TONE_IDLE

    if code in (C.FACE_STATE_TOOUP, C.FACE_STATE_TOODOWN,
                C.FACE_STATE_TOOLEFT, C.FACE_STATE_TOORIGHT):
        where = {C.FACE_STATE_TOOUP: '偏上', C.FACE_STATE_TOODOWN: '偏下',
                 C.FACE_STATE_TOOLEFT: '偏左', C.FACE_STATE_TOORIGHT: '偏右'}[code]
        return f'人脸{where} · 请对准模组中心', TONE_WARN
    if code == C.FACE_STATE_FAR:
        return '请靠近一点 · 人脸 35–100cm', TONE_WARN
    if code == C.FACE_STATE_CLOSE:
        return '请后退一点 · 人脸 35–100cm', TONE_WARN
    if code in (C.FACE_STATE_EYEBROW_OCCLUSION, C.FACE_STATE_EYE_OCCLUSION,
                C.FACE_STATE_FACE_OCCLUSION):
        return '请露出完整面部 · 摘掉口罩/眼镜等遮挡', TONE_WARN
    if code == C.FACE_STATE_DIRECTION_ERROR:
        return '人脸方向不匹配 · 请正对模组', TONE_WARN
    if code in (C.FACE_STATE_EYE_CLOSE_OPEN, C.FACE_STATE_EYE_CLOSE,
                C.FACE_STATE_EYE_CLOSE_UNKNOWN):
        return '请按提示完成睁眼/闭眼', TONE_WARN

    if code in (C.FACE_STATE_HAND_TOOUP, C.FACE_STATE_HAND_TOODOWN,
                C.FACE_STATE_HAND_TOOLEFT, C.FACE_STATE_HAND_TOORIGHT):
        return '手掌偏离中心 · 请对准模组', TONE_WARN
    if code == C.FACE_STATE_HAND_FAR:
        return '手掌太远 · 掌静脉 15–35cm', TONE_WARN
    if code == C.FACE_STATE_HAND_CLOSE:
        return '手掌太近 · 掌静脉 15–35cm', TONE_WARN

    return C.face_state_name(code), TONE_WARN


def should_report(outcome: VerifyOutcome) -> bool:
    """这次失败值不值得弹结果：没人脸的超时不要刷屏。"""
    if outcome.success:
        return True
    if int(outcome.result) in (C.MR_FAILED4_LIVENESSCHECK,
                               C.MR_FAILED4_UNKNOWN_HANDUSER,
                               C.MR_FAILED4_HANDENROLLED):
        return True
    return any(_state_code(s) not in (C.FACE_STATE_NOFACE, -1)
               for s in outcome.face_states)


@dataclass(frozen=True)
class RecognitionPayload:
    """终端可直接消费的一次识别结果（再转成 ``FaceResult``）。"""

    passed: bool
    name: str
    score: float
    liveness: float
    latency_ms: float
    reason: str
    modality: str
    user_id: int = 0
    admin: int = 0


def payload_from_outcome(outcome: VerifyOutcome) -> RecognitionPayload:
    """把模组结果翻译成终端文案；名字为空时用 ``X2000-编号``。"""
    if outcome.success:
        name = (outcome.user_name or '').strip()
        if not name:
            name = f'X2000-{int(outcome.user_id):04d}' if outcome.user_id else 'X2000 用户'
        modality = ('palmprint' if int(outcome.unlock_status) == C.UNLOCK_PALM_SUCCESS
                    else 'face')
        return RecognitionPayload(
            passed=True, name=name, score=1.0, liveness=1.0,
            latency_ms=max(0.0, float(outcome.elapsed) * 1000.0),
            reason=(outcome.unlock_text or 'X2000 识别通过'),
            modality=modality, user_id=int(outcome.user_id), admin=int(outcome.admin))

    result = int(outcome.result)
    if result == C.MR_FAILED4_UNKNOWN_HANDUSER:
        reason = '未注册用户 · 请先在模组录入人脸/掌静脉'
    elif result == C.MR_FAILED4_LIVENESSCHECK:
        reason = '活体未通过 · 请本人正对模组'
    elif result == C.MR_FAILED4_HANDENROLLED:
        reason = '该用户已录入 · 无需重复注册'
    elif result == C.MR_FAILED4_TIMEOUT:
        reason = '识别超时 · 请重试'
    else:
        reason = outcome.error or outcome.result_text
    return RecognitionPayload(
        passed=False, name='', score=0.0, liveness=0.0,
        latency_ms=max(0.0, float(outcome.elapsed) * 1000.0),
        reason=reason, modality='face', user_id=int(outcome.user_id),
        admin=int(outcome.admin))
