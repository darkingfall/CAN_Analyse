# -*- coding: utf-8 -*-
"""32 位桥接进程：加载 32 位 ControlCAN.dll，通过 stdin/stdout 的 JSON 行与主服务通信。

由 server.py 用内置的 py32\\python.exe 启动，无需安装。
用法: py32\\python.exe -u bridge32.py --dll C:\\path\\ControlCAN.dll
"""
from __future__ import annotations

import argparse
import ctypes
import json
import sys
import threading
import time

OUT_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()

OPEN_DEVICES: set[tuple[int, int]] = set()
OPEN_CHANNELS: set[tuple[int, int, int]] = set()
READERS: dict[tuple[int, int, int], threading.Thread] = {}
STOPPED: set[tuple[int, int, int]] = set()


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


def emit(obj: dict) -> None:
    line = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
    with OUT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def emit_err(msg: str) -> None:
    emit({"ev": "err", "msg": msg})


def emit_ack(seq, op: str, ok: int, msg: str = "") -> None:
    emit({"ev": "ack", "seq": seq, "op": op, "ok": ok, "msg": msg})


def bind(dll) -> None:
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
    dll.VCI_Receive.argtypes = [u, u, u, ctypes.POINTER(VCI_CAN_OBJ), u, ctypes.c_int]
    dll.VCI_Receive.restype = ctypes.c_int
    dll.VCI_Transmit.argtypes = [u, u, u, ctypes.POINTER(VCI_CAN_OBJ), u]
    dll.VCI_Transmit.restype = u
    dll.VCI_ReadBoardInfo.argtypes = [u, u, ctypes.POINTER(VCI_BOARD_INFO)]
    dll.VCI_ReadBoardInfo.restype = u


def read_loop(dll, dev_type: int, dev_index: int, ch: int) -> None:
    key = (dev_type, dev_index, ch)
    buf = (VCI_CAN_OBJ * 64)()
    while True:
        with STATE_LOCK:
            if key in STOPPED:
                break
        n = dll.VCI_Receive(dev_type, dev_index, ch, buf, 64, 1)
        if n > 0:
            now = int(time.time() * 1000)
            for i in range(n):
                obj = buf[i]
                dlc = min(int(obj.DataLen), 8)
                emit({
                    "ev": "frame",
                    "t": now,
                    "ch": ch,
                    "id": int(obj.ID),
                    "ext": 1 if obj.ExternFlag else 0,
                    "rtr": 1 if obj.RemoteFlag else 0,
                    "dlc": dlc,
                    "dev_ts": int(obj.TimeStamp),
                    "data": [int(obj.Data[j]) for j in range(dlc)],
                })
        elif n < 0:
            time.sleep(0.02)
    with STATE_LOCK:
        if READERS.get(key) is threading.current_thread():
            READERS.pop(key, None)


def do_open(dll, cmd: dict) -> int:
    dev_type = int(cmd["devType"])
    dev_index = int(cmd["devIndex"])
    ch = int(cmd["ch"])
    t0 = int(cmd["t0"]) & 0xFF
    t1 = int(cmd["t1"]) & 0xFF

    # 与官方 USB-CAN Tool 一致：设备只打开一次，通道关闭时只 ResetCAN，
    # 不 CloseDevice，否则再次打开会因 USB 设备尚未释放而失败。
    if (dev_type, dev_index) not in OPEN_DEVICES:
        opened = False
        for _ in range(10):
            if dll.VCI_OpenDevice(dev_type, dev_index, 0) == 1:
                opened = True
                break
            time.sleep(0.2)
        if not opened:
            return 1
        OPEN_DEVICES.add((dev_type, dev_index))

    cfg = VCI_INIT_CONFIG()
    cfg.AccCode = 0
    cfg.AccMask = 0xFFFFFFFF
    cfg.Reserved = 0
    cfg.Filter = 1
    cfg.Timing0 = t0
    cfg.Timing1 = t1
    cfg.Mode = 0

    if dll.VCI_InitCAN(dev_type, dev_index, ch, ctypes.byref(cfg)) != 1:
        return 2
    if dll.VCI_StartCAN(dev_type, dev_index, ch) != 1:
        return 3

    key = (dev_type, dev_index, ch)
    with STATE_LOCK:
        OPEN_CHANNELS.add(key)
        STOPPED.discard(key)
        if key not in READERS:
            th = threading.Thread(target=read_loop, args=(dll, dev_type, dev_index, ch),
                                  daemon=True)
            th.start()
            READERS[key] = th
    return 0


