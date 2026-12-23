"""
设定一个模拟定位并**保持住**，直到超时或你按 Ctrl-C —— 期间不自动清除。

    .venv/bin/python tools/hold_location.py [纬度] [经度] [保持秒数]

存在的理由：probe.py 测完会自动 clear()，如果你是在它跑完之后才看手机，
那时定位早就被清掉了，看到真实位置是正常的 —— 那样就分不清"没生效"和"没赶上"。
这个脚本把定位固定住给你一个宽裕的观察窗口。

退出时会清除模拟定位（除 Ctrl-C 之外；强杀进程的话设备会在会话断开后自行恢复）。
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel  # noqa: E402
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider  # noqa: E402
from pymobiledevice3.services.dvt.instruments.location_simulation import (  # noqa: E402
    LocationSimulation,
)

from server.geo import distance_m, wgs84_to_gcj02  # noqa: E402

DEFAULT_TARGET = (39.907505, 116.391276)  # 天安门 WGS-84
DEFAULT_HOLD = 240


async def main() -> int:
    lat, lon = DEFAULT_TARGET
    hold = DEFAULT_HOLD
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) >= 2:
        lat, lon = float(args[0]), float(args[1])
    if len(args) >= 3:
        hold = int(args[2])

    g_lat, g_lon = wgs84_to_gcj02(lat, lon)

    print("正在建立隧道…", flush=True)
    t0 = time.perf_counter()
    async with PreferredRsdTunnel(serial=None) as rsd:
        async with DvtProvider(rsd) as dvt:
            async with LocationSimulation(dvt) as sim:
                print(f"通道就绪（{time.perf_counter() - t0:.2f}s），下发坐标…", flush=True)
                await sim.set(lat, lon)
                print(flush=True)
                print("=" * 62, flush=True)
                print("  模拟定位已设定，现在去看手机。", flush=True)
                print("=" * 62, flush=True)
                print(f"  下发 WGS-84    : {lat:.6f}, {lon:.6f}", flush=True)
                print(f"  国内地图应显示 : {g_lat:.6f}, {g_lon:.6f}   (GCJ-02)", flush=True)
                print(f"  名称           : 天安门", flush=True)
                print(f"  两者相差       : {distance_m(lat, lon, g_lat, g_lon):.0f} 米", flush=True)
                print(flush=True)
                print(f"  将保持 {hold} 秒，之后自动清除。", flush=True)

                remaining = hold
                while remaining > 0:
                    await asyncio.sleep(min(20, remaining))
                    remaining -= min(20, remaining)
                    if remaining > 0:
                        print(f"    仍在保持… 还剩 {remaining}s", flush=True)

                await sim.clear()
                print("\n已清除，设备恢复真实 GPS。", flush=True)

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n已中断 —— 进程退出后模拟定位随之失效，设备已恢复真实 GPS。")
        raise SystemExit(130)
