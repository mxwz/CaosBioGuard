"""边缘安全服务：只做一件事——让有权限的管理端清空端侧管理员 PIN。

为什么要有它
------------
端侧 PIN 设计上就是「忘不了就进不去」的现场凭证，正常情况下应该由现场的人
重新设置。但运维总会遇到现场无人（设备挂在门外、屏幕在机柜里）却必须换管理员
的情况，这时唯一可行的路径是后台在下发，而**不是**后台替用户决定 PIN：

- 这里只做「清空」，绝不设置具体 PIN：新 PIN 仍由现场那个人自己定，避免远程
  长期持有一个能进管理台的固定口令；
- 必须显式 ``confirm``，不做一键误触；
- 没有离线降级：端侧界面没起本机 IPC（没运行/``--preview``）时返回 409，
  一个字节都不改，否则会出现「云端以为清了、现场旧 PIN 还在」；
- 鉴权复用云边同步那套 HMAC / Bearer token，不额外开口子。

云端侧调用方：``POST /api/edge/security/pin-reset``，body ``{"confirm": true}``。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from flask import Blueprint, jsonify, request

from web_admin import edge_auth


def create_edge_security_blueprint(config_manager,
                                   base_dir: str | os.PathLike) -> Blueprint:
    bp = Blueprint('edge_security', __name__)
    live_dir = Path(base_dir) / 'dd' / 'live'

    @bp.route('/api/edge/security/pin-reset', methods=['POST'])
    def pin_reset():
        if not edge_auth.authorized(config_manager, request):
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401

        payload = request.get_json(silent=True) or {}
        if payload.get('confirm') not in (True, 'true', '1', 1):
            return jsonify({'ok': False,
                            'message': '需要显式确认：body 传 {"confirm": true}'}), 400

        receipt: Optional[dict] = edge_auth.ipc_post(
            live_dir, '/admin/pin/reset', {'confirm': True}, timeout=6.0)
        if receipt is None:
            return jsonify({
                'ok': False,
                'message': '端侧界面没在运行（没有本机 IPC），未做任何修改；'
                           '请在现场或 SSH 里清空 [Terminal] admin_pin',
            }), 409
        status = 200 if receipt.get('ok') else 409
        return jsonify(receipt), status

    return bp
