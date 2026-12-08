"""仓库自带 RGB 活体模型（iic/model.onnx）适配测试。"""

import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from biometrics import (FaceLivenessDetector, FacePadGate, LivenessPolicy, framing_hint,
                        liveness_compatibility)
from biometrics.pad_iic import DEFAULT_MODEL_REL, IicPadModel, load_default_pad_model, project_root


class _StubFaceModel:
    """只实现 predict_face，验证检测器优先按原始框裁剪。"""

    name = 'stub'

    def __init__(self):
        self.calls = []

    def predict_face(self, frame, bbox):
        self.calls.append((frame.shape, list(bbox)))
        return 'Genuine', np.array([0.02, 0.98], np.float32)

    def predict_frame(self, patch):
        raise AssertionError('有 predict_face 时不应走整图接口')


class PadModelTests(unittest.TestCase):
    def test_default_model_file_present(self):
        self.assertTrue(os.path.isfile(os.path.join(project_root(), DEFAULT_MODEL_REL)))

    def test_crop_expands_and_squares(self):
        frame = np.zeros((480, 640, 3), np.uint8)
        patch = IicPadModel._crop(frame, [200, 150, 300, 250])
        self.assertIsNotNone(patch)
        self.assertEqual(patch.shape[:2], (112, 112))

    def test_tiny_bbox_returns_none(self):
        frame = np.zeros((480, 640, 3), np.uint8)
        self.assertIsNone(IicPadModel._crop(frame, [10, 10, 10.5, 10.5]))

    def test_model_outputs_probability_pair(self):
        model = load_default_pad_model()
        if model is None:
            self.skipTest('onnxruntime 或模型文件不可用')
        frame = np.random.default_rng(1).integers(0, 255, (240, 320, 3), dtype=np.uint8)
        label, prob = model.predict_face(frame, [100, 60, 200, 180])
        self.assertIn(label, ('Genuine', 'Spoofing'))
        self.assertEqual(np.asarray(prob).shape, (2,))
        self.assertAlmostEqual(float(np.sum(prob)), 1.0, places=4)

    def test_detector_prefers_predict_face(self):
        stub = _StubFaceModel()
        policy = LivenessPolicy(mode='strict', consecutive=1, passive_threshold=0.72)
        gate = FacePadGate(FaceLivenessDetector(stub, policy), policy)
        frame = np.random.default_rng(2).integers(0, 255, (240, 320, 3), dtype=np.uint8)
        report = gate.check(frame, [100, 60, 200, 180])
        self.assertTrue(report.passed)
        self.assertTrue(report.mode.startswith('model'))
        self.assertEqual(len(stub.calls), 1)

    def test_model_single_frame_with_motion_passes(self):
        stub = _StubFaceModel()
        policy = LivenessPolicy(mode='strict', consecutive=1, bbox_jitter_max=0.5)
        gate = FacePadGate(FaceLivenessDetector(stub, policy), policy)
        frame = np.random.default_rng(4).integers(0, 255, (240, 320, 3), dtype=np.uint8)
        self.assertTrue(gate.check(frame, [100, 60, 200, 180]).passed)
        self.assertTrue(gate.check(frame, [140, 60, 240, 180]).passed)

    def test_compatibility_reports_pad_model(self):
        model = load_default_pad_model()
        info = liveness_compatibility(model is not None, True)
        self.assertEqual(info['pad_model'], model is not None)


class FramingHintTests(unittest.TestCase):
    def test_out_of_frame_needs_back(self):
        # 复现实测 bbox：脸部上方被裁掉 201px（720p 画面）
        self.assertIn('后退', framing_hint([641, -201, 1120, 450], (720, 1280, 3)))

    def test_too_close_needs_back(self):
        self.assertIn('太近', framing_hint([300, 20, 1000, 700], (720, 1280, 3)))

    def test_normal_face_passes(self):
        self.assertEqual(framing_hint([480, 180, 800, 500], (720, 1280, 3)), '')


if __name__ == '__main__':
    unittest.main()
