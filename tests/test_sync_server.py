"""接收端 /api/sync/events 的签名、幂等与统计接口测试。"""

import json
import os
import tempfile
import time
import unittest

from flask import Flask

from biometrics.sync import canonical_json, sign_payload
from biometrics.sync_server import SyncInbox, init_sync_receiver


class FakeConfig:
    def __init__(self, section):
        self.section = section

    def get_section(self, name):
        return dict(self.section) if name == 'Sync' else {}

    def set_section(self, name, values):
        if name == 'Sync':
            self.section.update({k: str(v) for k, v in values.items()})


class SyncReceiverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = FakeConfig({'secret': 's3cret', 'endpoint': 'http://127.0.0.1:6100/api/sync/events',
                               'device_id': 'edge-1'})
        self.app = Flask(__name__)
        self.inbox = init_sync_receiver(self.app, self.cfg, os.path.join(self.tmp, 'inbox.db'))
        self.client = self.app.test_client()

    def _post(self, events, secret='s3cret', ts=None):
        envelope = {'device_id': 'edge-1', 'events': events, 'sent_at': time.time()}
        body = canonical_json(envelope)
        ts = int(ts if ts is not None else time.time())
        headers = {'Content-Type': 'application/json',
                   'X-Caos-Device': 'edge-1',
                   'X-Caos-Timestamp': str(ts),
                   'X-Caos-Signature': sign_payload(secret, ts, body)}
        return self.client.post('/api/sync/events', data=body.encode('utf-8'), headers=headers)

    def test_accept_then_duplicate(self):
        events = [{'idempotency_key': 'k1', 'type': 'access',
                   'payload': {'subject': '张三', 'passed': True}, 'created_at': 1.0}]
        first = self._post(events)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()['accepted'], ['k1'])
        second = self._post(events)
        self.assertEqual(second.get_json()['duplicates'], ['k1'])
        self.assertEqual(self.inbox.stats()['total'], 1)

    def test_reject_bad_signature(self):
        resp = self._post([{'idempotency_key': 'k2', 'type': 'access', 'payload': {}}],
                          secret='wrong')
        self.assertEqual(resp.status_code, 401)

    def test_reject_stale_timestamp(self):
        resp = self._post([{'idempotency_key': 'k3', 'type': 'access', 'payload': {}}],
                          ts=time.time() - 3600)
        self.assertEqual(resp.status_code, 401)

    def test_missing_secret_returns_503(self):
        self.cfg.section['secret'] = ''
        resp = self._post([{'idempotency_key': 'k4', 'type': 'access', 'payload': {}}], secret='')
        self.assertEqual(resp.status_code, 503)

    def test_settings_roundtrip_and_generate_secret(self):
        resp = self.client.post('/api/sync/settings', json={'endpoint': 'http://127.0.0.1:6100/api/sync/events',
                                                            'generate_secret': True})
        data = resp.get_json()
        self.assertTrue(data['has_secret'])
        self.assertEqual(data['endpoint'], 'http://127.0.0.1:6100/api/sync/events')
        self.assertTrue(self.cfg.section['secret'])


if __name__ == '__main__':
    unittest.main()
