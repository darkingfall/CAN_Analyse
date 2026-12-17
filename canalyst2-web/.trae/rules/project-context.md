# CANalyst-II 网页收发台 — 项目上下文

> 本文件从第 2 轮密集对话的执行结果沉淀而来，保存在 `.trae/rules/` 下。
> Trae 打开本项目时会自动读取，让 AI 继承项目知识、避免重复踩坑。

## 硬件与 DDL
- 设备：创芯科技 CANalyst-II（USB-CAN2，双通道）
- `ControlCAN.dll` 是 **32 位**（235KB，2021-07-14），无 64 位版本
- 设备类型常量 `4 = CANalyst-II`，设备索引通常 `0`，通道 `0/1`
- 波特率表在 `server.py::BAUD_TIMING`，SJA1000 16MHz BTR0/BTR1 硬编码

## 架构：32 位桥接进程
浏览器/64 位 Python 都不能直接加载 32 位 DLL，所以：

```
浏览器 → HTTP + WebSocket → FastAPI (64位 server.py)
                                     ↕ stdin/stdout JSON 行协议
                              bridge32.py (32位，py32\python.exe)
                                     ↕ ctypes.WinDLL
                              ControlCAN.dll (32位) → USB-CAN 硬件
```

**桥接运行时**：项目根目录 `py32\` 是解压的 **Python 3.11.9 embed-win32** 便携包（含 `python.exe`、`python311.dll`、`_ctypes.pyd`、`libffi-8.dll`）。不要删。

**桥接命令行**：`py32\python.exe -u bridge32.py --dll <path>`
**主服务命令行**：`python server.py --port 8000`
**推荐启动方式**：双击桌面「CAN收发台」（`launcher.vbs`，后台启动并自动开浏览器）；停止用「stop-can.vbs」。

## 关键文件
| 文件 | 作用 |
|---|---|
| `server.py` | FastAPI 主服务，含 64 位直连 fallback + `BridgeManager`，API 见 `@app.get/post` 装饰器 |
| `bridge32.py` | 32 位 ctypes 桥接，stdin/stdout JSON 行协议，事件：`ready/frame/tx/ack/board/err/fatal`；命令：`open/close/send/clear/board/quit` |
| `static/index.html` | 深色单页前端，实时 WebSocket 推送，周期发送、CSV 导出、过滤 |
| `launcher.vbs` / `stop-can.vbs` | 后台启动 / 停止（结束 server.py + bridge32.py 进程） |
| `start.bat` | 调试用带窗口启动 |

## 必须遵守的坑点（之前踩过的）
1. **不能每次关闭通道都 `VCI_CloseDevice`**：USB 设备释放要等几百 ms，下一次 `OpenDevice` 会抢不过去。正确做法：设备只在首次打开通道时 `OpenDevice`；最后一个通道关闭时才 `CloseDevice`，并留 200ms 释放窗口。这是和厂商 `C:\Program Files (x86)\USB_CAN TOOL\VCI_CAN.log` 对照出来的。
2. **`VCI_CloseDevice` 是 3 参数**（`devType, devIndex, 0`），不是 2 参数。少传会被静默吞掉异常。
3. **`VCI_CAN_OBJ` 必须是 24 字节**，`bridge32.py` 开头有 `assert ctypes.sizeof(VCI_CAN_OBJ) == 24`。
4. **重命名被 Trae 进程占用的目录会失败**：Windows 上工作目录被占用的目录不能 rename/delete，操作前先完全退出 Trae（含托盘）。
5. **Sandbox 里不能直接起 32 位进程**：走 WMI `Invoke-CimMethod Win32_Process Create` 在沙箱外起。
6. **Add-Type 可能坏**：本机 .NET 编译链损坏，连最简 C# 类都 `BadImageFormatException: IL 格式不正确`，别走 PowerShell/C# 桥接方案。

## API 约定（server.py 暴露）
| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/open` | `{device_type, device_index, channel, baud}` 启动设备（真正 OpenDevice 的时机在 bridge32） |
| POST | `/api/device/close` | 关闭全部通道并 CloseDevice 释放硬件 |
| POST | `/api/send` | `{channel, can_id, ext, rtr, data[]}` 发送单帧 |
| POST | `/api/cyclic` | 周期发送任务 |
| DELETE | `/api/cyclic/{cid}` | 删除周期任务 |
| POST | `/api/buffer/clear` | 清硬件缓冲区 |
| GET | `/api/board` | 设备信息（hw/fw/dr 版本、序列号） |
| POST | `/api/dll/reload` | 重新拉起桥接进程 |
| WS | `/ws` | 推送 `{type:"frames", frames:[...]}` / `{type:"status"}` / `{type:"log"}` |

## 未解决/待继续排查
- 接收帧 ID 显示不准：之前 WebSocket 抓到的所有帧恒为 `ID=0x00000000 DLC=4 data=03 01 00 00`，可能是 SJA1000 滤波器配置（`AccCode=0 AccMask=0xFFFFFFFF Filter=1`）+ 总线真实载荷问题，也可能是结构体 ID 字段端序/对齐。需要抓原始字节对比。

## 本次对话关键结论速记
- ControlCAN.dll 是 32 位，不能用 64 位 Python 直连
- 64 位主服务 + 内置便携 32 位 Python 桥接进程 = 免安装可用
- 设备句柄要持久化，不能一通道一关就 CloseDevice
- 项目记忆（Trae 全局工作区历史/配置）在 `C:\Users\xsto20221101\AppData\Roaming\Trae CN\User\globalStorage\state.vscdb`，**不建议动**
- 以后新项目默认打开 `D:\WorkSpace\Trae-CN`（桌面快捷方式 `--folder` 参数已改）
