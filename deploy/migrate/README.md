# CaosBioGuard 迁移工具

[**简体中文**](README.md) | [**English**](README_en.md)

这个目录只放**迁移代码**；迁移包默认生成在仓库根目录的 `migrations/`，已被 `.gitignore` 忽略。

目标：一条命令完成“备份 -> 打包”，网络可达时再“直推目标机 -> 远程恢复”；SCP/SSH 不可达时，包仍然留在本机，可以 U 盘/网盘搬走。

## 快速命令

在仓库根目录执行：

```bash
# 只备份、打包
python -m deploy.migrate backup

# 查看包摘要
python -m deploy.migrate inspect migrations/caos-migrate-xxx.tar.gz

# 在本机恢复（会覆盖 dd/、人脸、上传文件，默认也恢复 edge.ini / cloud.ini；旧包内 config.ini 兼容恢复但程序默认不读它）
python -m deploy.migrate restore migrations/caos-migrate-xxx.tar.gz --yes

# 直接推到目标机并远程恢复（目标机需已 clone 同一份代码、有 deploy/migrate）
python -m deploy.migrate push pi@192.168.1.20 --apply

# 先停目标机再恢复（目标机是 Linux + deploy/pi/stop_all.sh）
python -m deploy.migrate push pi@192.168.1.20 --apply --stop-remote --target-dir /home/pi/venvs

# Windows 目标机，Python 命令可能是 python
python -m deploy.migrate push user@192.168.0.30 --apply --remote-python python --target-dir C:/CaosBioGuard
```

`push` 即使 SSH/SCP 失败，也会先在本机生成 `migrations/*.tar.gz`，并输出手动恢复命令。

## 包里有什么

```text
manifest.json                  # 来源主机、角色、版本、逐文件 sha256
payload/
  edge.ini                     # 含密钥，存在才打包，包权限尽量设为 600
  cloud.ini                    # 含密钥，存在才打包，包权限尽量设为 600
  # （源机若只有旧 config.ini 而无拆分 ini，则回退打包 config.ini 兼容旧现场）
  data/dd/                     # records.db、sync_*.db、admin_face.npz 等
  data/sideUI/dd/
  data/sideUI/face_images/
  data/web_admin/uploads/
```

**不包含**：

- 源码：目标机自己 `git clone`；
- `.venv/`：操作系统/CPU 架构不通用；
- `dd/instance.lock`、`dd/instance.json`、`dd/launcher_blocked.json`：机器本地状态；
- `logs/`：默认不包含，需要时加 `--include-logs`。

SQLite 数据库优先用 `sqlite3.Connection.backup()` 生成一致性副本，服务运行中也可以备份；普通文件直接复制。人脸图片、上传文件很多时包会比较大，这是正常的。

## 恢复时做了什么

1. 检查目标机 `dd/instance.json` 里的 PID，如果实例还在跑，默认拒绝覆盖；
2. 默认先给目标机做一份 `migrations/caos-rollback-*.tar.gz`；
3. 校验包内每个文件的 sha256；
4. 替换 `dd/`、`sideUI/dd/`、`sideUI/face_images/`、`web_admin/uploads/`；
5. 默认恢复源包的 `edge.ini` / `cloud.ini`。若目标机根目录存在包里**没有**的另一份 ini（例如纯云端包恢复到曾跑过边缘的旧机器），工具会把目标机多出的旧 ini **移入 `migrations/retired-config-*/` 备份目录**而非删除——避免残留的 `edge.ini` 抢占 `node_config_path()`（它优先于 `cloud.ini`）。不想覆盖目标机配置时加 `--no-config`（完全不碰目标机任何 ini）；
6. 删除恢复出来的锁文件和熔断标记。

恢复不会自动启动服务。恢复后先预检：

```bash
python deploy/start.py --check
```

## 三种迁移场景

### 云端迁移

- 如果云端用本地 SQLite：直接 `backup` 后恢复到新云端；
- 如果云端用 MySQL + R2：本工具只迁本地 `dd/` 和上传/人脸文件，MySQL 另用 `mysqldump --single-transaction`，R2/S3 桶单独同步；
- 新云端必须使用新的唯一 `cloud_id`；`[Sync] secret` 要与所有边缘一致。

### 边缘迁移

- 换硬件但保留设备身份：保持同一个 `device_id`，不要把新旧两台同时上线；
- 新设备新身份：恢复后改新 `device_id`；
- 旧机还能开机时先等 outbox 清空；旧机已坏就直接恢复 `sync_outbox.db`，云端会按幂等键去重。

### 混合迁移

顺序固定：**停写/备份 -> 新云端 -> 逐台边缘改 endpoint/secret 并补传 -> 下线旧云端**。

## 注意事项

- `edge.ini` / `cloud.ini` 含 `[Security] encryptionkey`、同步 `secret`、数据库密码。迁移包必须当敏感文件保管，不要发群、不要提交 Git。
- **迁移同一套本地数据库**（连 `dd/` 里的 SQLite 一起搬迁恢复）时，目标机恢复后的 `encryptionkey` 必须与旧数据一致，否则旧库加密字段无法解密（`deploy/migrate` 默认连 ini 一起恢复正是为了保证这一点；只有跨机「通过同步接口」下发模板时两端 `encryptionkey` 才可以不同）。
- 不要把边缘的 `dd/records.db` 覆盖到云端 MySQL。
- 跨 Windows/Linux 或 x86_64/arm64 迁移时，源码和数据可以搬，`.venv` 必须在新机重建。
- 恢复前最好停服务；本工具会拒绝 PID 还活着的目标机，`--force` 只用于你确认可以覆盖的场景。

## 代码结构

- `core.py`：备份、打包、校验、恢复、SCP 直推；
- `__main__.py`：`backup` / `inspect` / `restore` / `push` 四个子命令；
- `__init__.py`：迁移包格式版本。
