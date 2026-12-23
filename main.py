"""
打包入口。

开发时用 `python -m server.main` 就够了；这个文件是给 PyInstaller 用的 ——
它需要一个顶层脚本作为入口，而且必须是**绝对导入**（打包后没有包上下文）。

    python main.py                 # 直接跑
    python main.py --no-browser    # 不自动开浏览器
    python main.py --port 9000     # 换端口

打成 exe 后双击它即可。
"""

from __future__ import annotations

import multiprocessing


def _start() -> None:
    # PyInstaller 打包后，若代码里用到多进程，不加这句会在子进程里把整个程序再跑一遍
    multiprocessing.freeze_support()

    from server.main import main

    main()


if __name__ == "__main__":
    _start()
