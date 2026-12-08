# Dependency models

Models are stored via **Git LFS**; install LFS before cloning:

```bash
git lfs install
git clone <repo>            # pulls the models automatically
# Catch up an already cloned repository
git lfs pull
```

[**简体中文**](README.md) | [**English**](README_en.md)

## insightface/buffalo_l

Face detection + 512-D features + landmarks + gender/age, the standard InsightFace pack (about 325 MB):

| File | Purpose |
| --- | --- |
| `det_10g.onnx` | Face detection |
| `w600k_r50.onnx` | ArcFace feature extraction |
| `1k3d68.onnx` | 68/3D landmarks |
| `2d106det.onnx` | 106-point landmarks |
| `genderage.onnx` | Gender and age |

At runtime the models are resolved in this order, using the first hit and never downloading from the internet:

1. The `CAOS_FACE_MODEL_DIR` environment variable (pointing at the model directory);
2. `models/insightface/buffalo_l` inside the repository;
3. `_internal/insightface/models/buffalo_l` inside the PyInstaller bundle;
4. `~/.insightface/models/buffalo_l` on the target machine.

> `iic/model.onnx` is the ModelScope face liveness (FLIR) model, committed normally with the repository and not stored in this directory.

## Size and quota

GitHub LFS free tier is 1 GB of storage / 1 GB of monthly traffic. The current models are about 325 MB, and each fresh clone consumes the same amount of traffic; for bulk deployment, clone once and distribute with `rsync`/a USB stick to avoid repeatedly burning LFS traffic.
