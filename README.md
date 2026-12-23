# EPD-Dashboard · 家庭食品存储看板

家庭食品存储管理系统：**客户端**（桌面 App，无边框 UI）或 **WebUI**（浏览器直接
访问）管理食品数据 → **服务端**（跑在 opi5p 家庭服务器上）落库 PostgreSQL、把
"最近到期 Top4"推送到墨水屏：每天 0 点定时推送做一次全刷（新数据包含新的
倒计时日期与当日日程）；食品局刷只由手动更新数据触发（防抖 10s、节流 5 分钟）；
推送到设备传输失败时记录详情并按指数退避自动重试（15 分钟起，封顶 6 小时），
不需要人工介入；重试成功即恢复正常节奏。

```
┌────────────────┐  HTTPS + Token(内网)   ┌──────────────────────┐  BLE 看板协议 v1   ┌───────────────┐
│ 客户端 (桌面)    │ ────────────────────→ │ 服务端 (opi5p)        │ ────────────────→ │ EPD-nRF5 墨水屏 │
│ Tauri2 + Vue3  │  /api/foods CRUD      │ FastAPI + PostgreSQL  │ 1bit 位图+到期数据  │ 800×480 BWR    │
│ 无边框窗口      │  /api/epd/push        │ + bleak + Pillow 渲染  │                   └───────────────┘
└────────────────┘                       └──────────────────────┘

同一套 REST API 还有两个入口：**WebUI**（浏览器访问服务端 `/ui`，开箱即用）与
**MCP**（stdio 服务端，供 AI Agent 管理库存）。服务端另经 BLE Secure DFU
对墨水屏做固件 OTA 升级。
```

三个入口（桌面客户端 / WebUI / MCP）共用同一套 REST API 与 Bearer Token 鉴权。

设计约束（来自目标机器固件）：

- 墨水屏设备**不接收文本**（无法存储字库）：服务端用 Pillow 把食品名称渲染成
  1-bit 位图（152×20，MSB-first，1=黑），随到期时间经 BLE 事务下发；
- 单屏最多 **4 条食品 + 2 条日程**，服务端按"最近到期优先"取 Top4；
- **位图 RLE 压缩**：固件 v0x2C+ 在 CAPS 里报 RLE 特征位，服务端把 1-bit 位图压成
  重复/字面码后下发（152×20 食品名 380B → 98B）；帧内必须是完整码流，`offset` 与
  CRC 仍按解压后字节算；旧固件不认该位就仍走裸传；
- 墨水屏刷新寿命有限：**每天 0 点定时推送做一次全刷**（新数据里包含新的倒计时
  日期与当日日程；若 0 点失败/错过，当天第一次成功推送补做全刷）；食品局部刷新
  （约 2s 不闪屏）只由手动更新数据触发，防抖 10s 合并 + 节流 5 分钟
  （固件 v24 起不再午夜自刷）；
- **传输成功校验**：BEGIN/每位图末片/COMMIT 都必须等到设备 OK 应答；最终传输
  失败时按阶段（扫描/连接/begin/位图/commit）记录详情到 `state_dir/last-failure.json`，
  并按指数退避（`EPD_FOOD_RETRY_BASE_SECONDS`=900 起翻倍，
  `EPD_FOOD_RETRY_MAX_SECONDS`=21600 封顶）自动重试：`epd-food-retry.timer`
  每 15 分钟拉起一次到点的重试，退避期内的 0 点/变更推送让位、不碰设备；
  手动推送不受退避限制。上次成功推送时间落在 `state_dir/last-success.json`，
  并导出 Prometheus textfile 指标供停摆告警；
- **重启自动补推**：面板内容只存在设备 RAM，重启/OTA 后就空了。`epd-food-watch.timer`
  每小时连一次、只读 16 字节诊断状态块随即断开（不传图形、不刷屏），用
  `boot_count` 变化或「设备 uptime 比距上次成功推送的时间还短」判定重启，
  判定成立立即全刷补推；探测结果同时记入 `state_dir/panel-state.json`、
  `GET /api/epd/status` 的 `device_probe` 与 `epd_food_device_*` 指标（兼作硬件健康检查）；
