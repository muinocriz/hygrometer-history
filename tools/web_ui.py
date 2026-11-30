#!/usr/bin/env python3
"""
米家蓝牙温湿度计2（LYWSD03MMC）本地网页 UI 服务。

无需额外依赖（仅需 mijia_history.py 使用的 bleak），启动后在浏览器中即可：
  - 扫描附近温湿度计设备并一键选择
  - 可视化调节扫描、连接、超时、续传、读取范围等全部参数
  - 实时查看接收进度与日志，随时中止并保留已收到的数据
  - 直接保存到本地 CSV（默认 data/history.csv）或浏览器下载，并预览图表页

用法：
  python tools/web_ui.py
  python tools/web_ui.py --port 8765 --no-browser
"""
from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import os
import queue
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOLS_DIR.parent
UI_HTML_PATH = TOOLS_DIR / "web_ui.html"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import mijia_history as mh  # noqa: E402

DEFAULT_OUTPUT = "data/history.csv"
MAX_LOG_ENTRIES = 300


def _now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _resolve_output_path(raw_path: str) -> Path:
    cleaned = (raw_path or DEFAULT_OUTPUT).strip() or DEFAULT_OUTPUT
    p = Path(cleaned).expanduser()
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    return p.resolve()


def _display_path(p: Path) -> str:
    try:
        return str(p.relative_to(PROJECT_ROOT))
    except ValueError:
        return str(p)


def _as_float(val: Any, name: str, min_val: float, max_val: float, default: float) -> float:
    if val is None or val == "":
        return default
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"参数 {name} 必须是数字") from exc
    if num < min_val or num > max_val:
        raise ValueError(f"参数 {name} 需在 {min_val:g} ~ {max_val:g} 之间")
    return num


def _as_int(val: Any, name: str, min_val: int, max_val: int, default: int) -> int:
    if val is None or val == "":
        return default
    try:
        num = int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"参数 {name} 必须是整数") from exc
    if num < min_val or num > max_val:
        raise ValueError(f"参数 {name} 需在 {min_val} ~ {max_val} 之间")
    return num


