"""
一键打包。

    .venv/bin/python packaging/build.py                        # 打包 + 出 zip（不带任何用户数据）
    .venv/bin/python packaging/build.py --verify               # 额外冒烟测一遍可执行文件
    .venv/bin/python packaging/build.py --verify --keep-data favorites.json
                                                                        # 把收藏地点带进分发包

做五件事：
  1. 调 PyInstaller 按 ios-location-lab.spec 打包
  2. 准备产物里的 data/：**默认清空**（那是开发者本机的数据），只把 --keep-data
     点名的文件拷进去
  3. 放入使用说明
  4. 打成 zip
  5. 报告体积与校验和

--verify 会真的启动一次 macOS 可执行文件、请求接口、再关掉，
用来确认打包产物不是"能生成但一跑就崩"。

**关于"要不要带用户数据"**：默认不带。data/ 里可能有开发者填过的高德 key（要花钱的
凭证）、测试路线、以及各种本机痕迹，跟着分发包出去就是实打实的信息泄露。所以这里
不是把保护拆掉，而是要求**显式点名**要带哪些 —— 见 IMPORTABLE_DATA。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

VERSION = "2.0.0"
APP_NAME = "ios-location-lab"
DISPLAY_NAME = "iOS虚拟定位工具"

# zip 里最外层那个文件夹的名字。解压出来就是它，所以要用用户一眼认得的名字，
# 而不是内部的英文包名 —— 用户打开压缩包后要能毫不犹豫地认对文件夹。
ZIP_ROOT = "iOS虚拟定位工具"

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
APP_DIR = DIST / APP_NAME
SPEC = ROOT / f"{APP_NAME}.spec"
README = ROOT / "packaging" / "使用说明.txt"
LAUNCHER = ROOT / "packaging" / "启动.command"
PYTHON = ROOT / ".venv" / "bin" / "python"


def step(text: str) -> None:
    print(f"\n>>> {text}", flush=True)


def run_pyinstaller() -> None:
    step("PyInstaller 打包中（约 1–3 分钟）")
    subprocess.run(
        [str(PYTHON), "-m", "PyInstaller", str(SPEC), "--noconfirm", "--log-level", "WARN"],
        cwd=str(ROOT),
        check=True,
    )


# 允许用 --keep-data 带进分发包的用户数据。**白名单，不是黑名单** ——
# 写错一个名字就报错退出，免得哪天手滑把整个 data/ 或某个凭证文件发出去。
#
#   favorites.json  收藏地点（"把常去的测试点给别人"是最常见的需求）
#   presets.json    场景预设
#   routes/         路线库（整个目录）
#   config.json     设置。**带它时会自动抹掉高德 key**，见下面 _SENSITIVE_CONFIG_KEYS
IMPORTABLE_DATA = {"favorites.json", "presets.json", "routes", "config.json"}

# 带 config.json 时必须抹掉的字段。高德 key 是能花钱的凭证，而填它的用户
# 多半不会意识到"自己填的 key 会跟着分发包发给别人"。
_SENSITIVE_CONFIG_KEYS = ("amap_key",)


def prepare_data_dir(keep: set[str]) -> None:
    """准备产物里的 data/：先清空，再把 keep 点名的文件从本机 data/ 拷进去。

    PyInstaller 不会把 data/ 打进产物（它不在 datas 里），但只要**在 dist 目录里
    跑过一次可执行文件**（包括下面的冒烟测试），那里就会生成一份带本机数据的 data/。
    所以每次都得先清、再按需拷 —— 顺序不能反。
    """
    step("准备产物中的数据目录")
    data_dir = APP_DIR / "data"

    if data_dir.exists():
        shutil.rmtree(data_dir)
        print(f"    已清空 {data_dir}")
    else:
        print("    产物中没有 data/")

    if not keep:
        print("    未指定要保留的数据 —— 分发包不带任何用户数据")
        return

    source = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    for name in sorted(keep):
        origin = source / name
        if not origin.exists():
            print(f"    ⚠ 本机 data/{name} 不存在，跳过")
            continue

        target = data_dir / name

        if origin.is_dir():
            shutil.copytree(origin, target)
            print(f"    已保留 {name}/（{len(list(target.rglob('*')))} 个条目）")
            continue

        if name == "config.json":
            data = json.loads(origin.read_text(encoding="utf-8"))
            geocoder = data.setdefault("geocoder", {})
            for key in _SENSITIVE_CONFIG_KEYS:
                if geocoder.get(key):
                    geocoder[key] = ""
                    print(f"    ⚠ 已抹掉 config.json 里的 {key}（凭证不该跟着分发包出去）")
            target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            shutil.copy2(origin, target)

        print(f"    已保留 {name}（{target.stat().st_size} 字节）")

    print("    未被点名的用户数据一律不带")


def copy_readme() -> None:
    step("放入使用说明")
    target = APP_DIR / "使用说明.txt"
    shutil.copy2(README, target)
    print(f"    {target.name}（{target.stat().st_size} 字节）")


def copy_launcher() -> None:
    """放入可从 Finder 双击的 macOS 启动脚本。"""
    step("放入一键启动脚本")
    target = APP_DIR / "启动.command"
    shutil.copy2(LAUNCHER, target)
    target.chmod(0o755)
    print(f"    {target.name}（{target.stat().st_size} 字节）")


def make_zip() -> Path:
    step("打 zip")
    zip_path = DIST / f"{DISPLAY_NAME}-v{VERSION}.zip"

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(APP_DIR.rglob("*")):
            if path.is_file():
                # 外面套一层好认的文件夹名，解压出来就是一个可以直接进去双击的目录
                archive.write(path, Path(ZIP_ROOT) / path.relative_to(APP_DIR))

    return zip_path


REQUIRED_FILES = [
    # 前端资源由 spec 收集到 _internal/web；漏掉时程序能启动但页面打不开。
    "web/index.html",
    "web/js/app.js",
]


def verify_required_files() -> bool:
    step("检查必备的运行时资源文件")
    internal = APP_DIR / "_internal"
    missing = []
    for relative in REQUIRED_FILES:
        target = internal / relative
        if target.exists():
            print(f"    有   {relative}  ({target.stat().st_size} 字节)")
        else:
            print(f"    缺   {relative}")
            missing.append(relative)

    if missing:
        print("    ⚠ 打包产物缺少必备的前端资源，请检查 spec 的 datas 配置。")
        return False
    return True


def verify_executable(port: int = 8791) -> bool:
    """真启动一次 macOS 可执行文件，请求接口，再关掉。

    打包最容易出的问题是"能生成但一跑就崩"（漏排依赖、路径没适配打包环境）。
    静态检查看不出来，只能真跑。
    """
    step(f"冒烟测试（端口 {port}）")
    executable = APP_DIR / APP_NAME
    if not executable.exists() or not executable.stat().st_mode & 0o111:
        print(f"    找不到可执行文件 {executable}")
        return False

    proc = subprocess.Popen(
        [str(executable), "--no-browser", "--port", str(port)],
        cwd=str(APP_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    try:
        deadline = time.time() + 45
        while time.time() < deadline:
            if proc.poll() is not None:
                output = proc.stdout.read() if proc.stdout else ""
                print("    可执行文件提前退出了，输出如下：")
                print("    " + "\n    ".join(output.strip().splitlines()[-25:]))
                return False
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=3) as response:
                    if response.status == 200:
                        print("    /api/config 返回 200")
                        break
            except (urllib.error.URLError, OSError):
                time.sleep(0.6)
        else:
            print("    超时：可执行文件起来了但接口没响应")
            return False

        # 顺手确认静态资源和前端模块都在
        for path in ["/", "/js/app.js", "/js/core.js", "/js/mapview.js", "/js/joystick.js", "/style.css"]:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                    size = len(response.read())
                print(f"    {path:20s} 200  {size} 字节")
            except Exception as exc:  # noqa: BLE001
                print(f"    {path:20s} 失败：{exc}")
                return False

        # 这一步是**唯一能验证「一键挂载开发者镜像」依赖链的地方**。
        # 请求 /api/device/diagnose 会真的 import server.preflight →
        # mobile_image_mounter → developer_disk_image.repo → requests / asn1 / pyimg4，
        # 而这条链上的包我们的代码一行都没直接 import —— 被误排除的话静态检查
        # 和"能启动、能开界面"的冒烟测都看不出来，只有真请求一次才暴露。
        # 不需要插着设备也会返回 200（此时 devices 为空）。
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/device/diagnose", timeout=25
            ) as response:
                payload = json.loads(response.read())
            images = payload.get("preflight", {}).get("devices", [])
            print(f"    /api/device/diagnose 200（通道适配与镜像挂载依赖链可用，当前 {len(images)} 台设备）")
        except Exception as exc:  # noqa: BLE001
            print(f"    /api/device/diagnose 失败：{exc}")
            print("    这多半是打包漏了依赖 —— 见 ios-location-lab.spec 里 hiddenimports 的说明")
            return False

        # 确认数据目录是落在可执行文件旁边，而不是解包临时目录
        data_dir = APP_DIR / "data"
        print(f"    数据目录 {data_dir} {'已生成' if data_dir.exists() else '未生成（异常）'}")
        return data_dir.exists()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()


def report(zip_path: Path) -> None:
    step("完成")
    folder_size = sum(f.stat().st_size for f in APP_DIR.rglob("*") if f.is_file())
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()

    print(f"    产物目录   {APP_DIR}")
    print(f"    解压后体积 {folder_size / 1024 / 1024:.1f} MB")
    print(f"    压缩包     {zip_path}")
    print(f"    压缩包体积 {zip_path.stat().st_size / 1024 / 1024:.1f} MB")
    print(f"    SHA-256    {digest}")
    print()
    print("    解压后双击「启动.command」。首次若被 macOS 拦截，")
    print("    请在 Finder 中右键该文件选「打开」；产物未做 Apple 公证。")


def main() -> int:
    parser = argparse.ArgumentParser(description="打包 iOS 虚拟定位工具")
    parser.add_argument("--verify", action="store_true", help="打包后启动一次 macOS 可执行文件做冒烟测试")
    parser.add_argument("--skip-build", action="store_true", help="跳过 PyInstaller，只用现有产物出包")
    parser.add_argument(
        "--keep-data",
        default="",
        metavar="文件",
        help="带进分发包的用户数据，逗号分隔。默认不带任何用户数据。"
        "可选：" + "、".join(sorted(IMPORTABLE_DATA)) + "。例：--keep-data favorites.json",
    )
    args = parser.parse_args()

    if not PYTHON.exists():
        print(f"找不到虚拟环境里的 Python：{PYTHON}")
        return 1

    # 白名单校验：名字写错就退出，而不是"当作没写"继续出包 ——
    # 出包是发给别人的动作，宁可在这里失败，也不要事后才发现该带的东西没带上
    # （或者更糟：带上了不该带的）。
    keep = {name.strip() for name in args.keep_data.split(",") if name.strip()}
    unknown = keep - IMPORTABLE_DATA
    if unknown:
        print(f"不支持保留这些数据：{'、'.join(sorted(unknown))}")
        print(f"当前允许的是：{'、'.join(sorted(IMPORTABLE_DATA))}")
        return 1

    if not args.skip_build:
        run_pyinstaller()

    if not APP_DIR.exists():
        print(f"没有找到打包产物 {APP_DIR}，请先完整跑一次打包")
        return 1

    prepare_data_dir(keep)
    copy_readme()
    copy_launcher()

    if args.verify:
        # 先查静态资源，再真启动做 HTTP 冒烟测。
        if not verify_required_files():
            print("\n必备文件缺失 —— 这个包不能发出去。")
            return 1
        if not verify_executable():
            print("\n冒烟测试未通过 —— 这个包不能发出去。")
            return 1

        # 冒烟测试会在产物里生成一份默认 config.json，必须按同样的规则再做一遍，
        # 否则发出去的包里会多出一份"刚生成的默认设置"，把要保留的数据盖掉或混在一起。
        prepare_data_dir(keep)

    report(make_zip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
