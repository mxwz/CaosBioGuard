"""WxPusher 微信消息推送渠道。

    POST https://wxpusher.zjiecode.com/api/send/message
    {"appToken": "...", "content": "...", "summary": "...", "contentType": 1,
     "uids": ["UID_xxx"], "topicIds": [123]}

文档：https://wxpusher.zjiecode.com/docs/
"""
import json
from urllib import request

from registry.base import PluginInfo

from ...base import Event, NotifyChannel


class WxPusherChannel(NotifyChannel):
    name = 'wxpusher'
    display_name = 'WxPusher 微信推送'
    config_section = 'Notify.WxPusher'
    config_fields = [
        {'name': 'apptoken', 'label': 'AppToken', 'type': 'password', 'required': True, 'secret': True},
        {'name': 'uids', 'label': '接收人 UID（逗号分隔）', 'type': 'text', 'required': False},
        {'name': 'topic_ids', 'label': '主题 ID（逗号分隔，可选）', 'type': 'text', 'required': False},
        {'name': 'url', 'label': '消息附带链接（可选）', 'type': 'text', 'required': False},
    ]

    def validate(self, config: dict) -> list:
        errors = super().validate(config)
        if not str(config.get('uids', '')).strip() and not str(config.get('topic_ids', '')).strip():
            errors.append('接收人 UID 或主题 ID（至少填一个）')
        return errors

    def send(self, config: dict, event: Event) -> bool:
        app_token = str(config.get('apptoken', '')).strip()
        if not app_token:
            raise ValueError('WxPusher AppToken 未配置')
        uids = [u.strip() for u in str(config.get('uids', '')).split(',') if u.strip()]
        topic_ids = []
        for item in str(config.get('topic_ids', '')).split(','):
            item = item.strip()
            if item.isdigit():
                topic_ids.append(int(item))
        if not uids and not topic_ids:
            raise ValueError('WxPusher 需要至少一个接收人 UID 或主题 ID')

        summary = f"[CaosBioGuard][{event.level}] {event.title or event.type}"
        content = event.content or ''
        if event.meta:
            content += '<br><br><b>详情</b><br>' + '<br>'.join(
                f'{k}: {v}' for k, v in event.meta.items())
        payload = {
            'appToken': app_token,
            'content': content,
            'summary': summary[:99],
            'contentType': 2,  # 2 = HTML
        }
        if uids:
            payload['uids'] = uids
        if topic_ids:
            payload['topicIds'] = topic_ids
        url = str(config.get('url', '')).strip()
        if url:
            payload['url'] = url
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = request.Request(url='https://wxpusher.zjiecode.com/api/send/message',
                              data=data, headers={'Content-Type': 'application/json'},
                              method='POST')
        with request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode('utf-8', 'ignore')
        try:
            result = json.loads(raw)
        except Exception:
            return resp.status < 400
        return resp.status < 400 and int(result.get('code', 0)) == 1000


INFO = PluginInfo(
    name='wxpusher',
    display_name='WxPusher 微信推送',
    description='WxPusher：按 UID 或主题推送到微信',
    origin='system',
    entry=WxPusherChannel(),
    tags=['通知', '微信', 'WxPusher'],
)
