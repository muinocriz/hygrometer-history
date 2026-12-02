# AGENTS.md

面向 AI Coding Agent 的项目说明文档，帮助快速理解代码结构、数据约定、接口边界与修改规范。

## 1. 项目概览

`hygrometer-history` 是一个静态可视化网页 + 本地蓝牙导出工具仓库，用于将米家蓝牙温湿度计 2（LYWSD03MMC，原厂固件）存储的每小时温湿度历史记录导出为 CSV，并在 GitHub Pages 上进行交互式可视化。

- **前端**：纯静态单文件 `index.html`（无构建步骤、无包管理器），通过 CDN 引入 ECharts，运行时 `fetch('data/history.csv')`。
- **数据导出 CLI**：`tools/mijia_history.py`，使用 `bleak` 通过 BLE GATT 直连设备读取历史数据，支持断点续传与中断保留。
- **本地网页 UI**：`tools/web_ui.py` + `tools/web_ui.html`，仅依赖 Python 标准库（`http.server`）与 `bleak`，提供扫描、调参、实时 SSE 进度、本地保存、浏览器下载以及静态预览 `index.html`。

## 2. 目录与文件索引

| 路径 | 职责 |
|---|---|
| `index.html` | 主可视化页面（HTML + CSS + JS 单文件）：温湿度日/月/年折线图、月内日变化叠加、每小时平均温度瓦片图、露点湿度舒适等级、Open-Meteo / 本地气象站参考区间柱、浅色/深色主题、桌面/手机版 PNG 导出、本地 CSV 导入合并 |
| `data/history.csv` | 站点默认加载的每小时温湿度数据（UTF-8 with BOM） |
| `data/cities.js` | 中国大陆地级行政区坐标数据（供 `index.html` 计算日出日落与民用晨昏蒙影） |
| `tools/mijia_history.py` | LYWSD03MMC 蓝牙 GATT 历史读取核心模块与 CLI |
| `tools/web_ui.py` | 本地 HTTP + SSE 服务端（默认 `127.0.0.1:8765`），同时托管项目根目录静态文件 |
| `tools/web_ui.html` | 本地网页 UI 前端单文件（无外部依赖） |
| `README.md` | 面向用户的完整说明、协议原理与常见问题 |
| `DEPLOY.md` | 本地启动服务器、打开网页、蓝牙连接与 GitHub Pages 部署指南 |
| `CHANGELOG.md` | 项目变更记录 |

## 3. 核心数据约定（修改时必须保持兼容）

### 3.1 `data/history.csv` 格式
- **编码**：UTF-8 with BOM（`utf-8-sig`），CRLF 或 LF 均可，导出默认带表头：
  ```csv
  时间(小时结束),最低温度℃,最低湿度%,最高温度℃,最高湿度%
  2026-10-31 14:00,20.1,58,20.5,60
  ```
- **时间语义**：每行时间表示该小时的**结束**时刻（例如 `14:00` 表示 `13:00–14:00`）。
- **路径固定性**：`index.html` 中 `CONFIG.dataUrl` 固定为 `'data/history.csv'`，`tools/web_ui.py` 中 `DEFAULT_OUTPUT` 固定为 `"data/history.csv"`。

### 3.2 本地保存 vs 浏览器下载命名约定
- **本地保存**：默认路径保持 `data/history.csv`，以便 `index.html` 直接读取最新数据。
- **浏览器下载**：默认文件名必须为 `history-yyyymmdd.csv`（例如 `history-20261031.csv`），防止多次下载覆盖旧文件。前端 `tools/web_ui.html`（`defaultDownloadFilename()`）与后端 `tools/web_ui.py`（`/api/download` 默认值）需保持一致。

## 4. 模块与接口说明

### 4.1 `tools/mijia_history.py`
- **BLE GATT 特性**（Base UUID: `-7a0a-4b0c-8a1a-6ff2997da3a6`）：
  - `ebe0ccb7` (`<I`)：设备时钟
  - `ebe0ccb9` (`<II`)：总记录数、当前存储记录数
  - `ebe0ccba` (`<I`)：写入起始序号
  - `ebe0ccbc` (`<IIhBhB`，14 字节)：通知推送单条历史记录
