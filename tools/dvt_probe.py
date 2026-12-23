"""
探测设备的 DTX 定位服务到底认哪些 selector。

    .venv/bin/python tools/dvt_probe.py

为什么需要探：pymobiledevice3 只实现了它已知的两个 selector
（`simulateLocationWithLatitude:longitude:` 和 `stopLocationSimulation`），
但那是它的实现范围，**不等于设备服务端的真实能力**。苹果的 DVT 服务可能还认
带海拔、航向、速度的变体，也可能提供位置回读。这些只能直接问设备。

判断方法：先拿一个必定不存在的 selector 打底，看"不存在"长什么样；
再把候选 selector 逐个打一遍，比对错误是否不同。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pymobiledevice3.dtx import DTXService, dtx_method  # noqa: E402
from pymobiledevice3.dtx_service import DtxService  # noqa: E402
from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel  # noqa: E402
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider  # noqa: E402

TARGET = (39.907505, 116.391276)

# 候选 selector：(selector 字符串, 参数, 类里对应的方法名)
# 方法名显式列出，不做位置推断 —— 位置推断在增删条目时会静默错位。
CANDIDATES: list[tuple[str, tuple[Any, ...], str]] = [
    # 对照组：必定不存在，用来确认「不存在」时的错误长什么样
    ("thisSelectorDefinitelyDoesNotExistXyz:", (), "bogus"),
    # 带海拔
    ("simulateLocationWithLatitude:longitude:altitude:", (*TARGET, 50.0), "with_altitude"),
    # 带航向与速度
    ("simulateLocationWithLatitude:longitude:course:speed:", (*TARGET, 90.0, 15.0), "with_course_speed"),
    # 带海拔 + 航向 + 速度
    (
        "simulateLocationWithLatitude:longitude:altitude:course:speed:",
        (*TARGET, 50.0, 90.0, 15.0),
        "with_all",
    ),
    # 带水平/垂直精度
    (
        "simulateLocationWithLatitude:longitude:altitude:horizontalAccuracy:verticalAccuracy:",
        (*TARGET, 50.0, 5.0, 5.0),
        "with_accuracy",
    ),
    # 位置回读
    ("currentLocation", (), "current_location"),
    ("simulatedLocation", (), "simulated_location"),
    ("getSimulatedLocation", (), "get_simulated_location"),
    ("location", (), "location"),
    # 其他的定位会话控制
    ("startLocationSimulation", (), "start_location_simulation"),
    ("stopLocationSimulation", (), "stop_location_simulation"),
]


class ProbeService(DTXService):
    IDENTIFIER = "com.apple.instruments.server.services.LocationSimulation"

    @dtx_method("thisSelectorDefinitelyDoesNotExistXyz:")
    async def bogus(self) -> Any: ...

    @dtx_method("simulateLocationWithLatitude:longitude:altitude:")
    async def with_altitude(self, latitude: float, longitude: float, altitude: float) -> Any: ...

    @dtx_method("simulateLocationWithLatitude:longitude:course:speed:")
    async def with_course_speed(self, latitude: float, longitude: float, course: float, speed: float) -> Any: ...

    @dtx_method("simulateLocationWithLatitude:longitude:altitude:course:speed:")
    async def with_all(self, latitude: float, longitude: float, altitude: float, course: float, speed: float) -> Any: ...

    @dtx_method("simulateLocationWithLatitude:longitude:altitude:horizontalAccuracy:verticalAccuracy:")
    async def with_accuracy(self, latitude: float, longitude: float, altitude: float, h: float, v: float) -> Any: ...

    @dtx_method("currentLocation")
    async def current_location(self) -> Any: ...

    @dtx_method("simulatedLocation")
    async def simulated_location(self) -> Any: ...

    @dtx_method("getSimulatedLocation")
    async def get_simulated_location(self) -> Any: ...

    @dtx_method("location")
    async def location(self) -> Any: ...

    @dtx_method("startLocationSimulation")
    async def start_location_simulation(self) -> Any: ...

    @dtx_method("stopLocationSimulation", expects_reply=False)
    async def stop_location_simulation(self) -> Any: ...


class Probe(DtxService[ProbeService]):
    def __init__(self, dvt) -> None:
        super().__init__(dvt)


def describe(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= 150 else text[:150] + "…"


def fingerprint(exc: BaseException) -> str:
    """提取异常里与具体 selector 无关的部分，用来判断是不是同一类失败。

    错误信息形如
        UnrecognizedSelectorError: Unable to invoke -[<DTLocationSimulationService: 0x…>
        someSelector] - it does not respond to the selector
    里面既有对象地址又有 selector 名，整串比对必然各不相等 ——
    必须把 selector 之后的原因部分剥出来才能比。
    """
    message = str(exc)
    reason = message.split(" - ", 1)[1] if " - " in message else message
    return f"{type(exc).__name__}: {reason}"


async def main() -> int:
    print("建立隧道…", flush=True)
    async with PreferredRsdTunnel(serial=None) as rsd:
        async with DvtProvider(rsd) as dvt:
            async with Probe(dvt) as probe:
                print(f"已连上 iOS {rsd.product_version}，开始逐个试 selector\n")

                baseline: str | None = None

                for selector, args, method_name in CANDIDATES:
                    call = getattr(probe.service, method_name)

                    try:
                        result = await call(*args)
                    except Exception as exc:  # noqa: BLE001 - 就是要看各种失败长什么样
                        message = describe(exc)
                        mark = fingerprint(exc)
                        if baseline is None:
                            baseline = mark
                            verdict = "（对照组：「不存在」的错误就长这样）"
                        elif mark == baseline:
                            verdict = "× 不存在（与对照组同类）"
                        else:
                            verdict = "? 与对照组的失败类型不同，值得细看"
                        print(f"  {selector}\n      {message}\n      {verdict}\n", flush=True)
                    else:
                        print(f"  {selector}\n      √ 调用成功，返回 {result!r}\n", flush=True)

                # 万一某个 selector 真的把定位改了，恢复真实 GPS
                try:
                    await probe.service.stop_location_simulation()
                    print("已发送停止定位（无论探测结果如何，确保设备恢复真实 GPS）")
                except Exception as exc:  # noqa: BLE001
                    print(f"发送停止定位失败：{exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
