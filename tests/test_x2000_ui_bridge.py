"""X2000 → 终端 UI 的纯数据桥接测试（不需要 Qt、不需要硬件）。"""

from x2000 import constants as C
from x2000.events import VerifyOutcome
from x2000.ui_bridge import (
    IDLE_GUIDE,
    TONE_OK,
    TONE_WARN,
    face_guide,
    payload_from_outcome,
    should_report,
)


def test_face_guide_normal_and_hand():
    assert face_guide({'state': C.FACE_STATE_NORMAL}) == ('已检测到人脸 · 请保持不动', TONE_OK)
    assert face_guide({'state': C.FACE_STATE_HAND_NORMAL})[1] == TONE_OK
    assert face_guide({'state': C.FACE_STATE_NOFACE})[0] == IDLE_GUIDE


def test_face_guide_distance_and_position():
    text, tone = face_guide({'state': C.FACE_STATE_FAR})
    assert '靠近' in text and tone == TONE_WARN
    text, tone = face_guide({'state': C.FACE_STATE_HAND_TOOLEFT})
    assert '手掌' in text and tone == TONE_WARN
    # 完全未知的状态也不能抛异常，直接把状态名交给 UI
    assert face_guide({'state': 250})[1] == TONE_WARN


def test_payload_success_face_and_palm():
    face = VerifyOutcome(True, 0, user_id=7, user_name='张三',
                         unlock_status=C.UNLOCK_FACE_SUCCESS, elapsed=0.4)
    payload = payload_from_outcome(face)
    assert payload.passed and payload.name == '张三'
    assert payload.modality == 'face'
    assert payload.latency_ms == 400.0

    palm = VerifyOutcome(True, 0, user_id=8, user_name='', unlock_status=C.UNLOCK_PALM_SUCCESS)
    payload = payload_from_outcome(palm)
    assert payload.name == 'X2000-0008'
    assert payload.modality == 'palmprint'


def test_payload_failures_are_readable():
    unknown = VerifyOutcome(False, C.MR_FAILED4_UNKNOWN_HANDUSER)
    assert '未注册' in payload_from_outcome(unknown).reason
    live = VerifyOutcome(False, C.MR_FAILED4_LIVENESSCHECK)
    assert '活体' in payload_from_outcome(live).reason
    timeout = VerifyOutcome(False, C.MR_FAILED4_TIMEOUT)
    assert payload_from_outcome(timeout).passed is False


def test_should_report_skips_empty_timeout():
    # 全程没人脸的超时：不要每 10 秒弹一次失败横幅
    assert should_report(VerifyOutcome(False, C.MR_FAILED4_TIMEOUT)) is False
    # 出现过人脸后再超时/活体失败：要报
    with_face = VerifyOutcome(False, C.MR_FAILED4_TIMEOUT,
                              face_states=[{'state': C.FACE_STATE_NORMAL}])
    assert should_report(with_face) is True
    assert should_report(VerifyOutcome(False, C.MR_FAILED4_LIVENESSCHECK)) is True
    assert should_report(VerifyOutcome(True, 0)) is True
