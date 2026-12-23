"""
FastAPI 应用入口。

    .venv/bin/python -m server.main

启动后浏览器打开 http://127.0.0.1:8765
"""

from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import settings
from .device import session
from .routes import router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 载入上次保存的设置（data/config.json）。放在启动时而不是导入时，
    # 免得测试一 import 就读到真实配置文件、结果不可复现。
    settings.load()

    # 启动时故意不碰设备：让用户在前端明确点「连接」再建隧道，
    # 免得一开机就触发手机上的信任弹窗。
    logger.info("服务已启动：http://%s:%d", settings.host, settings.port)
    logger.info("数据目录：%s", settings.data_dir)
    try:
        yield
    finally:
        # 进程退出必须关掉会话，否则设备侧会残留一个挂着的 DTX 会话
        await session.disconnect()
        logger.info("服务已停止")


app = FastAPI(
    title="iOS 虚拟定位工具",
    description="通过 Apple 开发者模拟定位通道改 iPhone 定位，用于定位相关功能的测试。",
    lifespan=lifespan,
)

app.include_router(router)

# 静态前端挂在根路径。/api 的路由在前面注册，会优先匹配。
app.mount("/", StaticFiles(directory=settings.web_dir, html=True), name="web")


@app.exception_handler(RuntimeError)
async def runtime_error_handler(request, exc: RuntimeError) -> JSONResponse:
    """会话未建立之类的运行时错误，转成 409 而不是 500 —— 这是状态问题不是服务故障。"""
    return JSONResponse(status_code=409, content={"detail": str(exc)})


def _pick_port(host: str, preferred: int, attempts: int = 12) -> int:
    """找一个能用的端口。

    默认端口被占时自动往后试 —— 用户可能已经开着一个实例，或者别的程序占了 8765。
    直接报"端口被占用"再退出，对双击 exe 的用户来说是不可理解的。
    """
    import socket

    for offset in range(attempts):
        port = preferred + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((host, port))
                return port
            except OSError:
                logger.info("端口 %d 被占用，试下一个", port)
                continue

    raise SystemExit(f"端口 {preferred}–{preferred + attempts - 1} 全被占用了，请先关掉占用它们的程序")


def _prepare_console() -> None:
    """macOS 终端与打包产物都统一使用 UTF-8 且按行刷新。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            # line_buffering 必须开：打包后输出被重定向到文件/管道时是块缓冲，
            # 日志会卡在缓冲区里不出来 —— 用户看不到进度，出问题时也拿不到线索。
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:  # noqa: BLE001
            pass


def run(open_browser: bool = True) -> None:
    import threading
    import webbrowser

    import uvicorn

    _prepare_console()

    port = _pick_port(settings.host, settings.port)
    settings.port = port
    url = f"http://{settings.host}:{port}"

    # 双击 .command 启动时，终端是用户看运行状态的地方。
    print()
    print("  " + "=" * 56)
    print("   iOS 虚拟定位工具")
    print("  " + "=" * 56)
    print(f"   界面地址   {url}")
    print(f"   数据目录   {settings.data_dir}")
    print()
    print("   使用前请确认手机上：")
    print("     1. 已用数据线连接，并点过「信任此电脑」")
    print("     2. 已在 设置 → 隐私与安全性 → 开发者模式 打开")
    print()
    print("   关闭本窗口（或按 Ctrl-C）会让手机立刻恢复真实定位。")
    print("  " + "=" * 56)
    print()
    # uvicorn 的日志走 stderr、不受 stdout 缓冲影响，不主动 flush 的话
    # 上面这段提示会被压在缓冲区里，uvicorn 的日志反而先刷出来 ——
    # 双击 exe 的用户就看不到该看的东西了。
    sys.stdout.flush()

    if open_browser:
        # 稍等一下再开浏览器，免得页面比服务先到、报"无法连接"
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    # 故意不开 reload：设备会话（macOS 原生 RSD 隧道）必须固定在一个进程里，
    # 每次改文件都重建会话既慢又会让手机反复恢复真实定位。
    uvicorn.run(app, host=settings.host, port=port, log_level="info")


def main(argv: list[str] | None = None) -> None:
    """命令行入口。打包后根目录的 main.py 也走这里。"""
    import argparse
    import sys

    # PyInstaller 打包后，若代码里用到多进程，不加这句会在子进程里把整个程序再跑一遍
    import multiprocessing

    multiprocessing.freeze_support()

    parser = argparse.ArgumentParser(description="iOS 虚拟定位工具")
    parser.add_argument("--port", type=int, default=settings.port, help="监听端口，默认 8765")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="打印调试日志（排查连接问题时用）"
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)
        # 第三方库也打开，连接问题多半出在它们内部
        for name in ("pymobiledevice3", "pmd_pytcp", "pytun_pmd3"):
            logging.getLogger(name).setLevel(logging.DEBUG)
        print("[详细日志已开启]")

    settings.port = args.port
    run(open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
