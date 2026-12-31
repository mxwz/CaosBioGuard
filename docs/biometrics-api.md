# 多生物特征 API（/api/biometrics）

[**简体中文**](biometrics-api.md) | [**English**](biometrics-api_en.md)

鉴权：管理员 session，或请求头 `Authorization: Bearer <[WebAdmin] token>`（也接受 `X-Auth-Token`）。

## 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 引擎可用数、模板统计、版本 |
| GET | `/modalities` | 9 模态规格、阈值、依赖可用性 |
| GET | `/subjects` | 已注册主体及其模态 |
| GET | `/stats` | 各模态模板数量与平均质量 |
| DELETE | `/subjects/<subject>` | 删除该主体全部模板 |
| POST | `/quality` | 仅做质量评估，不写库 |
| POST | `/enroll` | 注册模板（支持签名分通道 bundle 原子覆盖） |
| POST | `/verify` | 1:N 验证（签名结果附带风格比对说明） |
| POST | `/signature/calibrate` | 签名分通道校准评估（不写库） |
| POST | `/signature/style-check` | 登录后签名风格校对与参考笔迹叠影重建 |

人脸模态在 `/api/biometrics/enroll|verify` 返回 `409`，请继续使用 `/faces`、`/api/face_compare`，避免同一人脸双写。

指纹多手指槽位：`POST /api/biometrics/enroll`（`modality="fingerprint"`）可带 `finger_slot`（`left_thumb/left_index/left_middle/left_ring/left_little/right_thumb/right_index/right_middle/right_ring/right_little`，缺省 `right_thumb`，非法值 400）；同一人可录多根手指，每根一条独立模板，核验时任意一根已录入手指通过即可。`GET /api/biometrics/fingerprint/slots?subject=<姓名>` 返回该人员已录入手指槽位与质量分。

## 样本格式

`POST /enroll` 与 `/verify` 支持两种请求：

### multipart/form-data

| 字段 | 适用模态 |
|---|---|
| `subject` | 注册必填 |
| `modality` | `voiceprint/fingerprint/iris/palmprint/vein/gait/retina/signature` |
| `file` | 图片（除声纹/步态外）、WAV、步态视频、签名图片或签名校准 JSON（`.json`） |
| `strokes` | 签名轨迹 JSON 字符串，如 `[[[x,y,t],...]]` 或带 `input_type` 的点字典列表 |
| `device_id` | 可选，默认 `WEB` |

### application/json

```json
{
  "subject": "张三",
  "modality": "iris",
  "image_base64": "data:image/png;base64,...",
  "device_id": "edge-001"
}
```

声纹用 `audio_base64`（WAV）；步态用 `frames_base64` 列表或 `file` 视频；
签名支持三种方式：① `strokes`（点列表，可含 `t`、`stroke`、`input_type`、`pressure`）+ 可选 `image_base64`；② 只传 `image_base64` 或上传 `file` 图片（走静态墨迹特征）；③ 分通道校准 bundle：

```json
{
  "modality": "signature",
  "subject": "张三",
  "payload": {
    "version": 1,
    "policy": "smart",
    "channels": {
      "mouse": [
        {"strokes": [{"x": 10, "y": 20, "t": 0, "stroke": 0, "input_type": "mouse"}], "input_type": "mouse", "t_unit": "s"},
        {"strokes": [{"x": 12, "y": 22, "t": 0, "stroke": 0, "input_type": "mouse"}], "input_type": "mouse", "t_unit": "s"}
      ],
      "touch": ["...touch 通道样本..."]
    }
  }
}
```

分通道规则：每个样本解析出的规范通道（`mouse` / `touch` / `pen`）必须与所在 `channels` 键完全一致，否则整个 bundle 返回 `400` 且不写库；每个通道最多取 3 份基准。bundle 在写入前整体预校验，失败不会删掉该主体已有的签名模板；写入时按质量择优保留已有基准，已有更高质量模板导致拒写时返回 `data.ok=false` 与原因。签名成功时 `data.detail.channels` 给出各通道基准数、压感标记与两两一致性统计。

## 签名校准接口 `POST /signature/calibrate`

请求体：

```json
{
  "channel": "mouse",
  "policy": "smart",
  "existing": ["已采集样本 payload，最多 3 个"],
  "candidate": "本次新写样本 payload"
}
```

- 样本被质量门或通道一致性拒绝时返回 HTTP `200`、`candidate_ok=false`、`issues` 说明原因（不写库）。
- 返回的 `channel_summary` 含 `count`、`can_finish`、`recommended_more`、`min_pairwise` 与中文提示 `message`/`tips`：
  - `smart`：1 份且质量 ≥ `signature_single_quality` 时 `can_finish=true`（提示尚未测量跨次波动）；2 份时 `can_finish=true`，`min_pairwise >= signature_stable_score` 则 `recommended_more=false`（免第 3 次）；≥3 份恒可完成。
  - `strict`：满 3 份且 `min_pairwise` 达到下限（`max(0.45, signature_stable_score - 0.20)`）才可完成。
- `limits` 返回 `max_per_channel`、`stable_score`、`single_quality` 当前生效值。

## 签名风格校对 `POST /signature/style-check`

请求体 `{"subject": "张三", "sample": <签名样本 payload>}`。权限：管理员（session `user == 'admin'` 或纯 Bearer token）可查任意主体；其他登录 session 只能查本人（缺省 `subject` 取当前登录用户），查他人返回 `403`；目标主体未录入签名基准返回 `404`。

响应在顶层返回（不在 `data` 子字段内）：`passed`、`score`、`threshold`、`quality`、`comparison`（`static_score` / `traj_score` / `rhythm_score` / `matched_channel` / `cross_channel` / `feedback`）、`feedback`、`reference`（`{channel, traces}`，归一化到 `[0,1]` 且保持参考宽高比的分笔折线，用于画布叠影）与 `disclaimer`。

`/verify` 的 `data.match.details` 在签名匹配成功时也会附带 `comparison`、`style_feedback`、`matched_channel`、`cross_channel`。跨输入方式比对会在 `comparison.cross_channel` 与 `feedback` 中明确标注，建议补录当前输入方式的专用基准。

## 响应

```json
{"status": "ok", "data": {"ok": true, "quality": 0.86, "samples": 1, "template_bytes": 4211}}
```

`/verify`：

```json
{"status":"ok","data":{"passed":true,"match":{"subject":"张三","score":0.91,"threshold":0.6,"quality":0.88,"margin":0.12,"details":{}}}}
```

## 手机端

移动端聚合 API 在 `/api/mobile`：`login`、`overview`、`records`、`devices`、`profile`、`enroll-request`、`enroll-requests`。员工用 `X-Mobile-Subject` 查看本人数据；管理员用同一 Bearer token。
