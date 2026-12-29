<div align="center" markdown="1">
  <img src="https://img.icons8.com/fluency/150/000000/facial-recognition-scan.png" alt="Edge Icon"/>
  <h1>👁️ Caos BioGuard - Edge AI Device</h1>
  <p><strong>极致毫秒级响应的边缘 AI 感官 | The Ultra-Fast Edge AI Sensory</strong></p>
  
  <p>
    <img src="https://img.shields.io/badge/AI_Engine-InsightFace-FF6F00?style=for-the-badge" />
    <img src="https://img.shields.io/badge/Deep_Learning-PyTorch-EE4C2C?style=for-the-badge&logo=pytorch&logoColor=white" />
    <img src="https://img.shields.io/badge/GUI-PySide6-41CD52?style=for-the-badge&logo=qt&logoColor=white" />
    <a href="./LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue?style=for-the-badge" /></a>
  </p>
  
  [**English Version**](README_en.md) | [**返回主页**](../README.md)
</div>

---

## 🌟 核心使命

作为系统的“感官终端”，**Edge Device** 部署在闸机、门禁或考勤机等物理入口。它依托强大的边缘计算能力，即使在弱网或断网环境下，也能实现**毫秒级的人脸比对**与**活体防伪拦截**。

---

## 🔮 炫酷功能亮点

<table>
  <tr>
    <td><b>⚡ 极速 AI 推理核心</b><br>底层深度集成 <code>InsightFace</code> (`buffalo_l` 模型)，支持 CPU 与 CUDA 硬件加速自动切换，眨眼间完成人脸特征提取与高维度向量比对。</td>
    <td><b>🛡️ 工业级活体防伪 (FAS)</b><br>内置基于 <code>PyTorch</code> 的轻量级活体检测神经网络，有效抵御高清照片、屏幕视频及 3D 面具等各类欺诈攻击。</td>
  </tr>
  <tr>
    <td><b>🍓 树莓派硬件级深度适配</b><br>除标准 PC 端 (`sideUI_unified.py`) 外，提供专为树莓派优化的 `sideUI_unified_pi.py`，原生调用 <code>libcamera</code> 与 <code>picamera2</code> 彻底释放 CSI 摄像头性能。</td>
    <td><b>🔄 异步并发多线程引擎</b><br>基于 <code>PySide6</code> 打造，UI 渲染线程与 AI 推理线程绝对隔离，支持异步高并发架构，确保识别画面如丝般顺滑。</td>
  </tr>
  <tr>
    <td><b>🔊 沉浸式交互体验</b><br>现代化深色系 UI 界面，人脸追踪框实时跟随。集成 <code>pyttsx3</code> 实现毫秒级本地语音播报反馈（“签到成功”、“识别失败”）。</td>
    <td><b>🗄️ 断网无忧的离线引擎</b><br>采用本地 `SQLite` 数据库与特征向量哈希缓存。云端断开？没关系，本地依然顺畅识别，网络恢复后后台静默同步记录。</td>
  </tr>
</table>

---

## ⚠️ 重要运行须知 (避坑指南)

> **首次运行防卡顿警告**：
> **本地离线自治，不要求 MySQL 常驻在线**：边缘端默认可用本地 SQLite 独立完成人脸识别与记录落库。开启云边同步（`[Cloud] enabled=true`）时，请把 `edge.ini` 的 `[Sync] endpoint` 指向可达的云端 `/api/sync/events` 并保证 `Sync.secret` 与云端一致、设备已在云端审批；同步在后台队列（outbox）异步重试并带退避，断网/云端不可达时事件暂存本地、恢复后补传，**不会因为没有 MySQL 或暂时连不上云端就阻塞识别**。若遇首次接入或大量同步积压时的瞬时负载，可在后台查看同步积压并在非高峰时段做初次全量下发。完全离线的单机可把 `[Cloud] enabled=false` 保持为 `false`。

### 如何启动？

*   **生产终端 UI（默认）**：
    ```bash
    python -m sideUI.terminal
    ```
*   **旧 Kiosk UI**（功能冻结，演示/兼容）：
    ```bash
    python -m sideUI.kiosk.app
    ```
*   **整个边缘主机**（推荐，按 `[Deployment] services` 起后台 + UI）：
    ```bash
    python deploy/launch.py
    ```
*   **树莓派边缘**：
    ```bash
    bash deploy/pi/run_all.sh
    ```

---

## 📄 协议与授权 (Edge License)

本边缘端核心代码（包含 UI 与本地推理逻辑）采用 **[Apache License 2.0](LICENSE)** 协议开源。

由于使用了 `PySide6` (LGPLv3)，在进行商业分发时，请注意：
*   如果您将本程序打包成独立软件（如 `.exe`）或烧录至硬件设备中对外销售，请确保遵循 LGPLv3 关于动态链接和用户可替换库的相关开源义务。