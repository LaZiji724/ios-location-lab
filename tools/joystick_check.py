"""
摇杆 WebSocket 的端到端验证。

    .venv/bin/python tools/joystick_check.py

需要真机已连接、服务已启动。它会：
  1. 连接设备 → 启动摇杆模式
  2. 通过 WebSocket 命令"以 10 m/s 朝正北走"
  3. 收集 3 秒的下行坐标，核对实际位移是否等于 速度×时间
  4. 松开摇杆，核对位置停住不再变化

第 3 步是关键：命令发出去不代表设备照做，更不代表走的方向和距离对。
这里用"位移向量"直接验，偏差立刻暴露。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import urllib.request  # noqa: E402

import websockets  # noqa: E402

from server.geo import bearing_deg, distance_m  # noqa: E402

BASE = "http://127.0.0.1:8765"
WS = "ws://127.0.0.1:8765/api/ws"

START = (39.907505, 116.391276)  # 天安门
SPEED = 10.0
BEARING = 0.0  # 正北
WALK_SECONDS = 3.0


def http(path: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    request = urllib.request.Request(
        BASE + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read().decode("utf-8")
            return response.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


async def main() -> int:
    failures: list[str] = []

    def check(ok: bool, label: str, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {label}")
        if detail:
            print(f"      {detail}")
        if not ok:
            failures.append(label)

    print("准备：连接设备并启动摇杆模式")
    status, _ = http("/api/device/connect", "POST", {})
    if status != 200:
        print(f"连接设备失败：HTTP {status}")
        return 1

    status, body = http("/api/joystick/start", "POST", {
        "latitude": START[0], "longitude": START[1], "speed": SPEED,
    })
    if status != 200:
        print(f"启动摇杆失败：HTTP {status} {body}")
        return 1
    print(f"      摇杆模式已启动，起点 {START[0]:.6f}, {START[1]:.6f}\n")

    positions: list[tuple[float, float]] = []
    stamps: list[float] = []
    stopped_at: tuple[float, float] | None = None

    async with websockets.connect(WS) as socket:
        # 下行收集器
        async def collect() -> None:
            try:
                async for raw in socket:
                    message = json.loads(raw)
                    if message.get("type") == "position" and message.get("latitude") is not None:
                        positions.append((message["latitude"], message["longitude"]))
                        stamps.append(time.perf_counter())
            except Exception:
                pass

        collector = asyncio.create_task(collect())

        # 按下摇杆：朝正北，10 m/s
        await socket.send(json.dumps({
            "type": "steer", "bearing": BEARING, "speed": SPEED, "active": True,
        }))
        await asyncio.sleep(WALK_SECONDS)

        # 松开
        await socket.send(json.dumps({"type": "steer", "active": False}))
        await asyncio.sleep(0.8)
        stopped_at = positions[-1] if positions else None
        await asyncio.sleep(1.5)

        collector.cancel()

    span = stamps[-1] - stamps[0] if len(stamps) >= 2 else 0.0
    rate = (len(stamps) - 1) / span if span > 0 else 0.0
    print(f"收到 {len(positions)} 个下行坐标，跨时 {span:.2f} 秒 → 实际推点频率 {rate:.1f} Hz")
    check(len(positions) > 5, "WebSocket 收到了实时坐标", f"共 {len(positions)} 个")
    check(
        0.5 * 10.0 <= rate <= 1.5 * 10.0,
        "推点频率接近配置的 10 Hz",
        f"实测 {rate:.1f} Hz（阶段 0 实测设备上限 30.8 Hz）",
    )

    if len(positions) >= 2:
        first, last = positions[0], positions[-1]
        moved = distance_m(*first, *last)
        expected = SPEED * WALK_SECONDS

        check(
            abs(moved - expected) / expected < 0.25,
            "位移量约等于 速度×时间",
            f"实际 {moved:.1f} 米，期望约 {expected:.1f} 米（{SPEED} m/s × {WALK_SECONDS}s）",
        )

        direction = bearing_deg(*first, *last)
        check(
            min(direction, 360 - direction) < 5.0,
            "行进方向朝正北",
            f"实测方位角 {direction:.2f}°（期望 0°）",
        )

        check(
            last[0] > first[0],
            "纬度确实增加了（向北走）",
            f"{first[0]:.6f} → {last[0]:.6f}",
        )

    if stopped_at:
        await asyncio.sleep(0.2)
        status, body = http("/api/session")
        final = (body.get("latitude"), body.get("longitude"))
        drift = distance_m(*stopped_at, *final) if final[0] is not None else -1
        check(
            0 <= drift < 3.0,
            "松开摇杆后位置停住",
            f"松开后又漂了 {drift:.2f} 米",
        )

    # 收尾
    http("/api/location", "DELETE")
    http("/api/device/disconnect", "POST")
    print("\n已清除定位并断开设备。")

    print("=" * 60)
    if failures:
        print(f"{len(failures)} 项失败：{'、'.join(failures)}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
