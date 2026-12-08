# 依赖模型

[**简体中文**](README.md) | [**English**](README_en.md)

模型通过 **Git LFS** 入库，克隆前请先装 LFS：

```bash
git lfs install
git clone <repo>            # 自动拉取模型
# 已克隆的仓库补拉
git lfs pull
```

## insightface/buffalo_l

人脸检测 + 512 维特征 + 关键点 + 性别年龄，InsightFace 标准包（约 325MB）：

| 文件 | 用途 |
| --- | --- |
| `det_10g.onnx` | 人脸检测 |
| `w600k_r50.onnx` | ArcFace 特征提取 |
| `1k3d68.onnx` | 68/3D 关键点 |
| `2d106det.onnx` | 106 点关键点 |
| `genderage.onnx` | 性别年龄 |

运行时按以下顺序解析，命中即用，不联网下载：

1. 环境变量 `CAOS_FACE_MODEL_DIR`（指向模型目录）；
2. 仓库内 `models/insightface/buffalo_l`；
3. PyInstaller 包内 `_internal/insightface/models/buffalo_l`；
4. 目标机 `~/.insightface/models/buffalo_l`。

> `iic/model.onnx` 是 ModelScope 人脸活体（FLIR）模型，随仓库普通提交入库，不在本目录。

## 体积与配额

GitHub LFS 免费额度为 1GB 存储 / 1GB 月流量。当前模型约 325MB，
每次全新克隆会消耗一次等量流量；批量部署建议先克隆一次再用
`rsync`/U 盘分发，避免反复消耗 LFS 流量。
