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
        self.app.secret_key = 'test-secret'
        self.inbox = init_sync_receiver(self.app, self.cfg, os.path.join(self.tmp, 'inbox.db'))
        self.client = self.app.test_client()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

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

    def test_settings_defaults_to_localhost_6100(self):
        self.cfg.section['endpoint'] = ''
        data = self.client.get('/api/sync/settings').get_json()
        self.assertEqual(data['host'], 'localhost')
        self.assertEqual(data['port'], 6100)
        self.assertEqual(data['scheme'], 'http')
        self.assertEqual(data['endpoint'], 'http://localhost:6100/api/sync/events')

    def test_settings_host_port_roundtrip(self):
        resp = self.client.post('/api/sync/settings', json={
            'scheme': 'https', 'host': 'cloud.example.com', 'port': 443,
            'device_id': 'edge-2',
        })
        data = resp.get_json()
        self.assertEqual(data['endpoint'], 'https://cloud.example.com:443/api/sync/events')
        self.assertEqual(data['host'], 'cloud.example.com')
        self.assertEqual(data['port'], 443)
        self.assertEqual(self.cfg.section['device_id'], 'edge-2')

    def _post_conflict(self, payload, secret='s3cret', ts=None):
        body = canonical_json(payload)
        ts = int(ts if ts is not None else time.time())
        headers = {'Content-Type': 'application/json',
                   'X-Caos-Timestamp': str(ts),
                   'X-Caos-Signature': sign_payload(secret, ts, body)}
        return self.client.post('/api/sync/conflicts', data=body.encode('utf-8'), headers=headers)

    def test_conflict_record_is_deduped(self):
        payload = {'object_key': '张三\x00admin', 'kind': 'both_modified',
                   'local': {'groups': 'vip'}, 'remote': {'groups': 'all'}, 'device_id': 'edge-1'}
        first = self._post_conflict(payload)
        self.assertEqual(first.status_code, 200)
        second = self._post_conflict(payload)
        self.assertEqual(second.get_json()['id'], first.get_json()['id'])
        self.assertEqual(len(self.inbox.list_conflicts()), 1)

    def test_conflict_rejects_bad_signature(self):
        resp = self._post_conflict({'object_key': 'x', 'kind': 'both_modified',
                                    'local': {}, 'remote': {}}, secret='wrong')
        self.assertEqual(resp.status_code, 401)

    def test_conflict_list_requires_login(self):
        self.assertEqual(self.client.get('/api/sync/conflicts').status_code, 401)
        with self.client.session_transaction() as sess:
            sess['user'] = 'admin'
        resp = self.client.get('/api/sync/conflicts')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['data'], [])

    def test_resolve_queues_command_and_ack_closes_conflict(self):
        cid = self.inbox.record_conflict('张三\x00admin', 'both_modified',
                                         {'groups': 'vip'}, {'groups': 'all'},
                                         device_id='edge-1')
        with self.client.session_transaction() as sess:
            sess['user'] = 'admin'
        resp = self.client.post(f'/api/sync/conflicts/{cid}/resolve',
                                json={'resolution': 'keep_local'})
        self.assertEqual(resp.get_json()['status'], 'queued')
        self.assertEqual(self.inbox.get_conflict(cid)['status'], 'pending')

        cmds = self.inbox.take_commands('edge-1')
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0]['payload']['conflict_id'], cid)
        self.inbox.ack_command(cmds[0]['id'], True, 'ok')
        self.assertEqual(self.inbox.get_conflict(cid)['status'], 'resolved')

    def test_manual_resolution_closes_without_command(self):
        cid = self.inbox.record_conflict('李四\x00admin', 'both_modified', {}, {})
        with self.client.session_transaction() as sess:
            sess['user'] = 'admin'
        resp = self.client.post(f'/api/sync/conflicts/{cid}/resolve',
                                json={'resolution': 'manual'})
        self.assertEqual(resp.get_json()['status'], 'ok')
        self.assertEqual(self.inbox.get_conflict(cid)['status'], 'resolved')


if __name__ == '__main__':
    unittest.main()
