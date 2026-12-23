# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller 打包配置。

    .venv/bin/python -m PyInstaller ios-location-lab.spec --noconfirm

**用目录模式（onedir）而不是单文件（onefile）**，理由有三：
  1. 单文件每次启动都要把上百 MB 解压到临时目录，冷启动十几秒；目录模式秒开
  2. macOS 对单文件自解压的隔离与启动行为更难排查
  3. 反正最终要打成 zip 分发，单文件并没有少给用户东西

打包后目录结构：
    ios-location-lab/
      ios-location-lab
      _internal/          ← 运行时与依赖（含 web/ 静态文件）
      data/               ← 首次运行自动生成，所有用户数据在这里
"""

from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

# ---------- 静态资源 ----------
# resource_dir() 在打包后指向 sys._MEIPASS（目录模式下就是 _internal），
# 所以 web 要原样落到 _internal/web。
datas = [("web", "web")]

binaries = []
hiddenimports = []

# ---------- 包元数据 ----------
# 有些包在**导入期**就用 importlib.metadata 读自己的版本号，比如 pyimg4 的
# __init__.py 直接写 `__version__ = version(__package__)`。
# PyInstaller 默认不打包 .dist-info，于是这些包一 import 就抛
# PackageNotFoundError —— 而且它们是被 pymobiledevice3 间接拉进来的，
# 报错栈上根本看不到我们的代码。
#
# 这个坑是实测踩出来的：第一版可执行文件启动即崩在 pyimg4。
# 元数据只有几 KB，宁可多带也别漏。
for package in [
    "apple-compress",
    "pyimg4",
    "pydantic",
    "websockets",
    "click",
    "pymobiledevice3",
    "ipsw_parser",
]:
    try:
        datas += copy_metadata(package)
    except Exception as exc:  # noqa: BLE001
        print(f"  [警告] 收集 {package} 的元数据失败：{exc}")

# ---------- 动态导入的依赖 ----------
# pymobiledevice3 大量使用延迟导入（它自带 _lazy_imports），
# PyInstaller 的静态分析看不到这些模块，必须显式收集，否则运行到某个功能才报
# ModuleNotFoundError —— 而且往往是在真机上连了半天之后才炸。
for package in [
    "pymobiledevice3",
    # macOS 优先用系统 remoted 原生隧道，该包用于自动回退的进程内隧道。
    "pmd_pytcp",
    "ipsw_parser",  # 解析 IPSW 以取得开发者镜像
    "developer_disk_image",
    "construct",
    "bpylist2",
    "pykdebugparser",
    "srptools",
    "qh3",
]:
    try:
        pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    except Exception as exc:  # noqa: BLE001 - 某个包收集失败不该让整个打包挂掉
        print(f"  [警告] 收集 {package} 失败：{exc}")
        continue
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

# 程序内置的「一键挂载开发者镜像」依赖这条链，**一个都不能少**：
#
#     server/preflight.py → pymobiledevice3.services.mobile_image_mounter.auto_mount
#       → developer_disk_image.repo            （模块级 `import requests`）
#       → pymobiledevice3.restore.tss         （模块级 `import requests` / `import asn1`）
#       → pyimg4                              （restore/img4.py 里 `from pyimg4 import ...`）
#
# 这几个包我们自己**没有一行直接 import**，全靠上面这条间接链拉进来 ——
# 也就是说它们很容易被误判成"没用的大包"而塞进下面的 excludes，然后在真机上
# 一点「挂载开发者镜像」就 ModuleNotFoundError。这里显式声明，别删。
hiddenimports += ["requests", "urllib3", "pyimg4", "asn1", "certifi"]

# uvicorn 的协议/事件循环实现是按名字符串动态加载的（"uvicorn.loops.auto" 之类），
# 静态分析同样看不到。
hiddenimports += collect_submodules("uvicorn")

# ---------- 排除用不到的重型依赖 ----------
# pymobiledevice3 为了它的截屏、REPL、调试等功能带了一堆大包，我们只用定位服务。
#
# ⚠️ 下面每一项都是**查过源码**才敢排的，判据是"模块级导入"还是"函数内导入"：
#
#     包          在 pymobiledevice3 里的导入方式              结论
#     ------------------------------------------------------------------
#     av          remote/core_device/hevc_av.py，函数内       可排（最肥的一个，63MB）
#     IPython     utils.py，函数内                            可排
#     jedi        无直接导入（IPython 的依赖）                 可排
#     pygments    cli/cli_common.py 等，**模块级**             不可排
#     xonsh       services/afc.py，**模块级**                  不可排
#     PIL         services/web_protocol/，模块级               保守保留
#
#     requests / urllib3 / pyimg4 / asn1                       不可排
#         见上面 hiddenimports 处的说明：程序内置的「挂载开发者镜像」要它们，
#         而我们的代码里没有一行直接 import，最容易被误排。
#         判据是"先挂载镜像、再连设备"这条路真跑一遍 —— 只跑启动冒烟测是看不出来的。
#
# 这个教训是实打实踩出来的：一开始按"pygments 只是 IPython 的语法高亮"推理把它排了，
# 结果可执行文件一启动就 ModuleNotFoundError —— 它在 cli 子包里是模块级导入。
# **排除项必须靠真跑一遍可执行文件来验证，静态推理不够。**
excludes = [
    "av",
    "IPython",
    "jedi",
    "matplotlib",
    "numpy",
    "pandas",
    "scipy",
    "tkinter",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "notebook",
    "pytest",
]

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ios-location-lab",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # UPX 压缩会显著提高杀毒误报率，不值得为省几十 MB 去换
    console=True,  # 由 .command 在 Terminal 启动，用户可看日志并用 Ctrl-C 停止
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="ios-location-lab",
)
