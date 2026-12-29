<div align="center" markdown="1">
  <img src="https://img.icons8.com/fluency/150/000000/server.png" alt="Server Icon"/>
  <h1>☁️ Caos BioGuard - Web Admin Server</h1>
  <p><strong>智能集中管控中心 | The Intelligent Central Control Center</strong></p>
  
  <p>
    <img src="https://img.shields.io/badge/Framework-Flask-black?style=for-the-badge&logo=flask" />
    <img src="https://img.shields.io/badge/Database-MySQL-4479A1?style=for-the-badge&logo=mysql&logoColor=white" />
    <img src="https://img.shields.io/badge/Frontend-Jinja2%20%7C%20Bootstrap-7952B3?style=for-the-badge&logo=bootstrap&logoColor=white" />
    <a href="./LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue?style=for-the-badge" /></a>
  </p>
  
  [**English Version**](README_en.md) | [**返回主页**](../README.md)
</div>

---

## 🌟 核心使命

作为整个分布式人脸门禁考勤系统的“大脑”，**Web Admin** 负责统筹处理来自所有边缘设备的数据请求，提供强大的可视化管理大屏，并确立全局数据的绝对一致性与安全性。

---

## 🔮 炫酷功能亮点

<table>
  <tr>
    <td><b>📊 动态可视化大屏</b><br>基于现代化图表库，实时呈现今日考勤率、设备在线状态与人员通行趋势，打造科技感十足的监控中心。</td>
    <td><b>👥 全局人脸库管理</b><br>支持多条件极速检索、人员分组编排。更支持通过 Web 页面直接唤起摄像头录入高精度人脸底图。</td>
  </tr>
  <tr>
    <td><b>💻 边缘设备统管</b><br>在云端一键下发指令，远程控制边缘终端的业务模式（考勤/门禁）与启动参数，实现“一处修改，全网生效”。</td>
    <td><b>📝 多维数据穿透与导出</b><br>考勤流水、门禁记录、异常活体攻击报警记录全景追溯，支持自定义时间维度的 Excel 报表导出。</td>
  </tr>
  <tr>
    <td><b>⚙️ 灵活自定义元数据</b><br>系统内置企业考勤/社区门禁双模板。管理员可自由配置人员附加信息字段（如下拉框、多选框字典）。</td>
    <td><b>🔒 混合身份认证</b><br>支持传统高强度密码体系与基于 Base64 图像流的前端人脸活体识别双重登录模式，保障系统入口安全。</td>
  </tr>
</table>

---

## 🛠️ 后端架构与技术栈

本服务端采用经典的 **MVC** 分层架构设计，确保代码的高内聚与低耦合：

*   **路由层 (Routers)**：基于 `Flask` 蓝图 (Blueprints)，严格隔离 API 接口与页面渲染路由。
*   **服务层 (Services)**：`managers.py` 统筹核心业务逻辑，处理复杂的双向数据同步冲突。
*   **持久层 (Database)**：依托 `MySQL` 进行海量数据持久化，通过参数化查询彻底杜绝 SQL 注入。
*   **安全层 (Security)**：全局 `@app.before_request` 权限拦截，严格校验 Session 会话与 Device ID 权限边界。

---

## 🚀 部署指南

### 1. 数据库准备
**默认不需要 MySQL**：不配 `[MySQL]` 密码时系统开箱即用本地 SQLite，即可保存人脸库、考勤与权限数据。只有当多台云端需要共享集中数据库时才需安装 MySQL 5.7+：
```sql
CREATE DATABASE face_recognition DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
```

### 2. 环境配置
在项目根目录的 **`cloud.ini`**（不是已废弃的 `config.ini`）中确认 `[Deployment] services`（纯云端写 `services = cloud`，且根目录不要残留 `edge.ini`），需要 MySQL 时再配置 `[MySQL]`：
```ini
[MySQL]
host = 127.0.0.1
port = 3306
user = root
password = your_password
database = face_recognition
```

### 3. 启动服务
```bash
# 回到项目根目录执行 —— 推荐统一入口（含预检、单实例锁、按角色拉起进程树）
cd ..
python deploy/start.py

# 仅调试单独 Web 进程时（不走 launch.py 协调，勿与 6100 已有实例同跑）：
python -m web_admin.app
```
> 🎉 **提示**：首次启动会自动创建所需数据表；当初始密码未设置时，24 位随机初始管理员密码只打印一次到 `logs/web_admin.log`（查找 `WEB ADMIN INITIAL PASSWORD`），控制台/日志中的明文请妥善保管并登录后立即修改。不要单独依赖直接运行 `python web_admin/app.py`（直接路径执行可能使 `sys.path` 落在 `web_admin/` 而找不到根目录模块，请用 `-m web_admin.app` 或 `deploy/start.py`）。Docker 部署未验证、不推荐。

---

## 🧩 插件包格式与校验（注册中心）

注册中心采用**拔插式插件包**管理三类注册器（通知渠道 / 人脸存储后端 / Agent 工具）。所有插件（应用）均为一个包含 `__init__.py` 的 Python 软件包，自行放入对应目录即可被自动发现，无需在后台点击任何「添加插件」按钮。

### 自定义插件目录

| 注册器 | 自定义插件目录 |
| --- | --- |
| 通知渠道 | `custom_plugins/notify/` |
| 人脸存储后端 | `custom_plugins/face_store/` |
| Agent 工具 | `custom_plugins/agent_tools/` |

### 必须的格式

每个插件包需在其 `__init__.py` 中定义一个模块级 `INFO = PluginInfo(...)`，注册中心据此读取并校验该应用。**必填属性**如下：

| 属性 | 说明 |
| --- | --- |
| `name` | 英文标识符（合法 Python 标识符，如 `health_check`） |
| `display_name` | 中文名（如 `服务健康检查`） |
| `description` | 应用内容说明 |
| `origin` | `'system'`（内置）/ `'custom'`（自定义） |
| `entry` | 实现本体（类 / 实例 / 工厂） |

可选属性 `tags` 为标签列表，用于注册中心的标签筛选。

### 示例

```python
from registry.base import PluginInfo


class HealthCheckChannel:
    name = 'health_check'
    display_name = '服务健康检查'


INFO = PluginInfo(
    name='health_check',
    display_name='服务健康检查',
    description='定时探测服务健康状态并告警',
    origin='custom',
    entry=HealthCheckChannel(),
    tags=['通知', '健康检查'],
)
```

### 校验规则

*   单个 `.py` 文件不是合法的插件形式，必须为包含 `__init__.py` 的软件包子包，否则同样**爆红提示**。
*   缺少任一必填属性、`name` 非法、`origin` 非法或 `entry` 为空，均视为**格式错误**。
*   格式错误的插件不会展示在应用列表中，而会在注册中心的「异常应用」区域**爆红提示**，并附带具体错误原因。
*   格式正确的插件会立即出现在对应注册器中，并支持模糊搜索、标签筛选与类型筛选。

---

## 📄 协议与授权 (Server License)

本服务端代码采用 **[Apache License 2.0](LICENSE)** 协议开源。您可以自由地使用、修改和分发本项目代码，但需遵守协议中的相关规定。
