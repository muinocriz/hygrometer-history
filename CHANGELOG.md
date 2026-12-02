# Changelog

本文件记录项目的重要变更。

## Unreleased

### Added
- 新增本地网页可视化 UI（`tools/web_ui.py`、`tools/web_ui.html`），基于 Python 标准库 + `bleak`（无额外依赖），支持蓝牙设备扫描、参数调节、实时 SSE 进度与日志、随时停止并保留已收数据、保存本地 CSV 及跳转预览 `index.html`。
- `tools/mijia_history.py` 新增可编程接口（`FetchConfig`、`scan_devices`、`fetch_history`、`records_to_rows`、`rows_to_csv_text`、`save_rows_to_csv` 等）及事件回调与可中断停止支持，供 CLI 与网页 UI 复用。
- 新增面向 AI 协作开发的项目说明文档 `AGENTS.md`。
- 新增本地运行与部署指南 `DEPLOY.md`，涵盖本地服务器启动、网页访问、蓝牙设备连接与 GitHub Pages 发布说明。

### Changed
- 网页 UI 下载 CSV 的默认文件名改为 `history-yyyymmdd.csv`（例如 `history-20261031.csv`），防止多次下载时覆盖旧文件；本地保存默认路径仍保持 `data/history.csv`。
- 更新 `data/history.csv` 历史温湿度记录。
