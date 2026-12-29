# HTTPS 与证书配置指南

面向现场部署：什么时候必须上 HTTPS、自签名证书和正规证书怎么选、怎么让客户端信任、怎么撤销、换 IP 之后怎么重签。

> 文中的 `<设备IP>`、`<用户名>`、`<项目根>`、`guard.example.com` 都是占位符；示例 IP 使用 RFC 5737 保留段 `192.0.2.10`，不要照抄成自己的地址。

## 1. 为什么必须 HTTPS

人脸登录和声纹数字口令（`voice_challenge`）登录依赖浏览器的 `navigator.mediaDevices.getUserMedia`，而浏览器只在**安全上下文**（HTTPS，或本机 `localhost`）里开放摄像头和麦克风。用 `http://<设备IP>:6100` 从另一台机器访问时，登录页会把这两种方式标成「需 HTTPS」并置灰——这不是功能坏了，是浏览器的硬限制。

签名登录不调用摄像头/麦克风，不受这条安全上下文限制；它**不需要数位板或触摸屏**，鼠标、触控板、触摸屏或手写笔都可以直接手写（四种输入通道独立建模）。注意：浏览器里录入/核验声纹同样只用朗读数字口令，自由朗读声纹不作登录方式。

系统里有三条入口，互不冲突：

| 入口 | 谁在监听 | 需要权限 | 摄像头 / 麦克风 | 用途 |
|---|---|---|---|---|
| `http://<设备IP>:6100` | `web_admin.app`（Waitress） | 无 | 否 | 本机排障、内网临时访问 |
| `https://<设备IP>:8443` | `deploy/https_proxy.py`（桌面自启） | 无 | 是 | 默认方案 |
| `https://<设备IP>`（443） | 同一个代理，systemd 服务 | 安装时一次 root | 是 | 想去掉端口号 |

明文 HTTP 的启动代码在 `web_admin/app.py` 末尾，用 `[A]` / `[B]` 两段注释标出了「明文直连」和「代理终止 TLS」的关系；代理只做 TLS 终止，Flask 的 `ssl_context` **不要开**，否则会和代理抢同一个端口。

## 2. 先选路线：自签名还是正规证书

| 路线 | 典型场景 | 客户端要不要装东西 | 能给内网 IP 签 | 续期 |
|---|---|---|---|---|
| 自签名（本文方案一） | 单台设备、内网、临时演示 | 要，每台客户端导一次 | 能 | 手动，到期重签 |
| 自建 / 企业 CA（mkcert、step-ca、AD CS） | 多台设备、园区内网 | 要，但只需装一次根证书 | 能（配合域名或 IP 的 SAN） | 根证书长期，站点证书定期签 |
| 公网 CA（Let's Encrypt、商业证书） | 有公网域名、对外服务 | 不要 | **不能**，公网 CA 不给私有 IP 签发 | 自动（ACME）或按年 |

结论先给：

- 只有内网 IP、没有域名 → 只能自签名或自建 CA；
- 有域名且能解析到设备 → 优先 Let's Encrypt，客户端零配置；
- 设备多、想一次配好 → 自建 CA 比逐台自签更省事。

## 3. 方案一：自签名证书

### 3.1 生成

证书和私钥放在 `dd/tls/`（`dd/` 已在 `.gitignore` 中，不会误提交）：

```bash
mkdir -p dd/tls
openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -keyout dd/tls/key.pem -out dd/tls/cert.pem \
  -subj "/CN=caos-bioguard" \
  -addext "subjectAltName=IP:192.0.2.10,DNS:guard.example.com,DNS:localhost,IP:127.0.0.1"
chmod 600 dd/tls/key.pem
```

三个要点：

- **SAN 决定一切**，CN 早已被浏览器忽略。用 IP 访问就把 IP 写进 `subjectAltName`，用域名访问就把域名写进去，多个地址可以并列。
- `openssl req -x509` 生成的证书默认带 `Basic Constraints: CA:TRUE`，因此它可以被直接当作根证书导入客户端。
- `-days 825` 是 Apple 平台对单张证书有效期的上限；自签虽然不受 Chrome 的 398 天限制，但建议不超过 825 天，并在日历上记好到期时间。

生成后自检：

```bash
openssl x509 -in dd/tls/cert.pem -noout -subject -dates -ext subjectAltName
```

### 3.2 启用

**8443（用户态，无需任何权限）**

```bash
python deploy/https_proxy.py --port 8443
```

`dd/tls/` 下同时存在 `cert.pem` 和 `key.pem` 时，`python autostart.py enable` 会把这条命令写进桌面自启，开机自动就绪。