- **主要可复用 API**：
  - `FetchConfig`：封装 `scan_seconds`、`find_seconds`、`find_tries`、`connect_timeout`、`idle_seconds`、`retry_delay`、`retries`。
  - `scan_devices(...)`、`fetch_history(address, last, config=..., on_event=..., stop_event=...)`
  - `records_to_rows(recs, offset)`、`rows_to_csv_text(rows)`、`save_rows_to_csv(out, rows)`（原子写临时文件再 `os.replace`）。
- **平台注意**：macOS CoreBluetooth 不暴露真实 MAC，地址为本机 UUID，且必须在同进程内先扫描再连接；Windows/Linux 使用 MAC 地址。

### 4.2 `tools/web_ui.py` HTTP / SSE 接口
- `GET /` 或 `/ui`：返回 `tools/web_ui.html`。
- `GET /api/state`：返回当前任务状态快照（`state`、`active_task`、`devices`、`device_info`、`progress`、`logs`、`last_saved`、`preview`、`defaults`、`default_output`、`bleak_available`）。
- `GET /api/preview`：返回最近预览数据行。
- `GET /api/download[?filename=...]`：下载当前内存中的 CSV；未传 `filename` 时默认 `history-yyyymmdd.csv`，且强制规范为 `.csv` 结尾并取 `os.path.basename`。
- `GET /api/events`：SSE 实时事件流（初始发送 `snapshot`，每 15s 发送 keepalive）。
- `POST /api/scan`：启动 BLE 扫描。
- `POST /api/fetch`：启动历史读取任务（支持 `address`、`last`、`output`、`auto_save` 及 `FetchConfig` 字段）。
- `POST /api/stop`：请求中止当前任务并保留已收数据。
- `POST /api/save`：将当前已收数据保存到本地路径（默认 `data/history.csv`）。
- `POST /api/logs/clear`：清空日志缓冲。
- 其余 `GET /<path>`：安全校验在 `PROJECT_ROOT` 内后作为静态文件返回（例如 `/index.html`、`/data/history.csv`）。

### 4.3 `index.html`
- 顶部 `CONFIG` 对象控制默认位置（`locationName`、`lat`、`lon`、`tz`）、`minHoursPerDay`（默认 12）与 `dataUrl`（`data/history.csv`）。
- 支持 `?city=区划码` 或 `?city=城市名` URL 参数。
- 参考天气数据优先使用用户导入的本地气象站数据，其余日期回退到 Open-Meteo 历史接口。

## 5. 开发与验证命令

```bash
# Python 语法检查
python3 -m py_compile tools/mijia_history.py tools/web_ui.py

# 启动静态预览（仅看图表页）
python3 -m http.server 8000

# 启动本地网页 UI（含图表页静态托管）
python3 tools/web_ui.py --port 8765 --no-browser

# CLI 扫描与导出（需安装 bleak）
python3 tools/mijia_history.py scan
python3 tools/mijia_history.py auto -o data/history.csv
```

## 6. 修改约束与最佳实践

1. **零额外依赖**：`index.html` 与 `tools/web_ui.html` 不引入打包工具或前端框架；Python 端除 `bleak` 外仅使用标准库（Python 3.10+）。
2. **路径安全**：`tools/web_ui.py` 托管静态文件必须校验 `candidate.relative_to(PROJECT_ROOT)`，防止路径穿越；下载文件名必须经过 `os.path.basename` 清洗。
3. **不破坏历史数据兼容性**：不要随意更改 `CSV_HEADER` 列名或时间语义；`index.html` 需继续兼容 UTF-8 / GBK、逗号 / Tab 分隔及多文件同小时合并。
4. **文档同步**：功能、接口或默认行为变更时，同步更新 `README.md`、`CHANGELOG.md` 与 `AGENTS.md`。
