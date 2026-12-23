"""
阶段 0 探测脚本 —— 验证 iOS 27 上定位模拟通道是否可用，并量出决定架构的三个数字。

    .venv/bin/python tools/probe.py [纬度] [经度]

它做四件事：
  1. 建立 RSD 隧道，测隧道耗时
  2. 开 DVT + LocationSimulation 通道，测单次 set() 往返时延
  3. 连续推送 200 次，量出稳定频率上限 ← 直接决定摇杆怎么写
  4. 设一个固定坐标并保持 45 秒，让你在手机上确认；然后清除

为什么不用现成的 CLI：`developer dvt simulate-location set` 里有 OSUTILS.wait_return()，
它会阻塞等回车 —— 因为**模拟定位只在 DTX 会话存活期间有效**，命令一退出定位就失效。
这正是本工具必须做成常驻 Web 服务（把会话一直开着）而不是"跑一次就完"的原因。
"""

from __future__ import annotations

import asyncio
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel  # noqa: E402
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider  # noqa: E402
from pymobiledevice3.services.dvt.instruments.location_simulation import (  # noqa: E402
    LocationSimulation,
)

from server.geo import distance_m, offset_position, wgs84_to_gcj02  # noqa: E402

# 天安门 WGS-84。发这个坐标给设备，国内地图 App 应显示在天安门，
# 而不是偏出去几百米 —— 顺带验证坐标系转换方向没搞反。
DEFAULT_TARGET = (39.907505, 116.391276)

RTT_SAMPLES = 20
SUSTAIN_COUNT = 200
HOLD_SECONDS = 45


def banner(text: str) -> None:
    print(f"\n{'=' * 62}\n{text}\n{'=' * 62}", flush=True)


async def main() -> int:
    lat, lon = DEFAULT_TARGET
    if len(sys.argv) >= 3:
        lat, lon = float(sys.argv[1]), float(sys.argv[2])

    banner("1/4  建立 RSD 隧道")
    t0 = time.perf_counter()
    async with PreferredRsdTunnel(serial=None) as rsd:
        print(f"  隧道就绪，耗时 {time.perf_counter() - t0:.2f}s", flush=True)
        print(f"  设备 iOS 版本: {rsd.product_version}", flush=True)

        banner("2/4  打开 DVT 定位通道")
        t1 = time.perf_counter()
        async with DvtProvider(rsd) as dvt:
            async with LocationSimulation(dvt) as sim:
                print(f"  通道就绪，耗时 {time.perf_counter() - t1:.2f}s", flush=True)
                print(
                    "  DTX 通道: com.apple.instruments.server.services.LocationSimulation",
                    flush=True,
                )

                # 预热一次：首次调用会带上次连接建立的开销，混进统计会失真
                await sim.set(lat, lon)

                banner(f"3/4  时延与频率（目标点 {lat:.6f}, {lon:.6f}）")
                rtts: list[float] = []
                for _ in range(RTT_SAMPLES):
                    t = time.perf_counter()
                    await sim.set(lat, lon)
                    rtts.append((time.perf_counter() - t) * 1000.0)

                print(f"  单次 set() 往返时延（{RTT_SAMPLES} 次）:", flush=True)
                print(
                    f"    中位 {statistics.median(rtts):6.1f} ms   "
                    f"最小 {min(rtts):6.1f} ms   最大 {max(rtts):6.1f} ms",
                    flush=True,
                )

                t2 = time.perf_counter()
                for _ in range(SUSTAIN_COUNT):
                    await sim.set(lat, lon)
                elapsed = time.perf_counter() - t2
                rate = SUSTAIN_COUNT / elapsed

                print(f"  连续推送 {SUSTAIN_COUNT} 次耗时 {elapsed:.2f}s", flush=True)
                print(f"  → 稳定频率上限约 {rate:.1f} Hz", flush=True)

                if rate >= 20:
                    verdict = "充裕，摇杆可以按 10–20 Hz 推送，手感顺滑"
                elif rate >= 10:
                    verdict = "够用，摇杆按 10 Hz 推送即可"
                elif rate >= 5:
                    verdict = "偏紧，摇杆需降到 5–8 Hz 并配合前端插值显示"
                else:
                    verdict = "很低，摇杆得改成低频大步长 + 前端插值，需要先跟你确认方案"
                print(f"  评估: {verdict}", flush=True)

                banner(f"4/4  设定位并保持 {HOLD_SECONDS} 秒 —— 请看手机地图")
                await sim.set(lat, lon)

                g_lat, g_lon = wgs84_to_gcj02(lat, lon)
                print(f"  已下发 WGS-84 : {lat:.6f}, {lon:.6f}", flush=True)
                print(f"  国内地图应显示 : {g_lat:.6f}, {g_lon:.6f}  (GCJ-02)", flush=True)
                print(
                    f"  两者相差 {distance_m(lat, lon, g_lat, g_lon):.0f} 米"
                    "  —— 手机若不显示在预期位置，先查这个转换",
                    flush=True,
                )

                # 再走一小段，确认"连续推点"真的能让定位动起来
                walk_lat, walk_lon = lat, lon
                for _ in range(30):
                    walk_lat, walk_lon = offset_position(walk_lat, walk_lon, 0.0, 3.0)
                    await sim.set(walk_lat, walk_lon)
                    await asyncio.sleep(0.05)
                print(
                    f"  已向北走了 90 米到 {walk_lat:.6f}, {walk_lon:.6f}，"
                    "应能看到定位连续移动",
                    flush=True,
                )

                for remaining in range(HOLD_SECONDS, 0, -10):
                    print(f"    保持中… 还剩 {remaining}s", flush=True)
                    await asyncio.sleep(min(10, remaining))

                await sim.clear()
                print("\n  已清除模拟定位，设备应恢复真实 GPS", flush=True)

    banner("阶段 0 完成")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n已中断。注意：进程退出后模拟定位自动失效。")
        raise SystemExit(130)