**443（系统服务，需要 root 安装一次）**

```bash
sudo .venv/bin/python deploy/https_service.py install    # 安装并立即启动
sudo .venv/bin/python deploy/https_service.py status
sudo .venv/bin/python deploy/https_service.py uninstall  # 停用并删除
```

443 是特权端口。这里没有把代理跑成 root，而是用 systemd 的 `CAP_NET_BIND_SERVICE`，让服务仍以普通用户身份运行、只多一项「绑定低端口」的能力。单元文件在 `/etc/systemd/system/caos-https.service`。

### 3.3 让客户端信任（激活）

自签名证书第一次访问会报 `NET::ERR_CERT_AUTHORITY_INVALID`。三种处理方式，按省事程度排序：

**Windows（推荐当前用户范围，不需要管理员）**

```powershell
certutil -user -addstore Root .\cert.pem
certutil -user -store Root | findstr caos-bioguard
```

需要给整台机器所有用户生效时，用管理员 PowerShell 执行 `certutil -addstore Root .\cert.pem`，撤销时对应 `certutil -delstore Root ...`。

**macOS**

```bash
sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain cert.pem
```

**Linux**

```bash
sudo cp cert.pem /usr/local/share/ca-certificates/caos-bioguard.crt
sudo update-ca-certificates
```

**Firefox** 使用独立证书库，需要在「设置 → 隐私与安全 → 证书 → 查看证书 → 证书颁发机构 → 导入」里单独加一次；Chrome / Edge 走系统库，无需重复操作。

**手机端**：iOS 安装描述文件后还要到「设置 → 通用 → 关于本机 → 证书信任设置」里手动打开信任开关；Android 7 以后用户证书对 Chrome 生效，但部分 App 只认系统证书。

### 3.4 撤销信任（卸载）

```powershell
# Windows：当前用户范围
certutil -user -delstore Root caos-bioguard
# Windows：本机范围（管理员）
certutil -delstore Root caos-bioguard
```

```bash
# macOS
sudo security remove-trusted-cert -d cert.pem
# Linux
sudo rm /usr/local/share/ca-certificates/caos-bioguard.crt
sudo update-ca-certificates --fresh
```

注意顺序：**先撤服务端证书、再撤客户端信任**。反过来操作会让已缓存的证书继续被信任，直到浏览器重启或站点证书过期，排障时容易误判。

### 3.5 更换 IP / 域名后重签

改网络、换网段、加域名之后，旧证书的 SAN 就不再匹配，浏览器会报 `ERR_CERT_COMMON_NAME_INVALID`。流程：

1. 用新的 `subjectAltName` 重新生成一对证书（可以先输出到临时目录对比）；
2. 自检 SAN 是否包含**实际访问用的**地址；
3. 备份旧文件后替换 `dd/tls/cert.pem`、`dd/tls/key.pem`；
4. 重启代理：`sudo systemctl restart caos-https`；8443 那条杀掉进程即可，桌面自启会重新拉起；
5. 客户端删掉旧证书、导入新证书（同名同 CN 时更要先删，否则会出现「同一 CN 两张证书」的混乱）。

一次配多个入口的写法：

```bash
-addext "subjectAltName=IP:192.0.2.10,IP:192.0.2.11,DNS:guard.example.com,DNS:caos.local"
```

## 4. 方案二：正规证书（CA 签发）

### 4.1 公网域名 + Let's Encrypt

前提：域名解析到这台设备（或能通过 DNS-01 验证）、80 端口可被 ACME 访问、能重启代理。

```bash
sudo certbot certonly --standalone -d guard.example.com
```

证书在 `/etc/letsencrypt/live/guard.example.com/`，注意用 **fullchain**，缺中间证书会报「证书链不完整」：

```bash
python deploy/https_proxy.py --port 443 \
  --cert /etc/letsencrypt/live/guard.example.com/fullchain.pem \
  --key  /etc/letsencrypt/live/guard.example.com/privkey.pem
```

续期由 `certbot.timer` 负责，续期后要让代理重新加载证书：

```bash
systemctl restart caos-https
```

想省掉证书管理，可以把 Caddy 放在前面做反代，由它自动申请和续期，再把流量转给 `127.0.0.1:6100`；此时要传 `X-Forwarded-Proto: https`，否则 Flask 生成的绝对链接会退回 http。

### 4.2 企业内网 CA / 自建 CA

