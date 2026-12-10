"""生成多模态导入模板里的本地样本文件。

只生成合成示意图/音频样例，不包含任何真实人员生物特征。
运行：python scripts/make_import_samples.py
"""
from __future__ import annotations

import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'web_admin' / 'static' / 'import_samples'


def resize_face() -> None:
    path = OUT / 'face_sample.jpg'
    if not path.exists():
        return
    img = Image.open(path).convert('RGB')
    side = min(img.size)
    left = (img.width - side) // 2
    top = (img.height - side) // 2
    img = img.crop((left, top, left + side, top + side)).resize((640, 640), Image.LANCZOS)
    img.save(path, 'JPEG', quality=88, optimize=True)


def make_signature() -> None:
    canvas = Image.new('RGB', (900, 420), 'white')
    draw = ImageDraw.Draw(canvas)
    font_path = Path(r'C:\Windows\Fonts\simkai.ttf')
    font = ImageFont.truetype(str(font_path), 170) if font_path.exists() else ImageFont.load_default()
    text = '张三'
    box = draw.textbbox((0, 0), text, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    draw.text(((900 - tw) / 2, (420 - th) / 2 - 30), text, fill=(20, 20, 20), font=font)
    # 签名的收笔横线，避免看起来像印刷体
    draw.line([(230, 330), (690, 315)], fill=(25, 25, 25), width=5)
    draw.line([(260, 352), (610, 344)], fill=(25, 25, 25), width=2)
    canvas = canvas.rotate(-4, expand=False, fillcolor='white')
    canvas.save(OUT / 'signature_sample.png', optimize=True)


def _save_gray(name: str, arr: np.ndarray) -> None:
    arr = np.clip(arr, 0, 255).astype(np.uint8)
    cv2.imwrite(str(OUT / name), arr)


def make_fingerprint() -> None:
    h = w = 512
    yy, xx = np.mgrid[0:h, 0:w]
    cx, cy = w * 0.52, h * 0.58
    dx, dy = (xx - cx) / w, (yy - cy) / h
    r = np.sqrt(dx * dx + dy * dy)
    theta = np.arctan2(dy, dx)
    ridges = np.sin(r * 150 + np.sin(theta * 7) * 2.4)
    arr = (235 - (ridges > 0) * 150).astype(float)
    arr += np.random.default_rng(7).normal(0, 8, arr.shape)
    _save_gray('fingerprint_sample.png', arr)


def make_palmprint() -> None:
    h = w = 512
    yy, xx = np.mgrid[0:h, 0:w]
    arr = np.full((h, w), 210.0)
    for i in range(8):
        y0 = 110 + i * 38
        curve = y0 + 26 * np.sin((xx - 60) / 90 + i * 0.35)
        band = np.abs(yy - curve) < 5
        arr[band] = 80 + i * 3
    for x0 in (170, 250, 330, 410):
        arr[:, max(0, x0 - 3):x0 + 3] *= 0.55
    arr += np.random.default_rng(11).normal(0, 10, arr.shape)
    _save_gray('palmprint_sample.png', arr)


def make_vein() -> None:
    h = w = 512
    yy, xx = np.mgrid[0:h, 0:w]
    arr = np.full((h, w), 45.0)
    rng = np.random.default_rng(3)
    for _ in range(9):
        x, y = rng.integers(70, 440), 470
        for _ in range(70):
            x += rng.integers(-8, 9)
            y -= rng.integers(3, 8)
            if not (0 <= x < w and 0 <= y < h):
                break
            cv2.circle(arr, (int(x), int(y)), 2, 190, -1)
    arr = cv2.GaussianBlur(arr, (3, 3), 0)
    _save_gray('vein_sample.png', arr)


def make_iris() -> None:
    h = w = 512
    yy, xx = np.mgrid[0:h, 0:w]
    cx = cy = 256
    dx, dy = xx - cx, yy - cy
    r = np.sqrt(dx * dx + dy * dy)
    theta = np.arctan2(dy, dx)
    arr = np.full((h, w), 35.0)
    iris = (r > 95) & (r < 205)
    ridges = 0.5 + 0.5 * np.sin(theta * 46 + r * 0.38)
    arr[iris] = 55 + 100 * ridges[iris]
    pupil = r < 82
    arr[pupil] = 8
    _save_gray('iris_sample.png', arr)


def make_retina() -> None:
    h = w = 512
    yy, xx = np.mgrid[0:h, 0:w]
    cx, cy = 300, 250
    arr = np.full((h, w), 18.0)
    arr += 28 * np.exp(-(((xx - cx) / 150) ** 2 + ((yy - cy) / 135) ** 2))
    rng = np.random.default_rng(5)
    for _ in range(24):
        x, y = cx + rng.integers(-40, 40), cy + rng.integers(-40, 40)
        for _ in range(55):
            x += rng.integers(-6, 8)
            y += rng.integers(-5, 6)
            if not (0 <= x < w and 0 <= y < h):
                break
            cv2.circle(arr, (int(x), int(y)), 2, 145, -1)
    arr = cv2.GaussianBlur(arr, (3, 3), 0)
    _save_gray('retina_sample.png', arr)


def make_gait() -> None:
    """合成一段“正面走向镜头”的剪影视频，只示意步态样本格式。"""
    width, height, fps, frames = 640, 360, 15, 60
    path = str(OUT / 'gait_sample.mp4')
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'mp4v'), fps, (width, height))
    if not writer.isOpened():
        return
    for i in range(frames):
        frame = np.full((height, width, 3), 32, dtype=np.uint8)
        cv2.line(frame, (0, 300), (width, 300), (70, 70, 70), 2)
        t = i / max(1, frames - 1)
        cx = int(120 + t * 400)
        cy = 300
        swing = math.sin(t * math.pi * 6) * 26
        # 头、躯干
        cv2.circle(frame, (cx, cy - 175), 26, (210, 210, 210), -1)
        cv2.line(frame, (cx, cy - 148), (cx, cy - 82), (210, 210, 210), 10)
        # 手臂
        cv2.line(frame, (cx, cy - 132), (int(cx - 34 - swing * 0.4), cy - 86), (210, 210, 210), 7)
        cv2.line(frame, (cx, cy - 132), (int(cx + 34 + swing * 0.4), cy - 86), (210, 210, 210), 7)
        # 腿
        cv2.line(frame, (cx, cy - 82), (int(cx - 18 + swing), cy), (210, 210, 210), 9)
        cv2.line(frame, (cx, cy - 82), (int(cx + 18 - swing), cy), (210, 210, 210), 9)
        cv2.putText(frame, 'GAIT SAMPLE', (20, 34), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                    (120, 120, 120), 2, cv2.LINE_AA)
        writer.write(frame)
    writer.release()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    resize_face()
    make_signature()
    make_fingerprint()
    make_palmprint()
    make_vein()
    make_iris()
    make_retina()
    make_gait()
    print('样本已生成：', OUT)


if __name__ == '__main__':
    main()