def do_close(dll, cmd: dict) -> None:
    dev_type = int(cmd["devType"])
    dev_index = int(cmd["devIndex"])
    ch = int(cmd["ch"])
    key = (dev_type, dev_index, ch)
    with STATE_LOCK:
        STOPPED.add(key)
        th = READERS.pop(key, None)
    if th is not None:
        th.join(timeout=1.0)
    try:
        dll.VCI_ResetCAN(dev_type, dev_index, ch)
    except Exception:  # noqa: BLE001
        pass

    # 该设备的最后一个通道关闭后，释放硬件，便于厂商软件再次打开
    with STATE_LOCK:
        OPEN_CHANNELS.discard(key)
        last = not any(k[0] == dev_type and k[1] == dev_index for k in OPEN_CHANNELS)
    if last:
        time.sleep(0.05)
        try:
            dll.VCI_CloseDevice(dev_type, dev_index, 0)
        except Exception:  # noqa: BLE001
            pass
        with STATE_LOCK:
            OPEN_DEVICES.discard((dev_type, dev_index))
        time.sleep(0.2)


def cleanup(dll) -> None:
    with STATE_LOCK:
        keys = list(READERS.keys())
        for key in keys:
            STOPPED.add(key)
        threads = list(READERS.values())
    for th in threads:
        th.join(timeout=0.5)
    for dev_type, dev_index in list(OPEN_DEVICES):
        try:
            dll.VCI_CloseDevice(dev_type, dev_index, 0)
        except Exception:  # noqa: BLE001
            pass
    with STATE_LOCK:
        OPEN_DEVICES.clear()
        OPEN_CHANNELS.clear()
        READERS.clear()


def do_send(dll, cmd: dict) -> None:
    obj = VCI_CAN_OBJ()
    obj.ID = int(cmd["id"])
    obj.SendType = 0
    obj.RemoteFlag = 1 if cmd.get("rtr") else 0
    obj.ExternFlag = 1 if cmd.get("ext") else 0
    data = [int(b) & 0xFF for b in (cmd.get("data") or [])][:8]
    dlc = 0 if cmd.get("rtr") else len(data)
    obj.DataLen = dlc
    for i, b in enumerate(data):
        obj.Data[i] = b

    ret = dll.VCI_Transmit(int(cmd["devType"]), int(cmd["devIndex"]), int(cmd["ch"]),
                           ctypes.byref(obj), 1)
    if ret == 1:
        emit({
            "ev": "tx",
            "t": int(time.time() * 1000),
            "ch": int(cmd["ch"]),
            "id": int(cmd["id"]),
            "ext": 1 if cmd.get("ext") else 0,
            "rtr": 1 if cmd.get("rtr") else 0,
            "dlc": dlc,
            "data": data,
        })
    else:
        emit_err(f"VCI_Transmit failed, ret={ret}")


def do_board(dll, cmd: dict) -> None:
    seq = cmd.get("seq")
    info = VCI_BOARD_INFO()
    if dll.VCI_ReadBoardInfo(int(cmd["devType"]), int(cmd["devIndex"]),
                             ctypes.byref(info)) != 1:
        emit_ack(seq, "board", 0, "ReadBoardInfo failed")
        return
    emit({
        "ev": "board",
        "seq": seq,
        "ok": 1,
        "hw": int(info.hw_Version),
        "fw": int(info.fw_Version),
        "dr": int(info.dr_Version),
        "in": int(info.in_Version),
        "can_num": int(info.can_Num),
        "serial": info.str_Serial_Num.decode("gbk", "ignore").strip("\x00 "),
        "hw_type": info.str_hw_Type.decode("gbk", "ignore").strip("\x00 "),
    })


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dll", required=True)
    args = parser.parse_args()

    try:
        dll = ctypes.WinDLL(args.dll)
        bind(dll)
    except OSError as exc:
        emit({"ev": "fatal", "msg": f"{exc} (bits={ctypes.sizeof(ctypes.c_void_p) * 8})"})
        return 1

    emit({"ev": "ready", "bits": ctypes.sizeof(ctypes.c_void_p) * 8})

    try:
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
                name = cmd.get("cmd")
                if name == "open":
                    emit_ack(cmd.get("seq"), "open", do_open(dll, cmd))
                elif name == "close":
                    do_close(dll, cmd)
                    emit_ack(cmd.get("seq"), "close", 0)
                elif name == "send":
                    do_send(dll, cmd)
                elif name == "clear":
                    try:
                        dll.VCI_ClearBuffer(int(cmd["devType"]), int(cmd["devIndex"]),
                                            int(cmd["ch"]))
                    except Exception:  # noqa: BLE001
                        pass
                elif name == "board":
                    do_board(dll, cmd)
                elif name == "quit":
                    break
                else:
                    emit_err(f"unknown command: {name}")
            except Exception as exc:  # noqa: BLE001
                emit_err(f"{type(exc).__name__}: {exc}")
    finally:
        cleanup(dll)
    return 0


if __name__ == "__main__":
    sys.exit(main())
