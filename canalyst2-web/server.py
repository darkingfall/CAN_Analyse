# -*- coding: utf-8 -*-
"""
CANalyst-II Web 收发服务

浏览器无法直接访问 USB 设备，因此由本服务通过 ctypes 调用创芯科技
ControlCAN.dll，网页端通过 HTTP + WebSocket 完成收发。

用法:
    python server.py                  # 默认 127.0.0.1:8000
    python server.py --port 9000
    python server.py --dll D:\SDK\ControlCAN.dll
    python server.py --sim            # 强制模拟模式（无硬件时演示）

注意: 官方 ControlCAN.dll 多为 32 位，若用 64 位 Python 运行，本服务会自动
      通过内置的 32 位桥接进程（py32\python.exe + bridge32.py）加载 DLL。
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import queue
import random
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
BRIDGE_SCRIPT = os.path.join(BASE_DIR, "bridge32.py")
# 免安装的 32 位 Python 运行时（官方 embed 包解压到 py32\）
PY32_PATH = os.path.join(BASE_DIR, "py32", "python.exe")

DEVICE_TYPES = {
    4: "CANalyst-II (USBCAN2)",
    3: "USBCAN-I",
    5: "USBCAN-E-U",
}

# SJA1000 16MHz 常用波特率对应的 BTR0 / BTR1
BAUD_TIMING = {
    1000000: (0x00, 0x14),
    800000: (0x00, 0x16),
    500000: (0x00, 0x1C),
    250000: (0x01, 0x1C),
    125000: (0x03, 0x1C),
    100000: (0x04, 0x1C),
    50000: (0x09, 0x1C),
    20000: (0x18, 0x1C),
    10000: (0x31, 0x1C),
    5000: (0x09, 0x6F),
}


# --------------------------------------------------------------------------- #
# ctypes 结构体（与 ControlCAN.h 保持一致）
# --------------------------------------------------------------------------- #
class VCI_INIT_CONFIG(ctypes.Structure):
    _fields_ = [
        ("AccCode", ctypes.c_uint32),
        ("AccMask", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
        ("Filter", ctypes.c_ubyte),
        ("Timing0", ctypes.c_ubyte),
        ("Timing1", ctypes.c_ubyte),
        ("Mode", ctypes.c_ubyte),
    ]


class VCI_CAN_OBJ(ctypes.Structure):
    _fields_ = [
        ("ID", ctypes.c_uint32),
        ("TimeStamp", ctypes.c_uint32),
        ("TimeFlag", ctypes.c_ubyte),
        ("SendType", ctypes.c_ubyte),
        ("RemoteFlag", ctypes.c_ubyte),
        ("ExternFlag", ctypes.c_ubyte),
        ("DataLen", ctypes.c_ubyte),
        ("Data", ctypes.c_ubyte * 8),
        ("Reserved", ctypes.c_ubyte * 3),
    ]


class VCI_BOARD_INFO(ctypes.Structure):
    _fields_ = [
        ("hw_Version", ctypes.c_uint16),
        ("fw_Version", ctypes.c_uint16),
        ("dr_Version", ctypes.c_uint16),
        ("in_Version", ctypes.c_uint16),
        ("irq_Num", ctypes.c_uint16),
        ("can_Num", ctypes.c_ubyte),
        ("str_Serial_Num", ctypes.c_char * 20),
        ("str_hw_Type", ctypes.c_char * 40),
        ("Reserved", ctypes.c_uint16 * 4),
    ]


assert ctypes.sizeof(VCI_CAN_OBJ) == 24, "VCI_CAN_OBJ 结构体大小异常"


# --------------------------------------------------------------------------- #
# CAN 管理器
# --------------------------------------------------------------------------- #
class CanManager:
    def __init__(self) -> None:
        self.dll = None
        self.dll_path: str | None = None
        self.dll_error: str | None = None
        self.sim = False
        self.sim_reason: str | None = None

        # (dev_type, dev_index) -> {"channels": {ch: info}, "threads": {...}, "stops": {...}}
        self.devices: dict[tuple[int, int], dict] = {}
        self.rx_queue: queue.Queue = queue.Queue(maxsize=50000)
        self.tx_lock = threading.Lock()
        self.rx_total = 0
        self.tx_total = 0
        self.dropped = 0

    # ---------------- DLL ----------------
    def load_dll(self, explicit_path: str | None = None, force_sim: bool = False) -> bool:
        self.dll = None
        self.dll_path = None
        self.dll_error = None
        self.sim = False
        self.sim_reason = None

        if force_sim:
            self.sim = True
            self.sim_reason = "已通过 --sim 启动模拟模式"
            return False

        candidates = [
            explicit_path,
            os.environ.get("CAN_DLL_PATH"),
            os.path.join(BASE_DIR, "ControlCAN.dll"),
            os.path.join(BASE_DIR, "driver", "ControlCAN.dll"),
            r"C:\Windows\SysWOW64\ControlCAN.dll",
            r"C:\Windows\System32\ControlCAN.dll",
        ]
        errors = []
        for path in candidates:
            if not path or not os.path.isfile(path):
                continue
            try:
                dll = ctypes.WinDLL(path)
                self._bind(dll)
                self.dll = dll
                self.dll_path = path
                return True
            except OSError as exc:
                errors.append(f"{path}: {exc}")
                if getattr(exc, "winerror", None) == 193:
                    self.dll_error = (
                        f"ControlCAN.dll 与当前 Python 位数不匹配（{path}）。"
                        "官方 DLL 是 32 位，请用 32 位 Python 运行本服务。"
                    )
                    break
                self.dll_error = f"加载 {path} 失败: {exc}"
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{path}: {exc}")

        if not self.dll_error:
            if errors:
                self.dll_error = errors[-1]
            else:
                self.dll_error = (
                    "未找到 ControlCAN.dll，请将厂商 DLL 放到 server.py 同目录，"
                    "或用 --dll 指定路径。"
                )
        self.sim = True
        self.sim_reason = "未加载 ControlCAN.dll，当前为模拟模式"
        return False

    @staticmethod
    def _bind(dll) -> None:
        u = ctypes.c_uint32
        dll.VCI_OpenDevice.argtypes = [u, u, u]
        dll.VCI_OpenDevice.restype = u
        dll.VCI_CloseDevice.argtypes = [u, u, u]
        dll.VCI_CloseDevice.restype = u
        dll.VCI_InitCAN.argtypes = [u, u, u, ctypes.POINTER(VCI_INIT_CONFIG)]
        dll.VCI_InitCAN.restype = u
        dll.VCI_StartCAN.argtypes = [u, u, u]
        dll.VCI_StartCAN.restype = u
        dll.VCI_ResetCAN.argtypes = [u, u, u]
        dll.VCI_ResetCAN.restype = u
        dll.VCI_ClearBuffer.argtypes = [u, u, u]
        dll.VCI_ClearBuffer.restype = u
        dll.VCI_Receive.argtypes = [
            u, u, u, ctypes.POINTER(VCI_CAN_OBJ), u, ctypes.c_int
        ]
        dll.VCI_Receive.restype = ctypes.c_int
        dll.VCI_Transmit.argtypes = [
            u, u, u, ctypes.POINTER(VCI_CAN_OBJ), u
        ]
        dll.VCI_Transmit.restype = u
        dll.VCI_ReadBoardInfo.argtypes = [u, u, ctypes.POINTER(VCI_BOARD_INFO)]
        dll.VCI_ReadBoardInfo.restype = u

    # ---------------- 通道 ----------------
    def open_channel(self, dev_type: int, dev_index: int, channel: int, baud: int) -> None:
        key = (dev_type, dev_index)
        if key in self.devices and channel in self.devices[key]["channels"]:
            raise RuntimeError(f"通道 {channel} 已打开，请先关闭")
        if baud not in BAUD_TIMING and not self.sim:
            raise RuntimeError(f"不支持的波特率: {baud}")

        if self.sim:
            dev = self.devices.setdefault(
                key, {"channels": {}, "threads": {}, "stops": {}}
            )
            dev["channels"][channel] = {"baud": baud, "sim": True}
            stop = threading.Event()
            th = threading.Thread(
                target=self._sim_loop, args=(channel, stop), daemon=True
            )
            dev["stops"][channel] = stop
            dev["threads"][channel] = th
            th.start()
            return

        if self.dll is None:
            raise RuntimeError(self.dll_error or "ControlCAN.dll 未加载")

        dev = self.devices.get(key)
        if dev is None:
            ret = self.dll.VCI_OpenDevice(dev_type, dev_index, 0)
            if ret != 1:
                raise RuntimeError(
                    f"VCI_OpenDevice 失败 (ret={ret})，请检查设备是否插入、"
                    "驱动是否安装或被其他程序占用"
                )
            dev = {"channels": {}, "threads": {}, "stops": {}}
            self.devices[key] = dev

        timing0, timing1 = BAUD_TIMING[baud]
        cfg = VCI_INIT_CONFIG()
        cfg.AccCode = 0x00000000
        cfg.AccMask = 0xFFFFFFFF
        cfg.Reserved = 0
        cfg.Filter = 1          # 单滤波，屏蔽位全 1 → 接收所有帧
        cfg.Timing0 = timing0
        cfg.Timing1 = timing1
        cfg.Mode = 0            # 正常模式

        ret = self.dll.VCI_InitCAN(dev_type, dev_index, channel, ctypes.byref(cfg))
        if ret != 1:
            raise RuntimeError(f"VCI_InitCAN 失败 (ret={ret})，请检查波特率配置")
        ret = self.dll.VCI_StartCAN(dev_type, dev_index, channel)
        if ret != 1:
            raise RuntimeError(f"VCI_StartCAN 失败 (ret={ret})")

        stop = threading.Event()
        th = threading.Thread(
            target=self._rx_loop,
            args=(dev_type, dev_index, channel, stop),
            daemon=True,
        )
        dev["channels"][channel] = {
            "baud": baud,
            "timing": f"0x{timing0:02X} / 0x{timing1:02X}",
        }
        dev["stops"][channel] = stop
        dev["threads"][channel] = th
        th.start()

    def close_channel(self, dev_type: int, dev_index: int, channel: int) -> None:
        key = (dev_type, dev_index)
        dev = self.devices.get(key)
        if not dev or channel not in dev["channels"]:
            return
        stop = dev["stops"].pop(channel, None)
        th = dev["threads"].pop(channel, None)
        dev["channels"].pop(channel, None)
        if stop:
            stop.set()
        if th:
            th.join(timeout=1.5)
        still_alive = bool(th and th.is_alive())

        if self.dll is not None and not self.sim and not still_alive:
            with self.tx_lock:
                try:
                    self.dll.VCI_ResetCAN(dev_type, dev_index, channel)
                except Exception:  # noqa: BLE001
                    pass

        if not dev["channels"] and not still_alive:
            if self.dll is not None and not self.sim:
                with self.tx_lock:
                    try:
                        self.dll.VCI_CloseDevice(dev_type, dev_index, 0)
                    except Exception:  # noqa: BLE001
                        pass
            self.devices.pop(key, None)

    # ---------------- 收发 ----------------
    def _rx_loop(self, dev_type: int, dev_index: int, channel: int,
                 stop: threading.Event) -> None:
        buf = (VCI_CAN_OBJ * 64)()
        while not stop.is_set():
            try:
                n = self.dll.VCI_Receive(
                    dev_type, dev_index, channel, buf, 64, 1
                )
            except Exception:  # noqa: BLE001
                break
            if n > 0:
                for i in range(n):
                    obj = buf[i]
                    data = [obj.Data[j] for j in range(min(obj.DataLen, 8))]
                    self._push({
                        "t": time.time(),
                        "ch": channel,
                        "dir": "rx",
                        "id": int(obj.ID),
                        "ext": bool(obj.ExternFlag),
                        "rtr": bool(obj.RemoteFlag),
                        "dlc": int(obj.DataLen),
                        "data": data,
                        "dev_ts": int(obj.TimeStamp),
                    })
            else:
                time.sleep(0.002)

    def _sim_loop(self, channel: int, stop: threading.Event) -> None:
        rng = random.Random(20260101 + channel)
        pool = [0x101, 0x120, 0x2A0, 0x3C8, 0x18FEF100]
        while not stop.is_set():
            can_id = rng.choice(pool)
            ext = can_id > 0x7FF
            dlc = rng.choice([8, 8, 8, 4, 2])
            self._push({
                "t": time.time(),
                "ch": channel,
                "dir": "rx",
                "id": can_id,
                "ext": ext,
                "rtr": False,
                "dlc": dlc,
                "data": [rng.randrange(256) for _ in range(dlc)],
                "dev_ts": int(time.time() * 1000) & 0xFFFFFFFF,
            })
            stop.wait(rng.uniform(0.06, 0.25))

    def _push(self, frame: dict) -> None:
        if frame["dir"] == "rx":
            self.rx_total += 1
        else:
            self.tx_total += 1
        try:
            self.rx_queue.put_nowait(frame)
        except queue.Full:
            self.dropped += 1

    def transmit(self, channel: int, can_id: int, ext: bool, rtr: bool,
                 data: list[int]) -> None:
        dev = None
        for dev_obj in self.devices.values():
            if channel in dev_obj["channels"]:
                dev = dev_obj
                break
        if dev is None:
            raise RuntimeError(f"通道 {channel} 尚未打开")

        data = [b & 0xFF for b in data][:8]
        dlc = 0 if rtr else len(data)

        if self.sim:
            self._push({
                "t": time.time(),
                "ch": channel,
                "dir": "tx",
                "id": can_id,
                "ext": ext,
                "rtr": rtr,
                "dlc": dlc,
                "data": data,
                "dev_ts": 0,
            })
            return

        obj = VCI_CAN_OBJ()
        obj.ID = can_id
        obj.SendType = 0
        obj.RemoteFlag = 1 if rtr else 0
        obj.ExternFlag = 1 if ext else 0
        obj.DataLen = dlc
        for i, b in enumerate(data):
            obj.Data[i] = b

        key = next(k for k, v in self.devices.items() if dev is v)
        with self.tx_lock:
            ret = self.dll.VCI_Transmit(key[0], key[1], channel, ctypes.byref(obj), 1)
        if ret != 1:
            raise RuntimeError(f"VCI_Transmit 失败 (ret={ret})，请检查通道状态")

        self._push({
            "t": time.time(),
            "ch": channel,
            "dir": "tx",
            "id": can_id,
            "ext": ext,
            "rtr": rtr,
            "dlc": dlc,
            "data": data,
            "dev_ts": 0,
        })

    def clear_buffer(self, channel: int) -> None:
        key = next(
            (k for k, v in self.devices.items() if channel in v["channels"]), None
        )
        if key and self.dll is not None and not self.sim:
            with self.tx_lock:
                self.dll.VCI_ClearBuffer(key[0], key[1], channel)

    def board_info(self) -> list[dict]:
        info = []
        if self.dll is None or self.sim:
            return info
        for (dev_type, dev_index) in list(self.devices.keys()):
            board = VCI_BOARD_INFO()
            if self.dll.VCI_ReadBoardInfo(dev_type, dev_index, ctypes.byref(board)) == 1:
                info.append({
                    "device_type": DEVICE_TYPES.get(dev_type, str(dev_type)),
                    "device_index": dev_index,
                    "hw_version": f"{board.hw_Version >> 8:X}.{board.hw_Version & 0xFF:X}",
                    "fw_version": f"{board.fw_Version >> 8:X}.{board.fw_Version & 0xFF:X}",
                    "dr_version": f"{board.dr_Version >> 8:X}.{board.dr_Version & 0xFF:X}",
                    "in_version": f"{board.in_Version >> 8:X}.{board.in_Version & 0xFF:X}",
                    "can_num": board.can_Num,
                    "serial": board.str_Serial_Num.decode("gbk", "ignore").strip("\x00 "),
                    "hw_type": board.str_hw_Type.decode("gbk", "ignore").strip("\x00 "),
                })
        return info

    def is_ready(self) -> bool:
        return self.dll is not None

    def shutdown(self) -> None:
        for (dev_type, dev_index), dev in list(self.devices.items()):
            for ch in list(dev["channels"].keys()):
                self.close_channel(dev_type, dev_index, ch)

    def close_all(self) -> None:
        """关闭所有通道并释放设备（服务进程继续运行）。"""
        self.shutdown()

    def status(self) -> dict:
        devices = []
        for (dev_type, dev_index), dev in self.devices.items():
            devices.append({
                "type": dev_type,
                "type_name": DEVICE_TYPES.get(dev_type, str(dev_type)),
                "index": dev_index,
                "channels": [
                    {
                        "channel": ch,
                        "baud": info.get("baud"),
                        "timing": info.get("timing"),
                    }
                    for ch, info in sorted(dev["channels"].items())
                ],
            })
        return {
            "dll": {
                "loaded": self.is_ready(),
                "path": self.dll_path,
                "error": self.dll_error,
                "sim": self.sim,
                "sim_reason": self.sim_reason,
                "bridge": False,
                "bits": 64 if sys.maxsize > 2**32 else 32,
            },
            "devices": devices,
            "stats": {
                "rx": self.rx_total,
                "tx": self.tx_total,
                "dropped": self.dropped,
            },
            "open_channels": sorted(
                {ch for d in self.devices.values() for ch in d["channels"]}
            ),
        }


# --------------------------------------------------------------------------- #
# 32 位桥接（64 位 Python 无法加载 32 位 ControlCAN.dll 时使用）
# --------------------------------------------------------------------------- #
OPEN_STEP_ERRORS = {
    1: "VCI_OpenDevice 失败：设备未连接、驱动未安装，或被 USB_CAN_Tool 等程序占用",
    2: "VCI_InitCAN 失败：请检查波特率配置",
    3: "VCI_StartCAN 失败",
}


class BridgeManager:
    """由内置的 32 位 Python（py32\\python.exe）加载 ControlCAN.dll，通过管道收发。"""

    def __init__(self) -> None:
        self.rx_queue: queue.Queue = queue.Queue(maxsize=50000)
        self.events: queue.Queue = queue.Queue(maxsize=2000)
        self.devices: dict[tuple[int, int], dict] = {}
        self.sim = False
        self.loaded = False
        self.dll_path: str | None = None
        self.dll_error: str | None = None
        self.sim_reason = None
        self.rx_total = 0
        self.tx_total = 0
        self.dropped = 0
        self.proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._err_reader: threading.Thread | None = None
        self._stderr: deque[str] = deque(maxlen=60)
        self._stopping = False
        self._stdin_lock = threading.Lock()
        self._pending: dict[int, dict] = {}
        self._pending_lock = threading.Lock()
        self._seq = 0
        self._ready = threading.Event()
        self._channel_dev: dict[int, tuple[int, int]] = {}

    # ---------------- 生命周期 ----------------
    def load_dll(self, explicit_path: str | None = None, force_sim: bool = False) -> bool:
        self.stop()
        self.dll_error = None
        self.sim = False

        if force_sim:
            self.dll_error = "已通过 --sim 启动模拟模式"
            return False

        candidates = [
            explicit_path,
            os.environ.get("CAN_DLL_PATH"),
            os.path.join(BASE_DIR, "ControlCAN.dll"),
            os.path.join(BASE_DIR, "driver", "ControlCAN.dll"),
        ]
        dll = next((p for p in candidates if p and os.path.isfile(p)), None)
        if dll is None:
            self.dll_error = "未找到 ControlCAN.dll，请放到 server.py 同目录或用 --dll 指定"
            return False
        if not os.path.isfile(PY32_PATH) or not os.path.isfile(BRIDGE_SCRIPT):
            self.dll_error = (
                "缺少 32 位桥接运行环境：请确认 py32\\python.exe 与 bridge32.py 存在"
            )
            return False

        self.dll_path = dll
        cmd = [PY32_PATH, "-u", BRIDGE_SCRIPT, "--dll", dll]
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=os.path.dirname(dll) or BASE_DIR,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as exc:  # noqa: BLE001
            self.dll_error = f"启动 32 位桥接进程失败: {exc}"
            self.proc = None
            return False

        self._stopping = False
        self._ready.clear()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._err_reader = threading.Thread(target=self._stderr_loop, daemon=True)
        self._err_reader.start()

        if not self._ready.wait(timeout=90):
            tail = self._stderr_tail()
            self.dll_error = "32 位桥接进程启动超时"
            if tail:
                self.dll_error += f": {tail}"
            self.stop()
            return False

        self.loaded = True
        return True

    def stop(self) -> None:
        self._stopping = True
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if self._reader is not None:
            self._reader.join(timeout=2)
            self._reader = None
        self._err_reader = None
        self.loaded = False
        self.devices.clear()
        self._channel_dev.clear()
        with self._pending_lock:
            for fut in self._pending.values():
                fut["event"].set()
            self._pending.clear()

    def shutdown(self) -> None:
        self.stop()

    def close_all(self) -> None:
        """关闭所有通道，桥接进程会随之释放设备（进程本身保留）。"""
        for (dev_type, dev_index), dev in list(self.devices.items()):
            for ch in list(dev["channels"].keys()):
                self.close_channel(dev_type, dev_index, ch)

    def is_ready(self) -> bool:
        return self.loaded

    # ---------------- 桥接 IO ----------------
    def _stderr_loop(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                line = line.strip()
                if line:
                    self._stderr.append(line)
        except Exception:  # noqa: BLE001
            pass

    def _stderr_tail(self) -> str:
        lines = [ln for ln in self._stderr if ln][-3:]
        return " | ".join(lines)

    def _read_loop(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                self._handle_event(msg)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.loaded = False
            if not self._stopping:
                tail = self._stderr_tail()
                self.events.put({
                    "level": "error",
                    "msg": "32 位桥接进程已退出" + (f"：{tail}" if tail else ""),
                })

    def _handle_event(self, msg: dict) -> None:
        ev = msg.get("ev")
        if ev in ("frame", "tx"):
            data = msg.get("data") or []
            self._push({
                "t": msg.get("t", time.time() * 1000) / 1000.0,
                "ch": msg.get("ch", 0),
                "dir": "rx" if ev == "frame" else "tx",
                "id": msg.get("id", 0),
                "ext": bool(msg.get("ext")),
                "rtr": bool(msg.get("rtr")),
                "dlc": msg.get("dlc", len(data)),
                "data": data,
                "dev_ts": msg.get("dev_ts", 0),
            })
        elif ev == "ready":
            self._ready.set()
        elif ev in ("ack", "board"):
            seq = msg.get("seq")
            with self._pending_lock:
                fut = self._pending.pop(seq, None)
            if fut is not None:
                fut["result"] = msg
                fut["event"].set()
        elif ev == "err":
            self.events.put({"level": "error", "msg": msg.get("msg", "桥接错误")})
        elif ev == "fatal":
            self.dll_error = msg.get("msg")

    def _push(self, frame: dict) -> None:
        if frame["dir"] == "rx":
            self.rx_total += 1
        else:
            self.tx_total += 1
        try:
            self.rx_queue.put_nowait(frame)
        except queue.Full:
            self.dropped += 1

    def _send(self, obj: dict) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError(self.dll_error or "32 位桥接进程未运行")
        line = json.dumps(obj, ensure_ascii=True)
        with self._stdin_lock:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()

    def _request(self, obj: dict, timeout: float = 8.0) -> dict:
        with self._pending_lock:
            self._seq += 1
            seq = self._seq
            fut = {"event": threading.Event(), "result": None}
            self._pending[seq] = fut
        obj["seq"] = seq
        try:
            self._send(obj)
        except Exception:  # noqa: BLE001
            with self._pending_lock:
                self._pending.pop(seq, None)
            raise
        if not fut["event"].wait(timeout):
            with self._pending_lock:
                self._pending.pop(seq, None)
            raise RuntimeError("32 位桥接进程无响应")
        return fut["result"] or {}

    # ---------------- 对外接口（与 CanManager 一致） ----------------
    def open_channel(self, dev_type: int, dev_index: int, channel: int, baud: int) -> None:
        if not self.loaded:
            raise RuntimeError(self.dll_error or "32 位桥接未就绪")
        if baud not in BAUD_TIMING:
            raise RuntimeError(f"不支持的波特率: {baud}")
        timing0, timing1 = BAUD_TIMING[baud]
        res = self._request({
            "cmd": "open",
            "devType": dev_type,
            "devIndex": dev_index,
            "ch": channel,
            "t0": timing0,
            "t1": timing1,
        }, timeout=10)
        code = int(res.get("ok", -1))
        if code != 0:
            raise RuntimeError(OPEN_STEP_ERRORS.get(code, f"打开失败 (code={code})"))

        dev = self.devices.setdefault(
            (dev_type, dev_index), {"channels": {}, "threads": {}, "stops": {}}
        )
        dev["channels"][channel] = {
            "baud": baud,
            "timing": f"0x{timing0:02X} / 0x{timing1:02X}",
        }
        self._channel_dev[channel] = (dev_type, dev_index)

    def close_channel(self, dev_type: int, dev_index: int, channel: int) -> None:
        dev = self.devices.get((dev_type, dev_index))
        if dev is None or channel not in dev["channels"]:
            return
        try:
            self._send({
                "cmd": "close",
                "devType": dev_type,
                "devIndex": dev_index,
                "ch": channel,
            })
        except Exception:  # noqa: BLE001
            pass
        dev["channels"].pop(channel, None)
        self._channel_dev.pop(channel, None)
        if not dev["channels"]:
            self.devices.pop((dev_type, dev_index), None)

    def transmit(self, channel: int, can_id: int, ext: bool, rtr: bool,
                 data: list[int]) -> None:
        if channel not in self._channel_dev:
            raise RuntimeError(f"通道 {channel} 尚未打开")
        dev_type, dev_index = self._channel_dev[channel]
        data = [b & 0xFF for b in data][:8]
        self._send({
            "cmd": "send",
            "devType": dev_type,
            "devIndex": dev_index,
            "ch": channel,
            "id": can_id,
            "ext": 1 if ext else 0,
            "rtr": 1 if rtr else 0,
            "data": [] if rtr else data,
        })

    def clear_buffer(self, channel: int) -> None:
        pair = self._channel_dev.get(channel)
        if pair is None:
            return
        try:
            self._send({
                "cmd": "clear",
                "devType": pair[0],
                "devIndex": pair[1],
                "ch": channel,
            })
        except Exception:  # noqa: BLE001
            pass

    def board_info(self) -> list[dict]:
        out: list[dict] = []
        if not self.loaded:
            return out
        for (dev_type, dev_index) in list(self.devices.keys()):
            try:
                res = self._request({
                    "cmd": "board", "devType": dev_type, "devIndex": dev_index,
                }, timeout=5)
            except Exception:  # noqa: BLE001
                continue
            if res.get("ok") != 1:
                continue
            hw = res.get("hw", 0)
            fw = res.get("fw", 0)
            dr = res.get("dr", 0)
            iv = res.get("in", 0)
            out.append({
                "device_type": DEVICE_TYPES.get(dev_type, str(dev_type)),
                "device_index": dev_index,
                "hw_version": f"{hw >> 8:X}.{hw & 0xFF:X}",
                "fw_version": f"{fw >> 8:X}.{fw & 0xFF:X}",
                "dr_version": f"{dr >> 8:X}.{dr & 0xFF:X}",
                "in_version": f"{iv >> 8:X}.{iv & 0xFF:X}",
                "can_num": res.get("can_num", 0),
                "serial": res.get("serial", ""),
                "hw_type": res.get("hw_type", ""),
            })
        return out

    def status(self) -> dict:
        devices = []
        for (dev_type, dev_index), dev in self.devices.items():
            devices.append({
                "type": dev_type,
                "type_name": DEVICE_TYPES.get(dev_type, str(dev_type)),
                "index": dev_index,
                "channels": [
                    {
                        "channel": ch,
                        "baud": info.get("baud"),
                        "timing": info.get("timing"),
                    }
                    for ch, info in sorted(dev["channels"].items())
                ],
            })
        return {
            "dll": {
                "loaded": self.loaded,
                "path": self.dll_path,
                "error": self.dll_error,
                "sim": False,
                "sim_reason": None,
                "bridge": True,
                "bits": 32,
                "stderr": self._stderr_tail() or None,
            },
            "devices": devices,
            "stats": {
                "rx": self.rx_total,
                "tx": self.tx_total,
                "dropped": self.dropped,
            },
            "open_channels": sorted(self._channel_dev.keys()),
        }


# --------------------------------------------------------------------------- #
# WebSocket 广播
# --------------------------------------------------------------------------- #
class Hub:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()

    async def broadcast(self, message: dict) -> None:
        if not self.clients:
            return
        payload = json.dumps(message, ensure_ascii=False, default=str)
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_text(payload)
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)


manager = CanManager()
hub = Hub()
cycles: dict[str, dict] = {}
STARTUP_ARGS = {"dll": None, "sim": False}


def build_manager(dll_path: str | None = None, force_sim: bool = False,
                  previous=None):
    """优先直接加载 DLL；位数不匹配时自动改用 32 位桥接进程；否则退回模拟模式。"""
    if previous is not None:
        try:
            previous.shutdown()
        except Exception:  # noqa: BLE001
            pass

    if force_sim:
        sim = CanManager()
        sim.load_dll(None, True)
        return sim

    direct = CanManager()
    if direct.load_dll(dll_path, False):
        return direct

    err = direct.dll_error or ""
    if "WinError 193" in err or "位数不匹配" in err:
        bridge = BridgeManager()
        if bridge.load_dll(dll_path, False):
            return bridge
        direct.dll_error = bridge.dll_error or err
        direct.sim_reason = "DLL 与 Python 位数不匹配，且 32 位桥接启动失败"
    return direct


# --------------------------------------------------------------------------- #
# 请求模型
# --------------------------------------------------------------------------- #
class OpenReq(BaseModel):
    device_type: int = 4
    device_index: int = 0
    channel: int = 0
    baud: int = 500000


class SendReq(BaseModel):
    channel: int = 0
    can_id: int = Field(ge=0)
    ext: bool = False
    rtr: bool = False
    data: list[int] = Field(default_factory=list)


class CycleReq(SendReq):
    interval_ms: int = Field(default=100, ge=10, le=60000)


class ReloadReq(BaseModel):
    path: str | None = None


# --------------------------------------------------------------------------- #
# 后台任务
# --------------------------------------------------------------------------- #
async def _pump_frames() -> None:
    buf: list[dict] = []
    while True:
        events = getattr(manager, "events", None)
        if events is not None:
            while True:
                try:
                    ev = events.get_nowait()
                except queue.Empty:
                    break
                await hub.broadcast({
                    "type": "log",
                    "level": ev.get("level", "error"),
                    "msg": ev.get("msg", ""),
                })
        try:
            while len(buf) < 400:
                buf.append(manager.rx_queue.get_nowait())
        except queue.Empty:
            pass
        if buf:
            await hub.broadcast({"type": "frames", "frames": buf})
            buf = []
            continue
        await asyncio.sleep(0.03)


def _cycle_payload() -> list[dict]:
    return [
        {
            "id": cid,
            "channel": c["channel"],
            "can_id": c["can_id"],
            "ext": c["ext"],
            "rtr": c["rtr"],
            "data": c["data"],
            "interval_ms": c["interval_ms"],
            "sent": c["sent"],
        }
        for cid, c in cycles.items()
    ]


async def _cycle_loop(cid: str) -> None:
    info = cycles[cid]
    try:
        while True:
            try:
                manager.transmit(
                    info["channel"], info["can_id"], info["ext"],
                    info["rtr"], info["data"],
                )
                info["sent"] += 1
            except Exception as exc:  # noqa: BLE001
                await hub.broadcast({"type": "log", "level": "error",
                                     "msg": f"周期发送中断: {exc}"})
                break
            cycles[cid]["sent"] = info["sent"]
            await asyncio.sleep(info["interval_ms"] / 1000)
    except asyncio.CancelledError:
        raise
    finally:
        cycles.pop(cid, None)
        await hub.broadcast({"type": "cycles", "cycles": _cycle_payload()})


@asynccontextmanager
async def lifespan(_: FastAPI):
    global manager
    manager = build_manager(STARTUP_ARGS["dll"], STARTUP_ARGS["sim"], previous=manager)
    pump = asyncio.create_task(_pump_frames())
    yield
    pump.cancel()
    for cid in list(cycles.keys()):
        task = cycles[cid].get("task")
        if task:
            task.cancel()
    manager.shutdown()


app = FastAPI(title="CANalyst-II Web", lifespan=lifespan)


# --------------------------------------------------------------------------- #
# HTTP API
# --------------------------------------------------------------------------- #
@app.get("/")
async def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/config")
async def get_config():
    return {
        "device_types": [{"value": k, "label": v} for k, v in DEVICE_TYPES.items()],
        "baudrates": [
            {"value": k, "label": f"{k // 1000} kbps" if k < 1000000 else "1 Mbps"}
            for k in sorted(BAUD_TIMING.keys(), reverse=True)
        ],
    }


@app.get("/api/status")
async def get_status():
    return manager.status()


@app.post("/api/dll/reload")
async def reload_dll(req: ReloadReq):
    global manager
    manager = build_manager(req.path, False, previous=manager)
    status = manager.status()
    await hub.broadcast({"type": "status", "status": status})
    return {"ok": manager.is_ready(), "status": status}


@app.post("/api/open")
async def open_channel(req: OpenReq):
    try:
        manager.open_channel(req.device_type, req.device_index, req.channel, req.baud)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    status = manager.status()
    await hub.broadcast({"type": "status", "status": status})
    return {"ok": True, "status": status}


@app.post("/api/close")
async def close_channel(req: OpenReq):
    try:
        manager.close_channel(req.device_type, req.device_index, req.channel)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    for cid in [cid for cid, c in cycles.items() if c["channel"] == req.channel]:
        task = cycles[cid].get("task")
        if task:
            task.cancel()
    status = manager.status()
    await hub.broadcast({"type": "status", "status": status})
    await hub.broadcast({"type": "cycles", "cycles": _cycle_payload()})
    return {"ok": True, "status": status}


@app.post("/api/device/close")
async def close_device():
    """关闭所有通道并释放 CAN 盒，服务本身继续运行。"""
    manager.close_all()
    for cid, c in list(cycles.items()):
        task = c.get("task")
        if task:
            task.cancel()
    cycles.clear()
    status = manager.status()
    await hub.broadcast({"type": "status", "status": status})
    await hub.broadcast({"type": "cycles", "cycles": _cycle_payload()})
    return {"ok": True, "status": status}


@app.post("/api/send")
async def send_frame(req: SendReq):
    if not req.ext and req.can_id > 0x7FF:
        return JSONResponse(
            {"ok": False, "error": "标准帧 ID 范围 0x000~0x7FF"}, status_code=400
        )
    if req.ext and req.can_id > 0x1FFFFFFF:
        return JSONResponse(
            {"ok": False, "error": "扩展帧 ID 范围 0x00000000~0x1FFFFFFF"},
            status_code=400,
        )
    try:
        manager.transmit(req.channel, req.can_id, req.ext, req.rtr, req.data)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True}


@app.post("/api/cyclic")
async def start_cyclic(req: CycleReq):
    cid = uuid.uuid4().hex[:8]
    cycles[cid] = {
        "channel": req.channel,
        "can_id": req.can_id,
        "ext": req.ext,
        "rtr": req.rtr,
        "data": req.data,
        "interval_ms": req.interval_ms,
        "sent": 0,
    }
    cycles[cid]["task"] = asyncio.create_task(_cycle_loop(cid))
    await hub.broadcast({"type": "cycles", "cycles": _cycle_payload()})
    return {"ok": True, "id": cid, "cycles": _cycle_payload()}


@app.delete("/api/cyclic/{cid}")
async def stop_cyclic(cid: str):
    info = cycles.get(cid)
    if not info:
        return JSONResponse({"ok": False, "error": "任务不存在"}, status_code=404)
    task = info.get("task")
    if task:
        task.cancel()
    cycles.pop(cid, None)
    await hub.broadcast({"type": "cycles", "cycles": _cycle_payload()})
    return {"ok": True, "cycles": _cycle_payload()}


@app.post("/api/buffer/clear")
async def clear_buffer(req: OpenReq):
    manager.clear_buffer(req.channel)
    return {"ok": True}


@app.get("/api/board")
async def read_board():
    return {"boards": manager.board_info()}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    hub.clients.add(ws)
    try:
        await ws.send_text(json.dumps(
            {"type": "status", "status": manager.status()}, ensure_ascii=False
        ))
        await ws.send_text(json.dumps(
            {"type": "cycles", "cycles": _cycle_payload()}, ensure_ascii=False
        ))
        while True:
            await ws.receive_text()   # 心跳，忽略内容
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        hub.clients.discard(ws)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def main() -> None:
    parser = argparse.ArgumentParser(description="CANalyst-II Web 收发服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--dll", default=None, help="ControlCAN.dll 路径")
    parser.add_argument("--sim", action="store_true", help="强制模拟模式")
    args = parser.parse_args()

    STARTUP_ARGS["dll"] = args.dll
    STARTUP_ARGS["sim"] = args.sim

    import uvicorn

    print(f"CANalyst-II Web 服务: http://{args.host}:{args.port}")
    print("关闭服务请按 Ctrl+C")
    if sys.maxsize > 2**32:
        print("提示：当前为 64 位 Python。若厂商 ControlCAN.dll 为 32 位，"
              "将自动通过内置 py32 桥接进程加载。")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
