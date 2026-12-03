"""无摄像头环境下的合成画面，用于预览截图与 UI 走查。

只生成静态单帧（不做动画线程），避免截图脚本依赖摄像头或模型。
颜色按 RGB 定义、写入 OpenCV 前统一转 BGR，避免出现偏黄的假画面。
"""

from __future__ import annotations

import math

import cv2
import numpy as np


def _bgr(rgb) -> tuple:
    return (int(rgb[2]), int(rgb[1]), int(rgb[0]))


BG_TOP = (16, 20, 27)
BG_BOTTOM = (30, 36, 47)
BOKEH = (36, 44, 56)
FLOOR = (20, 24, 30)
CLOTH = (44, 50, 62)
COLLAR = (58, 66, 80)
SKIN = (176, 148, 128)
SKIN_SHADE = (138, 114, 100)
HAIR = (30, 28, 32)
RIM = (96, 214, 214)


def synthetic_scene(width: int = 1280, height: int = 720, seed: int = 7,
                    phase: float = 0.0) -> np.ndarray:
    """生成一张「门禁机位」画面：冷色机房、人物半身、青色轮廓光。"""
    rng = np.random.default_rng(seed)
    h, w = int(height), int(width)
    vmin = min(h, w)

    # 背景：纵向渐变 + 远处柔和光斑（先画再模糊，制造景深）
    background = np.zeros((h, w, 3), np.float32)
    ramp = np.linspace(0, 1, h, dtype=np.float32)[:, None, None]
    background[:] = np.array(_bgr(BG_TOP), np.float32) * (1 - ramp) + \
        np.array(_bgr(BG_BOTTOM), np.float32) * ramp
    for i in range(7):
        cx = int(w * (0.04 + i * 0.15))
        cy = int(h * (0.14 + 0.06 * math.sin(i * 1.7 + phase)))
        cv2.circle(background, (cx, cy), int(vmin * (0.10 + 0.015 * (i % 3))),
                   _bgr(BOKEH), -1)
    background = cv2.GaussianBlur(background, (0, 0), sigmaX=max(10, vmin * 0.035))
    cv2.rectangle(background, (0, int(h * 0.74)), (w, h), _bgr(FLOOR), -1)
    cv2.line(background, (0, int(h * 0.74)), (w, int(h * 0.74)),
             _bgr((44, 54, 66)), 2)
    img = background

    portrait = h >= w
    cx = int(w * (0.5 + 0.012 * math.sin(phase)))
    head_y = int(h * (0.33 if portrait else 0.38))
    head_rx = int(vmin * (0.115 if portrait else 0.105))
    head_ry = int(head_rx * 1.24)
    shoulder_y = int(min(h * 0.90, head_y + head_ry * 3.0))
    shoulder_rx = int(head_rx * 2.15)

    # ---- 人物单独成层，最后柔边合成，避免直边和生硬描边 ----
    person = np.zeros_like(img)
    torso_top = int(head_y + head_ry * 1.80)
    body_rx = int(head_rx * 1.95)
    body_ry = int(head_ry * 0.95)
    cv2.ellipse(person, (cx, torso_top), (body_rx, body_ry), 0, 180, 360, _bgr(CLOTH), -1)
    cv2.rectangle(person, (cx - body_rx, torso_top), (cx + body_rx, h), _bgr(CLOTH), -1)
    # 肩线柔光
    cv2.ellipse(person, (cx, torso_top), (body_rx, body_ry), 0, 200, 285,
                _bgr((62, 70, 84)), max(4, int(vmin * 0.006)))
    # 高领外套：头直接压在肩部圆顶上，用下巴投影过渡，避免脖子接缝
    cv2.ellipse(person, (cx, head_y + int(head_ry * 0.92)),
                (int(head_rx * 0.78), int(head_ry * 0.22)), 0, 0, 180,
                _bgr((28, 32, 40)), -1)
    # 头、耳朵
    cv2.ellipse(person, (cx, head_y), (head_rx, head_ry), 0, 0, 360, _bgr(SKIN), -1)
    cv2.ellipse(person, (cx - head_rx, head_y + int(head_ry * 0.06)),
                (max(4, int(head_rx * 0.15)), int(head_ry * 0.22)),
                0, 0, 360, _bgr(SKIN_SHADE), -1)
    cv2.ellipse(person, (cx + head_rx, head_y + int(head_ry * 0.06)),
                (max(4, int(head_rx * 0.15)), int(head_ry * 0.22)),
                0, 0, 360, _bgr(SKIN), -1)

    # 面部明暗：阴影先糊开，再限制在脸型内，避免出现分界硬边
    face_mask = np.zeros((h, w), np.uint8)
    cv2.ellipse(face_mask, (cx, head_y), (head_rx, head_ry), 0, 0, 360, 255, -1)
    shade = np.full_like(person, _bgr(SKIN), dtype=np.uint8)
    cv2.ellipse(shade, (cx - int(head_rx * 0.42), head_y + int(head_ry * 0.04)),
                (int(head_rx * 0.58), int(head_ry * 1.02)),
                0, 0, 360, _bgr(SKIN_SHADE), -1)
    shade = cv2.GaussianBlur(shade, (0, 0), max(6, head_rx * 0.28))
    m = (face_mask.astype(np.float32) / 255.0 * 0.55)[..., None]
    person = (person.astype(np.float32) * (1 - m) + shade.astype(np.float32) * m)

    # 头发：额前发际线 + 两侧鬓角
    hair_bottom = head_y - int(head_ry * 0.30)
    cv2.ellipse(person, (cx, head_y - int(head_ry * 0.40)),
                (int(head_rx * 1.01), int(head_ry * 0.60)), 0, 180, 360, _bgr(HAIR), -1)
    cv2.rectangle(person, (cx - int(head_rx * 1.01), head_y - int(head_ry * 0.42)),
                  (cx + int(head_rx * 1.01), hair_bottom), _bgr(HAIR), -1)
    for sign in (-1, 1):
        x0 = cx + sign * int(head_rx * 0.99)
        cv2.rectangle(person, (min(x0, x0 - sign * int(head_rx * 0.10)), hair_bottom),
                      (max(x0, x0 - sign * int(head_rx * 0.10)),
                       head_y + int(head_ry * 0.08)), _bgr(HAIR), -1)

    # 五官：低对比、少量细节，接近门禁机真实取景
    eye_y = head_y - int(head_ry * 0.02)
    eye_dx = int(head_rx * 0.38)
    for dx in (-eye_dx, eye_dx):
        cv2.ellipse(person, (cx + dx, eye_y - int(head_ry * 0.17)),
                    (max(6, int(head_rx * 0.17)), max(2, int(head_ry * 0.028))),
                    0, 0, 360, _bgr((78, 64, 58)), -1)
        cv2.ellipse(person, (cx + dx, eye_y),
                    (max(4, int(head_rx * 0.15)), max(2, int(head_ry * 0.062))),
                    0, 0, 360, _bgr((38, 34, 38)), -1)
        cv2.ellipse(person, (cx + dx, eye_y),
                    (max(2, int(head_rx * 0.05)), max(1, int(head_ry * 0.05))),
                    0, 0, 360, _bgr((16, 15, 18)), -1)
    cv2.ellipse(person, (cx + int(head_rx * 0.04), head_y + int(head_ry * 0.18)),
                (int(head_rx * 0.10), int(head_ry * 0.15)), 0, 0, 360,
                _bgr((150, 126, 112)), -1)
    cv2.ellipse(person, (cx, head_y + int(head_ry * 0.50)),
                (int(head_rx * 0.20), max(2, int(head_ry * 0.030))), 0, 0, 360,
                _bgr((138, 104, 98)), -1)

    person = cv2.GaussianBlur(person, (0, 0), 1.1)
    alpha = (person.astype(np.int16).sum(axis=2) > 6).astype(np.uint8) * 255
    alpha = cv2.GaussianBlur(alpha, (0, 0), 1.8)
    a = (alpha.astype(np.float32) / 255.0)[..., None]
    img = img.astype(np.float32) * (1 - a) + person.astype(np.float32) * a

    # 暗角，压住画面四角，突出人脸
    vy, vx = np.mgrid[0:h, 0:w].astype(np.float32)
    radius = np.sqrt(((vx - w / 2) / (w / 2)) ** 2 + ((vy - h / 2) / (h / 2)) ** 2)
    vignette = np.clip(1.08 - 0.30 * np.clip(radius - 0.55, 0, None) ** 1.6, 0, 1)[..., None]
    img = img * vignette

    # 轻微噪点，像真实摄像头
    img = img + rng.normal(0, 2.2, img.shape).astype(np.float32)
    return np.clip(img, 0, 255).astype(np.uint8)
