"""
对着一个正在运行的服务做完整的真机端到端检查。

    .venv/bin/python tools/e2e_check.py [地址] [--keep]

    默认地址 http://127.0.0.1:8765。打包后的可执行文件也用它来验，例如：

    .venv/bin/python tools/e2e_check.py http://127.0.0.1:8820

检查内容：前置条件 → 连接 → 固定点 → 路线回放 → 摇杆 → 地址搜索 → 清除 → 断开，
并在最后**再连一次**，用来验证失败/断开之后的清理路径是干净的
（隧道残留在 PyTCP 的进程级全局栈里会导致之后每次连接都失败，只能重启程序）。

加 --keep 则跳过收尾的清除与断开，方便你盯着手机看效果。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TARGET = (39.907505, 116.391276)  # 天安门，WGS-84
METERS_PER_DEG_LAT = 111194.9

failures: list[str] = []


def record(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    if detail:
        print(f"        {detail}")
    if not ok:
        failures.append(label)


def call(base: str, path: str, method: str = "GET", body=None, timeout: float = 90.0):
    """返回 (状态码, 数据, 耗时秒)。状态码为 None 表示请求本身失败。"""
    request = urllib.request.Request(
        base + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return response.status, (json.loads(raw) if raw else {}), time.perf_counter() - started
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw), time.perf_counter() - started
        except json.JSONDecodeError:
            return exc.code, {"detail": raw}, time.perf_counter() - started
    except Exception as exc:  # noqa: BLE001
        return None, {"detail": f"{type(exc).__name__}: {exc}"}, time.perf_counter() - started


def brief(data) -> str:
    if not isinstance(data, dict):
        return str(data)[:160]
    return json.dumps(data, ensure_ascii=False)[:200]


def main() -> int:
    parser = argparse.ArgumentParser(description="真机端到端检查")
    parser.add_argument("base", nargs="?", default="http://127.0.0.1:8765")
    parser.add_argument("--keep", action="store_true", help="跳过收尾的清除与断开")
    args = parser.parse_args()
    base = args.base.rstrip("/")

    print(f"目标服务：{base}")
    print("=" * 62)

    print("\n[1] 前置条件")
    status, data, elapsed = call(base, "/api/preflight")
    record(status == 200, "体检接口可用", f"HTTP {status}  {elapsed:.1f}s")
    if status != 200:
        print(f"        {brief(data)}")
        return 1
    record(bool(data.get("ready")), "四道关卡全部通过",
           f"配对={data.get('paired')} 开发者模式={data.get('developer_mode')} "
           f"镜像={data.get('image_mounted')} 版本={data.get('image_version')}")
    if data.get("problems"):
        print(f"        问题：{json.dumps(data['problems'], ensure_ascii=False)}")

    print("\n[2] 连接设备（这一步会建立 macOS 原生 RSD 隧道）")
    status, data, elapsed = call(base, "/api/device/connect", "POST", {})
    record(status == 200, "连接成功", f"HTTP {status}  {elapsed:.1f}s  iOS={data.get('product_version')}")
    if status != 200:
        print(f"        {brief(data)}")
        return 1

    print("\n[3] 固定点定位")
    status, data, elapsed = call(base, "/api/location", "POST",
                                 {"latitude": TARGET[0], "longitude": TARGET[1]})
    record(status == 200 and data.get("mode") == "fixed", "已设定固定坐标",
           f"HTTP {status}  坐标={data.get('latitude')},{data.get('longitude')}")
    print("        保持 12 秒 —— 请确认手机地图显示在天安门")
    time.sleep(12)

    print("\n[4] 路线回放")
    dlon = 300.0 / (METERS_PER_DEG_LAT * math.cos(math.radians(TARGET[0])))
    status, data, _ = call(base, "/api/route/play", "POST",
                           {"points": [list(TARGET), [TARGET[0], TARGET[1] + dlon]],
                            "speed": 12.0, "name": "端到端检查"})
    record(status == 200, "路线已启动", f"全长 {data.get('total', 0):.0f} 米")
    # 等它真的走完。300 米按 12 m/s 需要 25 秒，再加上加减速与弯道限速，
    # 实测约 45 秒 —— 按固定轮数会误判成失败。
    finished = False
    deadline = time.time() + 90
    while time.time() < deadline:
        time.sleep(1.5)
        _, state, _ = call(base, "/api/session")
        if state.get("mode") == "route":
            print(f"        {state.get('travelled', 0):7.1f} m  {state.get('current_speed', 0):5.2f} m/s")
        if state.get("finished"):
            finished = True
            break
    record(finished, "路线走完并自动停下")

    print("\n[5] 摇杆模式")
    status, data, _ = call(base, "/api/joystick/start", "POST",
                           {"latitude": TARGET[0], "longitude": TARGET[1], "speed": 5.0})
    # 这条曾经挂过：start_joystick 里调了 session.set_location()，
    # 而它会把刚设好的 "joystick" 模式覆盖成 "fixed"。
    record(status == 200 and data.get("mode") == "joystick",
           "已进入摇杆模式且模式上报正确", f"mode={data.get('mode')}")
    _, state, _ = call(base, "/api/session")
    record(state.get("mode") == "joystick", "会话状态确认为摇杆模式", f"mode={state.get('mode')}")

    print("\n[6] 地址搜索")
    status, data, elapsed = call(base, "/api/geocode?q=%E5%A4%A9%E5%AE%89%E9%97%A8&limit=2")
    hits = data.get("results", []) if isinstance(data, dict) else []
    record(status == 200 and bool(hits), "搜索返回结果",
           f"provider={data.get('provider')}  {(hits[0].get('name') if hits else '')}")

    if args.keep:
        print("\n--keep：跳过清除与断开，服务保持当前状态。")
        return 0 if not failures else 1

    print("\n[7] 收尾")
    _, _, _ = call(base, "/api/location", "DELETE")
    status, data, _ = call(base, "/api/device/disconnect", "POST")
    record(status == 200 and not data.get("connected"), "已断开")

    print("\n[8] 再连一次（验证清理路径干净）")
    status, data, elapsed = call(base, "/api/device/connect", "POST", {})
    record(status == 200, "断开后可以重新连接",
           f"HTTP {status}  {elapsed:.1f}s  " + (brief(data) if status != 200 else ""))
    if status == 200:
        _, _, _ = call(base, "/api/location", "DELETE")
        _, _, _ = call(base, "/api/device/disconnect", "POST")

    print("\n" + "=" * 62)
    if failures:
        print(f"{len(failures)} 项失败：{'、'.join(failures)}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
