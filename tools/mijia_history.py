#!/usr/bin/env python3
"""
导出米家蓝牙温湿度计2（LYWSD03MMC，原厂固件）中存储的每小时最高/最低温湿度到 CSV。

依赖：  pip install bleak
支持：  macOS、Windows 10/11、Linux（含树莓派）

用法：
  python mijia_history.py scan                         # 扫描设备
  python mijia_history.py <地址> -o history.csv        # 导出全部历史
  python mijia_history.py <地址> --last 48             # 只导出最近 48 小时
  python mijia_history.py auto                         # 自动连接第一个 LYWSD03MMC

  <地址>：macOS 上填 scan 显示的 UUID；Windows / Linux 上填 MAC 地址。

特性：
  - 传输卡住或断线时自动重连，从断点续传
  - 随时 Ctrl+C，已收到的数据照样写入 CSV
注意：
  - 运行前关闭手机米家 App（或关手机蓝牙），设备同一时间只允许一个连接
  - 不要拔电池，拔掉后设备里的历史数据会丢失
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import os
import struct
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Callable

try:
    from bleak import BleakClient, BleakScanner
    BLEAK_AVAILABLE = True
    BLEAK_IMPORT_ERROR: str | None = None
except ImportError as exc:
    BleakClient = None  # type: ignore[assignment]
    BleakScanner = None  # type: ignore[assignment]
    BLEAK_AVAILABLE = False
    BLEAK_IMPORT_ERROR = str(exc)

# ---------------- 时间参数（秒） ----------------
SCAN_SECONDS = 20       # scan 命令的扫描时长
FIND_SECONDS = 30       # 连接前查找设备，每次的扫描时长
FIND_TRIES = 3          # 查找设备的次数
CONNECT_TIMEOUT = 60    # 建立连接的超时
IDLE_SECONDS = 40       # 多久收不到新数据算卡住
RETRY_DELAY = 4         # 续传前的等待
RETRIES = 10            # 最多续传次数

# ---------------- 协议 ----------------
BASE = "-7a0a-4b0c-8a1a-6ff2997da3a6"
UUID_TIME = "ebe0ccb7" + BASE         # 设备时钟（未校时则为开机后秒数）
UUID_NUM_RECORDS = "ebe0ccb9" + BASE  # <II：总记录数, 当前存储记录数
UUID_RECORD_IDX = "ebe0ccba" + BASE   # <I：从第几条开始读
UUID_HISTORY = "ebe0ccbc" + BASE      # 通知：逐条推送历史记录

HISTORY_FMT = "<IIhBhB"  # 序号, 时间戳, 最高温×10, 最高湿, 最低温×10, 最低湿
HISTORY_LEN = struct.calcsize(HISTORY_FMT)

MIJIA_NAME_KEYWORDS = ("LYWSD03", "ATC", "MJ_HT")
CSV_HEADER = ["时间(小时结束)", "最低温度℃", "最低湿度%", "最高温度℃", "最高湿度%"]

# 多次连接之间共享的结果（续传、Ctrl+C 时都能保存）
records: dict[int, tuple[int, float, int, float, int]] = {}
clock_offset: float | None = None

EventCallback = Callable[[str, dict[str, Any]], None]


@dataclass
class FetchConfig:
    scan_seconds: float = SCAN_SECONDS
    find_seconds: float = FIND_SECONDS
    find_tries: int = FIND_TRIES
    connect_timeout: float = CONNECT_TIMEOUT
    idle_seconds: float = IDLE_SECONDS
    retry_delay: float = RETRY_DELAY
    retries: int = RETRIES

    @classmethod
    def from_defaults(cls) -> "FetchConfig":
        return cls(
            scan_seconds=SCAN_SECONDS,
            find_seconds=FIND_SECONDS,
            find_tries=FIND_TRIES,
            connect_timeout=CONNECT_TIMEOUT,
            idle_seconds=IDLE_SECONDS,
            retry_delay=RETRY_DELAY,
            retries=RETRIES,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _require_bleak():
    if not BLEAK_AVAILABLE:
        raise RuntimeError(
            "未安装 bleak 蓝牙库，请先运行 `pip install bleak`"
            + (f"（{BLEAK_IMPORT_ERROR}）" if BLEAK_IMPORT_ERROR else "")
        )


def _emit(on_event: EventCallback | None, event: str, payload: dict[str, Any]):
    if on_event is not None:
        on_event(event, payload)


async def _sleep_interruptible(seconds: float, stop_event: asyncio.Event | None) -> bool:
    """等待指定秒数；若中途收到 stop_event 则立即返回 True。"""
    if stop_event is None:
        await asyncio.sleep(seconds)
        return False
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


# ---------------- 设备查找 ----------------
async def scan_devices(
    scan_seconds: float | None = None,
    only_mijia: bool = True,
    stop_event: asyncio.Event | None = None,
    on_event: EventCallback | None = None,
) -> list[dict[str, Any]]:
    """扫描附近蓝牙设备，返回按信号强度排序的设备列表。"""
    _require_bleak()
    timeout = SCAN_SECONDS if scan_seconds is None else scan_seconds
    _emit(on_event, "log", {"level": "info", "message": f"扫描 {timeout:g} 秒……"})

    found: dict[str, dict[str, Any]] = {}

    def on_detect(device, adv):
        name = device.name or getattr(adv, "local_name", None) or ""
        is_mijia = any(k in name for k in MIJIA_NAME_KEYWORDS)
        if only_mijia and not is_mijia:
            return
        rssi = getattr(adv, "rssi", None)
        found[device.address] = {
            "address": device.address,
            "name": name or "(未命名设备)",
            "rssi": rssi,
            "is_mijia": is_mijia,
        }

    scanner = BleakScanner(detection_callback=on_detect)
    await scanner.start()
    try:
        await _sleep_interruptible(timeout, stop_event)
    finally:
        await scanner.stop()

    hits = sorted(
        found.values(),
        key=lambda item: (
            not item["is_mijia"],
            -(item["rssi"] if item["rssi"] is not None else -999),
            item["name"],
        ),
    )
    _emit(on_event, "devices", {"devices": hits})
    return hits


async def scan():
    print(f"扫描 {SCAN_SECONDS} 秒……")
    hits = await scan_devices(scan_seconds=SCAN_SECONDS, only_mijia=True)
    for d in hits:
        print(f"  {d['address']}   {d['name']}")
    if not hits:
        print("没有找到米家温湿度计。请确认设备在附近，并关闭手机米家 App 后重试。")


async def find_device(
    address: str,
    config: FetchConfig | None = None,
    stop_event: asyncio.Event | None = None,
    on_event: EventCallback | None = None,
):
    """先扫描再连接：macOS 上必须在同一进程里扫到设备才能连接。"""
    _require_bleak()
    cfg = config or FetchConfig.from_defaults()
    want = address.upper()

    def match(d, _adv):
        if want == "AUTO":
            return (d.name or "").startswith("LYWSD03")
        return d.address.upper() == want

    for i in range(1, cfg.find_tries + 1):
        if stop_event and stop_event.is_set():
            return None
        msg = f"查找设备（第 {i}/{cfg.find_tries} 次，最多 {cfg.find_seconds:g} 秒）……"
        if on_event is None:
            print(msg)
        else:
            _emit(on_event, "log", {"level": "info", "message": msg})

        found_device = None
        found_event = asyncio.Event()

        def on_detect(d, adv):
            nonlocal found_device
            if found_device is None and match(d, adv):
                found_device = d
                found_event.set()

        scanner = BleakScanner(detection_callback=on_detect)
        await scanner.start()
        try:
            waiters = [asyncio.create_task(found_event.wait())]
            if stop_event is not None:
                waiters.append(asyncio.create_task(stop_event.wait()))
            done, pending = await asyncio.wait(
                waiters,
                timeout=cfg.find_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
        finally:
            await scanner.stop()

        if stop_event and stop_event.is_set():
            return None
        if found_device is not None:
            return found_device
    return None


# ---------------- 一次连接内的接收 ----------------
async def session(
    device,
    start: int | None,
    last: int | None,
    first: bool,
    *,
    config: FetchConfig | None = None,
    store: dict[int, tuple[int, float, int, float, int]] | None = None,
    offset_box: list[float | None] | None = None,
    attempt: int = 0,
    stop_event: asyncio.Event | None = None,
    on_event: EventCallback | None = None,
) -> str:
    """连接一次并接收历史，返回 done / disconnected / stalled / stopped。"""
    global clock_offset
    _require_bleak()
    cfg = config or FetchConfig.from_defaults()
    target_records = records if store is None else store
    disconnected = asyncio.Event()
    last_rx = time.monotonic()

    def on_history(_, data: bytearray):
        nonlocal last_rx
        last_rx = time.monotonic()
        if len(data) >= HISTORY_LEN:
            idx, ts, tmax, hmax, tmin, hmin = struct.unpack_from(HISTORY_FMT, data)
            target_records[idx] = (ts, tmin / 10, hmin, tmax / 10, hmax)

    _emit(on_event, "status", {"state": "connecting"})
    async with BleakClient(
        device,
        timeout=cfg.connect_timeout,
        disconnected_callback=lambda _: disconnected.set(),
    ) as client:
        current_offset = clock_offset if offset_box is None else offset_box[0]
        if current_offset is None:
            raw = await client.read_gatt_char(UUID_TIME)
            current_offset = time.time() - struct.unpack_from("<I", raw)[0]
            if offset_box is None:
                clock_offset = current_offset
            else:
                offset_box[0] = current_offset

        total, current = struct.unpack_from("<II", await client.read_gatt_char(UUID_NUM_RECORDS))
        expected = min(last, current) if last else current
        if first:
            msg = f"设备共记录过 {total} 条，当前保存 {current} 条，本次读取 {expected} 条"
            if on_event is None:
                print(msg)
            else:
                _emit(on_event, "log", {"level": "info", "message": msg})
        _emit(
            on_event,
            "device_info",
            {
                "address": device.address,
                "name": device.name or "",
                "total": total,
                "current": current,
                "expected": expected,
                "clock_offset": current_offset,
            },
        )

        if start is None and last:
            start = max(total - last + 1, 0)
        if start is not None:
            await client.write_gatt_char(UUID_RECORD_IDX, struct.pack("<I", start), response=True)

        _emit(on_event, "status", {"state": "fetching"})
        await client.start_notify(UUID_HISTORY, on_history)
        last_rx = time.monotonic()
        while True:
            n = len(target_records)
            wait = time.monotonic() - last_rx
            _emit(
                on_event,
                "progress",
                {
                    "received": n,
                    "expected": expected,
                    "idle_wait": round(wait, 1),
                    "attempt": attempt,
                    "max_retries": cfg.retries,
                    "start_idx": start or 0,
                },
            )
            if stop_event and stop_event.is_set():
                return "stopped"
            if n >= expected:
                return "done"
            if disconnected.is_set():
                return "disconnected"
            if wait > cfg.idle_seconds:
                # 只差最后 1 条（当前小时还没写完）时视为完成
                return "done" if n >= expected - 1 else "stalled"
            if on_event is None:
                tip = f"，已 {wait:.0f} 秒没有新数据" if wait > 5 else ""
                print(f"\r已接收 {n}/{expected} 条{tip}        ", end="", flush=True)
            if await _sleep_interruptible(0.5, stop_event):
                return "stopped"


# ---------------- 主流程：连接 + 续传 ----------------
async def fetch_history(
    address: str,
    last: int | None = None,
    *,
    config: FetchConfig | None = None,
    store: dict[int, tuple[int, float, int, float, int]] | None = None,
    stop_event: asyncio.Event | None = None,
    on_event: EventCallback | None = None,
) -> tuple[dict[int, tuple[int, float, int, float, int]], float | None, str]:
    """连接设备并断点续传读取历史记录，返回 (records, clock_offset, status)。"""
    _require_bleak()
    cfg = config or FetchConfig.from_defaults()
    target_records = records if store is None else store
    offset_box: list[float | None] | None = None if store is None else [None]

    start = None
    no_progress = 0

    for attempt in range(cfg.retries + 1):
        if stop_event and stop_event.is_set():
            return target_records, (clock_offset if offset_box is None else offset_box[0]), "stopped"

        _emit(on_event, "status", {"state": "searching"})
        device = await find_device(address, config=cfg, stop_event=stop_event, on_event=on_event)
        if stop_event and stop_event.is_set():
            return target_records, (clock_offset if offset_box is None else offset_box[0]), "stopped"
        if device is None:
            msg = (
                "扫描不到设备。请确认：1) 手机米家 App 已关闭；2) 电脑离传感器足够近；"
                "3) 地址与 scan 输出一致；4) 可尝试关闭再打开电脑蓝牙。"
            )
            if on_event is None:
                print(msg)
            else:
                _emit(on_event, "log", {"level": "error", "message": msg})
            return target_records, (clock_offset if offset_box is None else offset_box[0]), "not_found"

        if attempt == 0:
            msg = f"连接 {device.address} ({device.name}) ……"
            if on_event is None:
                print(msg)
            else:
                _emit(on_event, "log", {"level": "info", "message": msg})

        before = len(target_records)
        try:
            status = await session(
                device,
                start,
                last,
                first=(attempt == 0),
                config=cfg,
                store=target_records,
                offset_box=offset_box,
                attempt=attempt,
                stop_event=stop_event,
                on_event=on_event,
            )
        except Exception as e:
            status = f"连接出错（{type(e).__name__}: {e}）"
        if on_event is None:
            print()

        final_offset = clock_offset if offset_box is None else offset_box[0]
        if status in ("done", "stopped"):
            return target_records, final_offset, status

        no_progress = no_progress + 1 if len(target_records) == before else 0
        if no_progress >= 3:
            msg = "连续 3 次都没有收到新数据，停止。"
            if on_event is None:
                print(msg)
            else:
                _emit(on_event, "log", {"level": "warn", "message": msg})
            return target_records, final_offset, "no_progress"
        if attempt == cfg.retries:
            msg = f"已续传 {cfg.retries} 次，停止。"
            if on_event is None:
                print(msg)
            else:
                _emit(on_event, "log", {"level": "warn", "message": msg})
            return target_records, final_offset, "max_retries"

        if target_records:  # 从已收到的最大序号往前一条开始（重复的会自动去重）
            start = max(max(target_records) - 1, 0)
        reason = {"disconnected": "连接断开", "stalled": "传输停住"}.get(status, status)
        msg = (
            f"{reason}。{cfg.retry_delay:g} 秒后第 {attempt + 1}/{cfg.retries} 次重试，"
            f"从第 {start or 0} 条开始 ……"
        )
        if on_event is None:
            print(msg)
        else:
            _emit(on_event, "status", {"state": "retrying"})
            _emit(on_event, "log", {"level": "warn", "message": msg})
        if await _sleep_interruptible(cfg.retry_delay, stop_event):
            return target_records, final_offset, "stopped"

    return target_records, (clock_offset if offset_box is None else offset_box[0]), "done"


async def fetch(address: str, last: int | None):
    await fetch_history(address, last, config=FetchConfig.from_defaults())


# ---------------- 输出 ----------------
def records_to_rows(
    recs: dict[int, tuple[int, float, int, float, int]],
    offset: float | None,
) -> list[tuple[str, float, int, float, int]]:
    if not recs or offset is None:
        return []
    rows = []
    for idx in sorted(recs):
        ts, tmin, hmin, tmax, hmax = recs[idx]
        t = datetime.fromtimestamp(ts + offset).replace(second=0, microsecond=0)
        rows.append((t.strftime("%Y-%m-%d %H:%M"), tmin, hmin, tmax, hmax))
    return rows


def rows_to_csv_text(rows: list[tuple[str, float, int, float, int]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CSV_HEADER)
    w.writerows(rows)
    return buf.getvalue()


def save_rows_to_csv(out: str, rows: list[tuple[str, float, int, float, int]]) -> dict[str, Any] | None:
    if not rows:
        return None
    out_dir = os.path.dirname(os.path.abspath(out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    tmp_path = f"{out}.tmp.{os.getpid()}"
    with open(tmp_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADER)
        w.writerows(rows)
    os.replace(tmp_path, out)
    return {
        "path": out,
        "count": len(rows),
        "first_time": rows[0][0],
        "last_time": rows[-1][0],
    }


def save_csv(out: str):
    rows = records_to_rows(records, clock_offset)
    if not rows:
        print("没有收到任何历史记录。")
        return
    info = save_rows_to_csv(out, rows)
    if info:
        print(f"已导出 {info['count']} 条到 {info['path']}（{info['first_time']} ~ {info['last_time']}）")


def main():
    global IDLE_SECONDS, RETRIES
    p = argparse.ArgumentParser(description="导出 LYWSD03MMC 每小时最高/最低温湿度")
    p.add_argument("address", help="设备地址；scan = 扫描；auto = 自动连接第一个 LYWSD03MMC")
    p.add_argument("-o", "--output", default="history.csv", help="输出 CSV 文件名")
    p.add_argument("--last", type=int, help="只读取最近 N 小时")
    p.add_argument("--idle", type=float, default=IDLE_SECONDS, help=f"多少秒没新数据算卡住（默认 {IDLE_SECONDS}）")
    p.add_argument("--retries", type=int, default=RETRIES, help=f"最多续传次数（默认 {RETRIES}）")
    a = p.parse_args()
    IDLE_SECONDS, RETRIES = a.idle, a.retries

    if a.address.lower() == "scan":
        asyncio.run(scan())
        return
    try:
        asyncio.run(fetch(a.address, a.last))
    except KeyboardInterrupt:
        print("\n已手动中断，保存已收到的数据 ……")
    finally:
        save_csv(a.output)


if __name__ == "__main__":
    main()