典型工具：AD CS、`step-ca`、`mkcert`、`openssl` 自建 CA。它们和自签的区别只有一点——**根证书只需在客户端装一次**，之后签发的站点证书都自动被信任，适合多台设备、多入口的园区场景。

`mkcert` 是最省事的本地做法，但本质仍是「自建 CA + 把 CA 装进信任库」：在设备上执行 `mkcert -install` 需要 root，在每台客户端也要装一次它的根证书，否则照样红锁。

### 4.3 与自签的差异，容易踩的地方

- **公网 CA 不会给私有 IP 签证书**，`192.168.*`、`10.*` 一律拒绝；内网要用 HTTPS 只有自签或内网 CA 两条路。
- 续期或换证书后必须让代理重新加载，否则仍在用旧证书。
- 内网通常访问不到 OCSP / CRL 地址，浏览器可能因超时拖慢首屏；内网 CA 建议在证书里省略 OCSP 地址。
- 商业证书的域名必须与访问地址一致，`www` 和非 `www` 算两个名字，要写进 SAN。

## 5. 部署注意事项（踩坑清单）

1. **代理只终止 TLS**：`web_admin/app.py` 继续跑明文，不要打开 Flask 的 `ssl_context`，否则会和代理抢端口。
2. **SAN 决定一切**：只写 CN 不写 SAN 的证书在现代浏览器里必然报错。
3. **明文 HTTP 下人脸 / 声纹数字口令登录被禁用是预期行为**，登录页会写明「需 HTTPS」，不要当成硬件故障去排查摄像头。
4. **443 不要用 root 跑代理**：systemd 的 `AmbientCapabilities=CAP_NET_BIND_SERVICE` 足够。
5. **同一端口不能起两个代理**：8443 与 443 可以并存，但两个进程抢一个端口会在日志里报绑定失败，后者直接退出。
6. **私钥权限 600，目录不入库**：`dd/tls/` 已被忽略；私钥不要发群、不要进工单附件。
7. **自签没有自动续期**：到期当天所有客户端同时报错，建议提前 30 天重签。
8. **换证书后浏览器有缓存**：必要时重启浏览器；开过 HSTS 的域名更要清状态。
9. **设备时间必须准**：单板机没有 RTC，NTP 未同步时时间偏差会让证书直接判定为「未生效 / 已过期」。
10. **不要把 6100 明文端口直接映射到公网**：需要外网访问时，只暴露 HTTPS 入口。
11. **反代场景**（nginx / Caddy 在前）：务必传 `X-Forwarded-Proto`、`X-Forwarded-For`，否则重定向和客户端 IP 都会错。

## 6. 排障速查

| 现象 | 常见原因 | 处理 |
|---|---|---|
| `ERR_CERT_AUTHORITY_INVALID` | 客户端没装这张自签证书 | 按 3.3 导入根证书 |
| `ERR_CERT_COMMON_NAME_INVALID` | SAN 不含当前访问的 IP / 域名 | 重签，把实际地址写进 SAN |
| `ERR_CERT_DATE_INVALID` | 设备时间不对，或证书过期 | 校时（NTP）/ 续签 |
| 页面能开，人脸仍显示「需 HTTPS」 | 还在用 http 访问，或代理没生效 | 换 https 地址，`curl -kI` 确认代理 |
| 443 连不上 | 服务没起来、端口被占 | `systemctl status caos-https`、`ss -ltn` |
| 页面 502 / 连接被重置 | 后台 6100 没起 | 看 `logs/` 与 `systemctl status` |
| 摄像头没有授权弹窗 | 非安全上下文，或浏览器策略禁用了摄像头 | 确认 `window.isSecureContext` 为 true |
| 同一证书装两遍后行为异常 | 同 CN 的旧证书残留 | 先 `delstore` 再重新导入 |

## 7. 交付前验证清单

```bash
# 1. 服务在听
ss -ltn | grep -E ':(443|8443|6100)'

# 2. 本机握手与证书信息
openssl s_client -connect 127.0.0.1:443 -servername guard.example.com </dev/null 2>/dev/null \
  | openssl x509 -noout -subject -dates -ext subjectAltName

# 3. 页面可达
curl -kI https://<设备IP>/login
```

浏览器里再确认两件事：控制台执行 `window.isSecureContext` 返回 `true`；登录页的多模态入口可以点开且不被标成「需 HTTPS」。

---

相关代码：`deploy/https_proxy.py`（TLS 终止代理）、`deploy/https_service.py`（443 系统服务安装）、`autostart.py`（8443 桌面自启）、`web_admin/app.py` 末尾的 `[A]/[B]` 注释。