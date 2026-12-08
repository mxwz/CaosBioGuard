"""仓库自带 RGB 活体模型（iic/model.onnx）适配测试。"""

import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from biometrics import FaceLivenessDetector, FacePadGate, LivenessPolicy, liveness_compatibility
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

    def test_compatibility_reports_pad_model(self):
        model = load_default_pad_model()
        info = liveness_compatibility(model is not None, True)
        self.assertEqual(info['pad_model'], model is not None)


if __name__ == '__main__':
    unittest.main()