class HygrometerService:
    """管理后台 asyncio 事件循环、BLE 任务状态、数据缓存与 SSE 推送。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._subscribers: set[queue.Queue[tuple[str, dict[str, Any]]]] = set()

        self.state: str = "idle"  # idle / scanning / searching / connecting / fetching / retrying / stopping / done / error
        self.active_task: str | None = None  # "scan" | "fetch" | None
        self.devices: list[dict[str, Any]] = []
        self.device_info: dict[str, Any] | None = None
        self.progress: dict[str, Any] = {
            "received": 0,
            "expected": 0,
            "idle_wait": 0.0,
            "attempt": 0,
            "max_retries": mh.RETRIES,
            "start_idx": 0,
        }
        self.logs: list[dict[str, str]] = []
        self.last_saved: dict[str, Any] | None = None
        self.last_error: str | None = None

        self._records: dict[int, tuple[int, float, int, float, int]] = {}
        self._clock_offset: float | None = None

        self._stop_event: asyncio.Event | None = None
        self._future: Any = None

        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._run_loop, name="ble-loop", daemon=True)
        self._loop_thread.start()

    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def shutdown(self):
        self.stop_current()
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)

    # ---------- SSE 订阅与广播 ----------
    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]):
        with self._lock:
            self._subscribers.discard(q)

    def _broadcast(self, event: str, payload: dict[str, Any]):
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait((event, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((event, payload))
                except queue.Empty:
                    pass

    def _add_log(self, level: str, message: str):
        entry = {"time": _now_str(), "level": level, "message": message}
        with self._lock:
            self.logs.append(entry)
            if len(self.logs) > MAX_LOG_ENTRIES:
                self.logs = self.logs[-MAX_LOG_ENTRIES:]
        self._broadcast("log", entry)

    def clear_logs(self):
        with self._lock:
            self.logs.clear()
        self._broadcast("logs_cleared", {})

    def _set_state(self, state: str, error: str | None = None):
        with self._lock:
            self.state = state
            if error is not None:
                self.last_error = error
            elif state != "error":
                self.last_error = None
            active = self.active_task
        self._broadcast("status", {"state": state, "active_task": active, "error": self.last_error})

    def get_preview(self, limit: int = 80) -> dict[str, Any]:
        with self._lock:
            recs = dict(self._records)
            offset = self._clock_offset
        rows = mh.records_to_rows(recs, offset)
        total = len(rows)
        if total == 0:
            return {"count": 0, "first_time": None, "last_time": None, "rows": [], "truncated": False}
        if total <= limit:
            sample = rows
            truncated = False
        else:
            half = limit // 2
            sample = rows[:half] + rows[-half:]
            truncated = True
        return {
            "count": total,
            "first_time": rows[0][0],
            "last_time": rows[-1][0],
            "rows": [
                {
                    "time": r[0],
                    "tmin": r[1],
                    "hmin": r[2],
                    "tmax": r[3],
                    "hmax": r[4],
                }
                for r in sample
            ],
            "truncated": truncated,
        }

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "bleak_available": mh.BLEAK_AVAILABLE,
                "bleak_error": mh.BLEAK_IMPORT_ERROR,
                "project_root": str(PROJECT_ROOT),
                "default_output": DEFAULT_OUTPUT,
                "defaults": mh.FetchConfig.from_defaults().to_dict(),
                "state": self.state,
                "active_task": self.active_task,
                "devices": list(self.devices),
                "device_info": dict(self.device_info) if self.device_info else None,
                "progress": dict(self.progress),
                "logs": list(self.logs),
                "last_saved": dict(self.last_saved) if self.last_saved else None,
                "last_error": self.last_error,
                "preview": self.get_preview(60),
            }

    # ---------- 任务调度 ----------
    def start_scan(self, params: dict[str, Any]):
        if not mh.BLEAK_AVAILABLE:
            raise RuntimeError("未安装 bleak，请先执行 `pip install bleak`")

        scan_seconds = _as_float(params.get("scan_seconds"), "SCAN_SECONDS", 2, 120, mh.SCAN_SECONDS)
        only_mijia = bool(params.get("only_mijia", True))

        with self._lock:
            if self.active_task is not None:
                raise RuntimeError("当前已有正在运行的任务，请先停止后再试")
            self.active_task = "scan"
            self.state = "scanning"
            self.last_error = None

        self._broadcast("status", {"state": "scanning", "active_task": "scan", "error": None})

        async def runner():
            stop_ev = asyncio.Event()
            with self._lock:
                self._stop_event = stop_ev

            def on_event(ev: str, data: dict[str, Any]):
                if ev == "log":
                    self._add_log(data.get("level", "info"), data.get("message", ""))
                elif ev == "devices":
                    with self._lock:
                        self.devices = list(data.get("devices", []))
                    self._broadcast("devices", {"devices": self.devices})

            try:
                hits = await mh.scan_devices(
                    scan_seconds=scan_seconds,
                    only_mijia=only_mijia,
                    stop_event=stop_ev,
                    on_event=on_event,
                )
                if stop_ev.is_set():
                    self._add_log("warn", f"扫描已提前停止，共发现 {len(hits)} 台设备。")
                elif hits:
                    self._add_log("success", f"扫描完成，发现 {len(hits)} 台设备。")
                else:
                    self._add_log(
                        "warn",
                        "没有找到米家温湿度计。请确认设备在附近，并关闭手机米家 App 后重试。",
                    )
                with self._lock:
                    self.active_task = None
                    self._stop_event = None
                self._set_state("idle")
            except Exception as exc:
                self._add_log("error", f"扫描失败：{type(exc).__name__}: {exc}")
                with self._lock:
                    self.active_task = None
                    self._stop_event = None
                self._set_state("error", str(exc))

        self._future = asyncio.run_coroutine_threadsafe(runner(), self._loop)

    def start_fetch(self, params: dict[str, Any]):
        if not mh.BLEAK_AVAILABLE:
            raise RuntimeError("未安装 bleak，请先执行 `pip install bleak`")

        address = str(params.get("address", "")).strip()
        if not address:
            raise ValueError("请先选择设备、输入地址，或切换到自动连接（auto）")

        last_raw = params.get("last")
        last: int | None = None
        if last_raw not in (None, "", 0, "0"):
            last = _as_int(last_raw, "--last", 1, 100000, 0)

        cfg = mh.FetchConfig(
            scan_seconds=_as_float(params.get("scan_seconds"), "SCAN_SECONDS", 2, 120, mh.SCAN_SECONDS),
            find_seconds=_as_float(params.get("find_seconds"), "FIND_SECONDS", 3, 180, mh.FIND_SECONDS),
            find_tries=_as_int(params.get("find_tries"), "FIND_TRIES", 1, 20, mh.FIND_TRIES),
            connect_timeout=_as_float(params.get("connect_timeout"), "CONNECT_TIMEOUT", 5, 180, mh.CONNECT_TIMEOUT),
            idle_seconds=_as_float(params.get("idle_seconds"), "IDLE_SECONDS", 5, 300, mh.IDLE_SECONDS),
            retry_delay=_as_float(params.get("retry_delay"), "RETRY_DELAY", 0.5, 60, mh.RETRY_DELAY),
            retries=_as_int(params.get("retries"), "RETRIES", 0, 100, mh.RETRIES),
        )
        output_str = str(params.get("output") or DEFAULT_OUTPUT).strip() or DEFAULT_OUTPUT
        auto_save = bool(params.get("auto_save", True))

        with self._lock:
            if self.active_task is not None:
                raise RuntimeError("当前已有正在运行的任务，请先停止后再试")
            self.active_task = "fetch"
            self.state = "searching"
            self.last_error = None
            self.device_info = None
            self._records = {}
            self._clock_offset = None
            self.progress = {
                "received": 0,
                "expected": 0,
                "idle_wait": 0.0,
                "attempt": 0,
                "max_retries": cfg.retries,
                "start_idx": 0,
            }

        self._broadcast("status", {"state": "searching", "active_task": "fetch", "error": None})
        self._broadcast("progress", dict(self.progress))
        self._broadcast("preview", self.get_preview(60))

        mode_desc = f"最近 {last} 小时" if last else "全部历史"
        self._add_log("info", f"开始任务：目标 `{address}`，范围：{mode_desc}，输出：{output_str}")

        async def runner():
            stop_ev = asyncio.Event()
            with self._lock:
                self._stop_event = stop_ev

            store: dict[int, tuple[int, float, int, float, int]] = {}
            last_preview_push = 0.0

            def on_event(ev: str, data: dict[str, Any]):
                nonlocal last_preview_push
                if ev == "log":
                    self._add_log(data.get("level", "info"), data.get("message", ""))
                elif ev == "status":
                    st = data.get("state", "fetching")
                    self._set_state(st)
                elif ev == "device_info":
                    with self._lock:
                        self.device_info = dict(data)
                        if data.get("clock_offset") is not None:
                            self._clock_offset = data["clock_offset"]
                    self._broadcast("device_info", dict(data))
                elif ev == "progress":
                    with self._lock:
                        self.progress = dict(data)
                        self._records = dict(store)
                    self._broadcast("progress", dict(data))
                    now = time.monotonic()
                    if now - last_preview_push >= 2.0 and store:
                        last_preview_push = now
                        self._broadcast("preview", self.get_preview(60))

            try:
                recs, offset, status = await mh.fetch_history(
                    address,
                    last,
                    config=cfg,
                    store=store,
                    stop_event=stop_ev,
                    on_event=on_event,
                )
                with self._lock:
                    self._records = dict(recs)
                    self._clock_offset = offset

                self._broadcast("preview", self.get_preview(60))

                if status == "done":
                    self._add_log("success", f"读取完成，共收到 {len(recs)} 条记录。")
                elif status == "stopped":
                    self._add_log("warn", f"已手动停止，保留已收到的 {len(recs)} 条记录。")
                elif status == "not_found":
                    self._add_log("error", "未找到目标设备，任务结束。")
                else:
                    self._add_log("warn", f"读取结束（状态：{status}），共收到 {len(recs)} 条记录。")

                if auto_save and recs and offset is not None:
                    try:
                        saved = self.save_to_disk(output_str)
                        self._add_log(
                            "success",
                            f"已自动保存 {saved['count']} 条到 {saved['display_path']}"
                            f"（{saved['first_time']} ~ {saved['last_time']}）",
                        )
                    except Exception as save_exc:
                        self._add_log("error", f"自动保存失败：{save_exc}")
                elif not recs:
                    self._add_log("warn", "没有收到任何历史记录，未写入文件。")

                with self._lock:
                    self.active_task = None
                    self._stop_event = None
                self._set_state("done" if status == "done" else "idle")
            except Exception as exc:
                self._add_log("error", f"读取过程出错：{type(exc).__name__}: {exc}")
                with self._lock:
                    self.active_task = None
                    self._stop_event = None
                self._set_state("error", str(exc))

        self._future = asyncio.run_coroutine_threadsafe(runner(), self._loop)

    def stop_current(self) -> bool:
        with self._lock:
            ev = self._stop_event
            active = self.active_task
        if ev is None or active is None:
            return False
        self._set_state("stopping")
        self._add_log("warn", "正在停止当前任务……")
        self._loop.call_soon_threadsafe(ev.set)
        return True

    def save_to_disk(self, raw_path: str) -> dict[str, Any]:
        with self._lock:
            recs = dict(self._records)
            offset = self._clock_offset
        rows = mh.records_to_rows(recs, offset)
        if not rows:
            raise ValueError("当前没有可保存的历史记录，请先读取设备数据")
        target = _resolve_output_path(raw_path)
        info = mh.save_rows_to_csv(str(target), rows)
        assert info is not None
        info["display_path"] = _display_path(target)
        with self._lock:
            self.last_saved = dict(info)
        self._broadcast("saved", dict(info))
        return info

    def build_csv_bytes(self) -> bytes:
        with self._lock:
            recs = dict(self._records)
            offset = self._clock_offset
        rows = mh.records_to_rows(recs, offset)
        if not rows:
            raise ValueError("当前没有可导出的历史记录")
        text = mh.rows_to_csv_text(rows)
        return ("\ufeff" + text).encode("utf-8")


SERVICE = HygrometerService()


class WebUIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any):
        # 保持终端输出简洁
        pass

    def _send_json(self, status: int, data: dict[str, Any]):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path):
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        data = path.read_bytes()
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return parsed

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path in ("/", "/ui", "/ui/"):
            self._send_file(UI_HTML_PATH)
            return

        if path == "/api/state":
            self._send_json(HTTPStatus.OK, SERVICE.get_snapshot())
            return

        if path == "/api/preview":
            self._send_json(HTTPStatus.OK, SERVICE.get_preview(100))
            return

        if path == "/api/download":
            try:
                content = SERVICE.build_csv_bytes()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            default_filename = f"history-{datetime.now().strftime('%Y%m%d')}.csv"
            filename = (qs.get("filename", [default_filename])[0] or default_filename).strip()
            filename = os.path.basename(filename) or default_filename
            if not filename.lower().endswith(".csv"):
                filename += ".csv"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{urllib.parse.quote(filename)}\"; filename*=UTF-8''{urllib.parse.quote(filename)}",
            )
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/api/events":
            self._handle_sse()
            return

        # 顺便提供项目根目录的静态文件（如 /index.html、/data/history.csv、/data/cities.js）
        rel = urllib.parse.unquote(path.lstrip("/"))
        candidate = (PROJECT_ROOT / rel).resolve()
        try:
            candidate.relative_to(PROJECT_ROOT)
        except ValueError:
            self.send_error(HTTPStatus.FORBIDDEN, "Forbidden")
            return
        if candidate.is_file():
            self._send_file(candidate)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/scan":
                SERVICE.start_scan(body)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/fetch":
                SERVICE.start_fetch(body)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/stop":
                stopped = SERVICE.stop_current()
                self._send_json(HTTPStatus.OK, {"ok": True, "stopped": stopped})
                return
            if path == "/api/save":
                info = SERVICE.save_to_disk(str(body.get("output") or DEFAULT_OUTPUT))
                self._send_json(HTTPStatus.OK, {"ok": True, "saved": info})
                return
            if path == "/api/logs/clear":
                SERVICE.clear_logs()
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知接口"})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except RuntimeError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

    def _handle_sse(self):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q = SERVICE.subscribe()
        try:
            self._write_sse("snapshot", SERVICE.get_snapshot())
            while True:
                try:
                    ev, payload = q.get(timeout=15)
                    self._write_sse(ev, payload)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            SERVICE.unsubscribe(q)

    def _write_sse(self, event: str, payload: dict[str, Any]):
        data = json.dumps(payload, ensure_ascii=False)
        msg = f"event: {event}\ndata: {data}\n\n".encode("utf-8")
        self.wfile.write(msg)
        self.wfile.flush()


def _bind_server(host: str, port: int, auto_fallback: bool) -> ThreadingHTTPServer:
    if not auto_fallback:
        return ThreadingHTTPServer((host, port), WebUIHandler)
    for candidate in range(port, port + 20):
        try:
            return ThreadingHTTPServer((host, candidate), WebUIHandler)
        except OSError:
            continue
    # 全部占用时让系统分配空闲端口
    return ThreadingHTTPServer((host, 0), WebUIHandler)


def main():
    p = argparse.ArgumentParser(description="启动米家蓝牙温湿度计2 网页采集 UI")
    p.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p.add_argument("--port", type=int, default=None, help="监听端口（默认 8765，占用时自动递增）")
    p.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = p.parse_args()

    auto_fallback = args.port is None
    port = 8765 if args.port is None else args.port
    server = _bind_server(args.host, port, auto_fallback=auto_fallback)
    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}/"

    print(f"米家温湿度计采集 UI 已启动：{url}")
    print(f"历史图表预览地址：{url}index.html")
    if not mh.BLEAK_AVAILABLE:
        print("提示：当前 Python 环境未安装 bleak，请运行 `pip install bleak` 后再扫描或连接设备。")
    print("按 Ctrl+C 停止服务。")

    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务……")
    finally:
        SERVICE.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
