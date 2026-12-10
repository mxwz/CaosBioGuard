"""Server酱（方糖）通知渠道。

Server酱 Turbo 版：一条 GET/POST 即可推送到微信。
    https://sctapi.ftqq.com/<SendKey>.send
文档：https://sct.ftqq.com/
"""
import json
from urllib import parse, request

from registry.base import PluginInfo

from ...base import Event, NotifyChannel


class ServerChanChannel(NotifyChannel):
    name = 'serverchan'
    display_name = 'Server酱（方糖）'
    config_section = 'Notify.ServerChan'
    config_fields = [
        {'name': 'sendkey', 'label': 'SendKey', 'type': 'password', 'required': True, 'secret': True},
        {'name': 'channel', 'label': '消息通道编号（可选，如 9）', 'type': 'text', 'required': False},
    ]

    def send(self, config: dict, event: Event) -> bool:
        sendkey = str(config.get('sendkey', '')).strip()
        if not sendkey:
            raise ValueError('Server酱 SendKey 未配置')
        url = f'https://sctapi.ftqq.com/{sendkey}.send'
        title = f"[CaosBioGuard][{event.level}] {event.title or event.type}"
        body = event.content or ''
        if event.meta:
            body += '\n\n---\n' + '\n'.join(f'{k}: {v}' for k, v in event.meta.items())
        form = {'title': title[:32], 'desp': body}
        channel = str(config.get('channel', '')).strip()
        if channel:
            form['channel'] = channel
        data = parse.urlencode(form).encode('utf-8')
        req = request.Request(url, data=data, method='POST')
        with request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode('utf-8', 'ignore')
        try:
            payload = json.loads(raw)
        except Exception:
            return resp.status < 400
        return resp.status < 400 and int(payload.get('code', 0)) == 0


INFO = PluginInfo(
    name='serverchan',
    display_name='Server酱（方糖）',
    description='Server酱 Turbo：推送到微信服务号',
    origin='system',
    entry=ServerChanChannel(),
    tags=['通知', '微信', 'Server酱'],
)