- **日程只上未来/进行中的**：CalDAV 请求窗口回看 60 天（跨天日程可能几天前就开始）、
  向前到 `EPD_FOOD_SCHEDULE_HORIZON_DAYS`，再按「结束时间 >= now」过滤——
  跨天日程显示 `月/日 时:分-月/日 时:分`，同日只显示开始时间；
- 协议详见 `../EPD-nRF5/docs/dashboard-protocol-v1.md`（帧构造在本仓库
  `server/epd_food_server/protocol.py`，与固件参考实现 `html/js/main.js` 逐字节对齐）；
- 客户端/WebUI/MCP **只**与服务端通信（HTTPS + Bearer Token），不直接触碰数据库
  与蓝牙。

## 目录

| 路径 | 内容 |
| --- | --- |
| `server/` | Python 服务端（FastAPI REST API + bleak BLE 客户端 + Pillow 文字渲染 + Secure DFU OTA） |
| `server/epd_dashboard_mcp.py` | MCP 服务端（stdio）：让 AI Agent 直接管理食品库存 |
| `client/` | Tauri 2 + Vue 3 + Element Plus 客户端（无边框窗口，五页含 OTA 管理） |
| `deploy/food-storage.nix` | NixOS 模块（PostgreSQL + systemd 服务/0 点定时器 + nginx vhost） |
| `tests/` | 协议帧 / 渲染 / API / 局部刷新策略 / OTA 包 / DFU 引擎测试 |
| `docs/` | 架构文档、部署手册、WebUI 原型与端到端回归脚本 |

## 快速开始

### 服务端（本机开发）

```bash
nix develop                      # 进入带全部依赖的 shell（含字体与 PG；DSN 已预设）
cd server
export EPD_FOOD_DSN="host=/run/postgresql dbname=epd_dashboard"  # 按本机 PG 调整
export EPD_FOOD_API_TOKEN="dev-token"
epd-food-server serve            # 或 python -m epd_food_server serve [--host --port]
```

首次启动自动建表（含渐进迁移）。浏览器打开 `http://127.0.0.1:8386/` 即是 WebUI
（库存管理、墨水屏预览与手动推送、固件 OTA、设置）。其他命令：

```bash
epd-food-server push-now               # 0 点 timer 走这条（当天首推即全刷）
epd-food-server push-now --manual      # 手动推送：不受退避限制，成功即清除重试状态
epd-food-server push-now --retry       # 退避定时器走这条（epd-food-retry.timer，每 15 分钟）
epd-food-server watch                  # 每小时探一次设备状态，重启过就全刷补推
epd-food-server ota-push fw-ota.zip    # 上传 nrfutil OTA 包并对设备升级（约 90s）
```

### 桌面客户端

```bash
nix develop .#client -c bash -c 'cd client && npm install && npm run tauri dev'
```

### AI Agent（MCP）

`server/epd_dashboard_mcp.py` 是 stdio MCP 服务端（依赖官方 `mcp` 包，仓库 `.venv`
已装），提供 list/add/update/consume/restore/delete 六个库存工具；录入与修改后
服务端自动防抖推送墨水屏，agent 无需关心推送。宿主（Claude Desktop 等）配置：

```json
{
  "mcpServers": {
    "epd-dashboard": {
      "command": "/path/to/EPD-Dashboard/.venv/bin/python",
      "args": ["-m", "epd_dashboard_mcp"],
      "cwd": "/path/to/EPD-Dashboard/server",
      "env": { "EPD_MCP_BASE_URL": "http://127.0.0.1:8386",
               "EPD_MCP_TOKEN": "dev-token" }
    }
  }
}
```

服务端开启鉴权时 `EPD_MCP_TOKEN` 必填；`EPD_MCP_BASE_URL` 缺省
`http://127.0.0.1:18313`，指向实际服务端地址即可。

### 部署到 opi5p

见 [docs/deploy.md](docs/deploy.md)。

## 运行测试

```bash
nix develop -c pytest tests/ -v
```

覆盖：协议帧构造/解析、文字渲染、REST API（FakeDB + httpx）、局部/全刷推送策略、
OTA 包解析、Secure DFU 引擎（仿真 bootloader）、CalDAV 拉取（含跨天事件回看窗口与
DTEND 时长）、传输失败退避重试、重启检测与指标导出。WebUI 另有端到端回归
`docs/ui/webtest.py`（需服务运行中）。
