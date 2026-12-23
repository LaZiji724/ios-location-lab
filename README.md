# iOS 虚拟定位工具（macOS）

通过 Apple 开发者模拟定位通道修改 USB 连接 iPhone 的定位，使用本地 Web 界面操作。支持固定点、GPX 路线回放和摇杆实时移动。仅用于自有设备上的开发、测试与演示。

## 要求

- macOS Monterey 或更高版本；当前打包产物为 Apple Silicon (arm64)。
- iPhone 通过 USB 连接、已解锁并点过「信任此电脑」。
- iOS 16+ 已在「设置 → 隐私与安全性 → 开发者模式」中开启开发者模式。
- 开发者镜像每次手机重启后需重新挂载；界面提供一键挂载。

macOS 自带 iPhone USB 通信和 `remoted` 隧道，不需要 iTunes、Apple Mobile Device Service、WinTun、Xcode 或 root 权限。iOS 17+ 优先使用 macOS 原生 RSD 隧道，失败时由 `pymobiledevice3` 自动回退。

## 一键启动

1. 安装 [Homebrew](https://brew.sh/) 和 uv：`brew install uv`
2. 双击 `run.command`。

首次启动会自动安装 Python 3.12、创建 `.venv` 并安装依赖。也可手动执行：

```bash
uv python install 3.12
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python -m server.main
```

浏览器会自动打开 `http://127.0.0.1:8765`。关闭 Terminal 窗口或按 `Ctrl-C` 后，iPhone 会恢复真实定位。

## 功能与限制

- 固定点：地址搜索、地图选点、拖动微调和收藏。
- 路线：GPX 导入/导出、速度、加减速、弯道降速和循环回放。
- 摇杆：WebSocket 持续推点，支持多档速度和松手减速。
- 坐标：设备一律接收 WGS-84；高德/GCJ-02 地图选点会自动转换。
- 数据：设置、收藏、预设和 GPX 都保存在 `data/`。

Apple 的通道只提供「设定坐标」和「停止模拟」：不能设定海拔，不能单独设定静止朝向，也不能从设备回读当前模拟位置。拔线、重启、关闭开发者模式或结束程序都会结束模拟。当前只管理一台 iPhone。

## iOS 通道适配

| iOS | 连接方式 | 定位服务 | 镜像类型 |
|---|---|---|---|
| 17+ | macOS `remoted` 原生 RSD（失败自动回退） | DVT/DTX `LocationSimulation` | `Personalized` |
| < 17 | USB lockdown | `com.apple.dt.simulatelocation` | `Developer` |

版本规则在 `server/compat.py`，设备会话在 `server/device.py`，前置检查与镜像挂载在 `server/preflight.py`。

## 打包与测试

```bash
.venv/bin/python -m unittest discover -s tests
.venv/bin/python packaging/build.py --verify
```

打包产物位于 `dist/iOS虚拟定位工具-v2.0.0.zip`。解压后双击「启动.command」。该产物未做 Apple 公证，首次如被 Gatekeeper 拦截，请在 Finder 中右键启动文件并选「打开」。

默认不将本机 `data/` 放入分发包。可用 `--keep-data favorites.json,routes` 显式保留白名单数据；保留 `config.json` 时会清空高德 key。

真机排查：

```bash
.venv/bin/python tools/compat_check.py
.venv/bin/python tools/compat_check.py --set 31.2875 121.2103
.venv/bin/python tools/probe.py
.venv/bin/python tools/hold_location.py
.venv/bin/python tools/joystick_check.py
```

前端检查默认使用 `/Applications/Google Chrome.app`，也可用 `CHROME_PATH` 指定其他 Chromium。
