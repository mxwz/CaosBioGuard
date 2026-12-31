"""多模态 Web API 冒烟测试（Flask test_client，不依赖 MySQL/摄像头）。"""

from __future__ import annotations

import base64
import io
import os
import shutil
import tempfile
import unittest
import zipfile
from unittest import mock

import cv2
import numpy as np
from flask import Flask

from tests.synthetic import fingerprint_image
from web_admin.biometric_api import create_biometric_blueprint


class _Config:
    def get_web_admin_config(self):
        return {'token': 'test-token'}

    def get_section(self, name):
        return {}

    def get_encryption_key(self):
        from cryptography.fernet import Fernet
        return Fernet.generate_key().decode()


class BiometricApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='caos_api_')
        os.makedirs(os.path.join(self.tmp, 'dd'), exist_ok=True)
        os.environ['CAOS_ALLOW_UNSIGNED_PLUGINS'] = 'true'
        self.app = Flask(__name__)
        self.app.secret_key = 'test'
        self.app.register_blueprint(create_biometric_blueprint(_Config(), self.tmp))
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess['logged_in'] = True
            sess['user'] = 'admin'

    def tearDown(self):
        os.environ.pop('CAOS_ALLOW_UNSIGNED_PLUGINS', None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _png(self, seed=0):
        img = fingerprint_image(seed)
        ok, buf = cv2.imencode('.png', img)
        self.assertTrue(ok)
        return buf.tobytes()

    def test_health_and_modalities(self):
        r = self.client.get('/api/biometrics/health')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['status'], 'ok')
        r = self.client.get('/api/biometrics/modalities')
        self.assertEqual(r.status_code, 200)
        names = [m['name'] for m in r.get_json()['data']]
        self.assertEqual(len(names), 9)

    def test_enroll_and_verify_fingerprint(self):
        data = {'subject': 'api-test', 'modality': 'fingerprint',
                'file': (io.BytesIO(self._png(1)), 'fp.png')}
        r = self.client.post('/api/biometrics/enroll', data=data,
                             content_type='multipart/form-data')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()['data']['ok'])
        versions = self.client.get(
            '/api/biometrics/captures/versions?subject=api-test&modality=fingerprint&device_id=WEB'
        )
        self.assertEqual(versions.status_code, 200)
        self.assertEqual(len(versions.get_json()['data']), 1)
        image = self.client.get(
            '/api/biometrics/captures/image?subject=api-test&modality=fingerprint&device_id=WEB'
        )
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.data, self._png(1))

        data = {'modality': 'fingerprint',
                'file': (io.BytesIO(self._png(1)), 'fp.png')}
        r = self.client.post('/api/biometrics/verify', data=data,
                             content_type='multipart/form-data')
        body = r.get_json()
        self.assertEqual(r.status_code, 200, body)
        self.assertTrue(body['data']['passed'])
        self.assertEqual(body['data']['match']['subject'], 'api-test')

    def test_token_auth_without_session(self):
        client = self.app.test_client()
        r = client.get('/api/biometrics/health',
                       headers={'Authorization': 'Bearer test-token'})
        self.assertEqual(r.status_code, 200)
        r = client.get('/api/biometrics/health')
        self.assertEqual(r.status_code, 401)

    def test_face_modality_rejected(self):
        r = self.client.post('/api/biometrics/enroll',
                             data={'subject': 'x', 'modality': 'face'})
        self.assertEqual(r.status_code, 409)

    def test_consent_grant_and_withdraw_api(self):
        payload = {
            'subject': 'api-consent',
            'modality': 'iris',
            'consent_version': 'v1.0',
            'consent_hash': 'a' * 64,
        }
        r = self.client.post('/api/biometrics/consent/grant', json=payload)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()['data']['status'], 'granted')
        r = self.client.get(
            '/api/biometrics/consent/latest?subject=api-consent&modality=iris&device_id=WEB'
        )
        self.assertEqual(r.status_code, 200)
        payload['consent_hash'] = 'b' * 64
        r = self.client.post('/api/biometrics/consent/withdraw', json=payload)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['data']['status'], 'withdrawn')
    def test_fingerprint_capability_reports_hardware_and_admin(self):
        with mock.patch('biometrics.hardware.fingerprint_live_status',
                        return_value=(True, '测试采集器 在线可采集')):
            r = self.client.get('/api/biometrics/fingerprint/capability')
            self.assertEqual(r.status_code, 200)
            d = r.get_json()['data']
            self.assertTrue(d['available'])
            self.assertTrue(d['hardware_online'])
            self.assertEqual(d['code'], 'ok')
        with mock.patch('biometrics.hardware.fingerprint_live_status',
                        return_value=(False, '未检测到设备')):
            r2 = self.client.get('/api/biometrics/fingerprint/capability')
            d2 = r2.get_json()['data']
            self.assertFalse(d2['available'])
            self.assertFalse(d2['hardware_online'])
            self.assertEqual(d2['code'], 'no_hardware')
            self.assertIn('未检测到设备', d2['reason'])

    def test_fingerprint_live_capture_and_enroll_api(self):
        img = fingerprint_image(3)
        h, w = img.shape[:2]
        fake_res = {'ok': True, 'image': img, 'raw': img.tobytes(), 'width': w, 'height': h,
                    'quality': 93, 'template_len': 1186, 'error': ''}
        with mock.patch('biometrics.hardware.fingerprint_live_status',
                        return_value=(True, '测试采集器 在线可采集')), \
                mock.patch('biometrics.fingerprint_capture.capture_fingerprint',
                           return_value=fake_res) as cap_fn:
            r = self.client.post('/api/biometrics/fingerprint/live-capture', json={'timeout_sec': 8})
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            body = r.get_json()
            self.assertEqual(body['status'], 'ok')
            data = body['data']
            self.assertTrue(data['image_base64'].startswith('data:image/png;base64,'))
            self.assertEqual((data['width'], data['height']), (w, h))
            self.assertEqual(data['quality'], 93)
            self.assertEqual(data['template_len'], 1186)
            cap_fn.assert_called_once()
            self.assertEqual(cap_fn.call_args.kwargs.get('timeout'), 8.0)

            # 把采集结果提交入库：走既有原子注册接口
            r2 = self.client.post('/api/biometrics/enroll', json={
                'subject': 'web-fp-live',
                'modality': 'fingerprint',
                'image_base64': data['image_base64'],
                'device_id': 'WEB',
            })
            self.assertEqual(r2.status_code, 200, r2.get_data(as_text=True))
            self.assertTrue(r2.get_json()['data']['ok'])

    def test_fingerprint_multi_slot_enroll_and_verify_any_finger(self):
        def _data_url(seed):
            return 'data:image/png;base64,' + base64.b64encode(self._png(seed)).decode()

        for slot, seed in (('right_thumb', 1), ('left_index', 2)):
            r = self.client.post('/api/biometrics/enroll', json={
                'subject': 'api-multi', 'modality': 'fingerprint',
                'finger_slot': slot, 'image_base64': _data_url(seed),
                'device_id': 'WEB',
            })
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            body = r.get_json()['data']
            self.assertTrue(body['ok'])
            self.assertEqual(body.get('detail', {}).get('finger_slot'), slot)

        r = self.client.get('/api/biometrics/fingerprint/slots?subject=api-multi')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        info = r.get_json()['data']
        slots = {s['slot']: s for s in info['slots']}
        self.assertIn('right_thumb', slots)
        self.assertIn('left_index', slots)
        self.assertEqual(slots['right_thumb']['label'], '右手拇指')
        self.assertEqual(slots['left_index']['label'], '左手食指')
        self.assertEqual(info['slot_labels']['left_thumb'], '左手拇指')

        # 同一人的第二根手指（左手食指）可独立核验通过；1:N 无 subject 也命中本人
        r = self.client.post('/api/biometrics/verify', data={
            'subject': 'api-multi', 'modality': 'fingerprint',
            'file': (io.BytesIO(self._png(2)), 'fp2.png'),
        }, content_type='multipart/form-data')
        body = r.get_json()
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(body['data']['passed'], body)
        self.assertEqual(body['data']['match']['subject'], 'api-multi')

        r = self.client.post('/api/biometrics/verify', data={
            'modality': 'fingerprint',
            'file': (io.BytesIO(self._png(2)), 'fp2.png'),
        }, content_type='multipart/form-data')
        body = r.get_json()
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(body['data']['passed'], body)
        self.assertEqual(body['data']['match']['subject'], 'api-multi')

        # 不传 finger_slot 时默认右手拇指，只替换该槽位，不新增第三根手指
        r = self.client.post('/api/biometrics/enroll', json={
            'subject': 'api-multi', 'modality': 'fingerprint',
            'image_base64': _data_url(1), 'device_id': 'WEB',
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()['data'].get('detail', {}).get('finger_slot'), 'right_thumb')
        info = self.client.get('/api/biometrics/fingerprint/slots?subject=api-multi').get_json()['data']
        self.assertEqual({s['slot'] for s in info['slots']}, {'right_thumb', 'left_index'})

        # 非法槽位必须 400
        r = self.client.post('/api/biometrics/enroll', json={
            'subject': 'api-multi', 'modality': 'fingerprint',
            'finger_slot': 'left_toe', 'image_base64': _data_url(1), 'device_id': 'WEB',
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn('未知指纹手指槽位', r.get_json().get('error', ''))

    def test_fingerprint_slots_api_requires_auth_and_subject(self):
        r = self.client.get('/api/biometrics/fingerprint/slots?subject=api-multi')
        self.assertEqual(r.status_code, 200)
        r = self.client.get('/api/biometrics/fingerprint/slots')
        self.assertEqual(r.status_code, 400)
        c = self.app.test_client()
        r = c.get('/api/biometrics/fingerprint/slots?subject=api-multi')
        self.assertEqual(r.status_code, 401)

    def test_fingerprint_live_capture_without_collector_returns_hint(self):
        with mock.patch('biometrics.hardware.fingerprint_live_status',
                        return_value=(False, '未检测到指纹采集器')):
            r = self.client.post('/api/biometrics/fingerprint/live-capture', json={'timeout_sec': 8})
        self.assertEqual(r.status_code, 409)
        msg = r.get_json().get('error', '')
        self.assertIn('浏览器本身不能直接读取 USB 指纹仪', msg)

    def test_fingerprint_live_capture_requires_admin(self):
        c = self.app.test_client()
        r = c.post('/api/biometrics/fingerprint/live-capture', json={'timeout_sec': 8})
        self.assertEqual(r.status_code, 401)

    def test_plugin_install_and_enable_api(self):
        plugin_toml = '''
schema_version = "1.0"
plugin_id = "caos.demo.face"
name = "演示人脸插件"
version = "1.0.0"
vendor = "demo"
modalities = ["face"]
platforms = ["windows-x64"]
adapter_class = "adapter.DemoAdapter"
capabilities = ["detect", "extract"]
permissions = ["camera"]
'''
        adapter_py = '''
from biometrics.adapters import VendorAdapter
class DemoAdapter(VendorAdapter):
    def __init__(self, config):
        super().__init__("face", "demo", config)
    def check_available(self):
        return True, "ok"
    def extract(self, sample):
        raise RuntimeError("test")
'''
        fh = io.BytesIO()
        with zipfile.ZipFile(fh, 'w') as zf:
            zf.writestr('plugin.toml', plugin_toml)
            zf.writestr('adapter.py', adapter_py)
        r = self.client.post(
            '/api/biometrics/plugins/install',
            data={'plugin': (io.BytesIO(fh.getvalue()), 'plugin.zip')},
            content_type='multipart/form-data',
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        r = self.client.post('/api/biometrics/plugins/enable',
                             json={'plugin_id': 'caos.demo.face'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()['data']['enabled'])

    def test_template_import_api(self):
        npy = io.BytesIO()
        np.save(npy, np.ones(6, dtype=np.float32))
        template_toml = '''
subject = "导入测试"
modality = "iris"
device_id = "WEB"
backend = "sdk"
quality = 0.81
raw_file = "raw/sample.jpg"
raw_mime = "image/jpeg"
[arrays.embedding]
file = "arrays/embedding.npy"
'''
        fh = io.BytesIO()
        with zipfile.ZipFile(fh, 'w') as zf:
            zf.writestr('template.toml', template_toml)
            zf.writestr('arrays/embedding.npy', npy.getvalue())
            zf.writestr('raw/sample.jpg', b'iris-raw')
        r = self.client.post(
            '/api/biometrics/templates/import',
            data={'template': (io.BytesIO(fh.getvalue()), 'template.zip')},
            content_type='multipart/form-data',
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()['data']['raw_saved'])

    def test_aliyun_catalog_and_mock_flow(self):
        r = self.client.get('/api/biometrics/cloud-vendors/catalog')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        routes = [item['route'] for item in r.get_json()['data']['aliyun']]
        self.assertEqual(routes, ['facebody', 'imm', 'cloudauth', 'android_aar'])
        for route in routes:
            rr = self.client.post('/api/biometrics/cloud-vendors/aliyun/mock',
                                  json={'route': route})
            self.assertEqual(rr.status_code, 200, rr.get_data(as_text=True))
            data = rr.get_json()['data']
            self.assertGreaterEqual(data['same_score'], 0.9)
            self.assertLess(data['different_score'], 0.5)
            self.assertTrue(data['liveness']['passed'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
