"""
跨 iOS 版本适配诊断 —— 逐项报出"这台手机到底卡在哪一步"。

    .venv/bin/python tools/compat_check.py
    .venv/bin/python tools/compat_check.py --udid <UDID>
    .venv/bin/python tools/compat_check.py --set 31.28 121.21   # 顺带真的设一个点

存在的理由：**"为什么一台手机能连、换一台就连不上"这类问题，合并成一句"连接失败"
就完全无法排查了。** 这个脚本把每一层单独探一遍，并把设备原始报上来的东西打出来：

  1. 设备枚举（usbmux）
  2. lockdown 读版本 → 按 iOS 版本该走哪条通道
  3. 配对 / 开发者模式
  4. 开发者镜像：判定结果 + **原始条目**（跨版本差异多半就在这些键上）
  5. RSD 隧道（仅 iOS 17+）
  6. RSD 服务表里那几个关键服务在不在 ← "DVT 通道打不开"的直接证据
  7. DTX 握手 + LocationSimulation 通道
  8. 可选：真的下发一个坐标

最后会打印"卡在哪一步"，以及那一步对应的处理办法。
全程只读，除非显式传了 --set。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pymobiledevice3 import usbmux  # noqa: E402
from pymobiledevice3.exceptions import PyMobileDevice3Exception  # noqa: E402
from pymobiledevice3.lockdown import create_using_usbmux  # noqa: E402
from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel  # noqa: E402
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider  # noqa: E402
from pymobiledevice3.services.dvt.instruments.location_simulation import (  # noqa: E402
    LocationSimulation,
)
from pymobiledevice3.services.simulate_location import DtSimulateLocation  # noqa: E402

from server import compat, preflight  # noqa: E402
from server.device import (  # noqa: E402
    DVT_HUB_SERVICE,
    IMAGE_MOUNTER_SERVICE,
    LEGACY_LOCATION_SERVICE,
    rsd_services,
)

# 关心的几个服务名。前两个是 iOS 17+ 的 DVT/镜像通道入口，
# 第三个是 iOS < 17 的定位入口 —— 三个都是"名字必须逐字对上"的硬依赖，
# 对不上就只会得到一个含糊的握手失败。
WATCHED_SERVICES = {
    DVT_HUB_SERVICE: "DTX 定位通道入口（由开发者镜像提供）",
    IMAGE_MOUNTER_SERVICE: "开发者镜像挂载服务",
    LEGACY_LOCATION_SERVICE: "iOS < 17 的定位服务",
}


class Report:
    """收集每一步的结果，最后统一给结论。"""

    def __init__(self) -> None:
        self.steps: list[tuple[str, str, str]] = []  # (名称, ok/warn/bad, 说明)

    def step(self, name: str, state: str, detail: str = "") -> None:
        icon = {"ok": "✅", "warn": "⚠️ ", "bad": "❌"}[state]
        print(f"  {icon} {name}" + (f"　{detail}" if detail else ""), flush=True)
        self.steps.append((name, state, detail))

    def first_bad(self) -> tuple[str, str] | None:
        for name, state, detail in self.steps:
            if state == "bad":
                return name, detail
        return None


def banner(text: str) -> None:
    print(f"\n{'=' * 66}\n{text}\n{'=' * 66}", flush=True)


def raw_entries_note(inspection) -> None:
    """把设备报上来的原始镜像条目打出来。

    **跨版本的差异基本都藏在这里** —— 同一个"已挂载的开发者镜像"，不同 iOS 给的
    键名和取值都不一样。判定出错时，这五行就是唯一的证据。
    """
    if not inspection.entries:
        print("    （设备没有返回任何镜像条目）")
        return
    for entry in inspection.entries:
        keys = ", ".join(f"{k}={v}" for k, v in entry.items())
        print(f"    - {keys}")


async def run(udid: str | None, target: tuple[float, float] | None) -> int:
    report = Report()

    banner("1. 枚举设备")
    try:
        devices = await usbmux.list_devices()
    except PyMobileDevice3Exception as exc:
        report.step("枚举设备", "bad", f"{exc}")
        devices = []

    if not devices:
        report.step(
            "枚举设备",
            "bad",
            "没有看到任何设备。请解锁 iPhone，重新插拔数据线，"
            "在手机上点「信任」，并确认 Finder 能看到设备。",
        )
        print("\n" + "=" * 66)
        print("结论：卡在「枚举设备」，后面都无从谈起。")
        return 1

    for device in devices:
        print(f"    - {device.serial}　{getattr(device, 'connection_type', '?')}")
    target_device = next((d for d in devices if d.serial == udid), devices[0])
    report.step("枚举设备", "ok", f"{target_device.serial}")

    banner("2. 读设备版本并选通道")
    try:
        lockdown = await create_using_usbmux(serial=target_device.serial, autopair=False)
    except Exception as exc:  # noqa: BLE001
        report.step("读取设备信息", "bad", f"{exc}（多半是没在手机上点「信任」）")
        print("\n" + "=" * 66)
        print("结论：卡在「配对 / 读取设备信息」。请在手机上点「信任此电脑」并输入锁屏密码。")
        return 1

    async with lockdown:
        info = lockdown.all_values
        product_version = info.get("ProductVersion") or ""
        device_profile = compat.profile(product_version)
        report.step("读取设备信息", "ok", f"{info.get('DeviceName', '?')} / iOS {product_version}")
        print(f"    机型 {info.get('ProductType', '?')}　构建号 {info.get('BuildVersion', '?')}")
        print(f"    通道方案：{device_profile.label}")
        print(f"    → 需要隧道：{'是' if device_profile.tunnel else '否'}"
              f"　定位通道：{device_profile.channel}　镜像类型：{device_profile.image_type}")

        if device_profile.major is not None and device_profile.major < 17:
            print(f"    ⚠️  这台设备是 iOS {device_profile.major}，走的是 lockdown 直连的"
                  f" {LEGACY_LOCATION_SERVICE} 通道。")

        banner("3. 开发者模式")
        try:
            mode = bool(await lockdown.get_developer_mode_status())
            if mode:
                report.step("开发者模式", "ok", "已开启")
            else:
                report.step("开发者模式", "bad",
                            "未开启。设置 → 隐私与安全性 → 开发者模式（有锁屏密码时只能手动开）")
        except PyMobileDevice3Exception as exc:
            report.step("开发者模式", "warn", f"查不到：{exc}")

        banner("4. 开发者镜像（判定 + 原始条目）")
        try:
            inspection = await preflight.inspect_image(lockdown, product_version)
        except Exception as exc:  # noqa: BLE001
            report.step("检查开发者镜像", "bad", f"{exc}")
            inspection = None

        if inspection is not None:
            raw_entries_note(inspection)
            state = {True: "ok", False: "bad", None: "warn"}[inspection.mounted]
            label = {True: "已挂载", False: "未挂载", None: "状态未知"}[inspection.mounted]
            report.step(
                "开发者镜像",
                state,
                f"{label}　{inspection.detail}"
                + (f"　版本 {inspection.version}" if inspection.version else ""),
            )
            if inspection.mounted is False:
                print("    → 点界面上的「挂载开发者镜像」按钮即可（程序会自动联网下载并挂载），")
                print("      开发环境下也可以跑：.venv/bin/python -m pymobiledevice3 mounter auto-mount")
            elif inspection.mounted is None:
                print("    → 判定不了（设备不支持查询）。这种情况程序会放行连接，")
                print("      由连接阶段给出精确报错，不要在这里就下结论。")

    # ---------- 5~7：通道 ----------

    if not device_profile.tunnel:
        banner("5. lockdown 直连定位通道（iOS < 17）")
        try:
            lockdown = await create_using_usbmux(serial=target_device.serial, autopair=True)
        except Exception as exc:  # noqa: BLE001
            report.step("建立 lockdown", "bad", f"{exc}")
            return verdict(report)

        try:
            if target is not None:
                await DtSimulateLocation(lockdown).set(*target)
                report.step("下发坐标", "ok", f"{target[0]}, {target[1]}　请看手机确认")
                await DtSimulateLocation(lockdown).clear()
                print("    （已清除，设备恢复真实定位）")
            else:
                print("    （未传 --set，跳过实际下发；加 --set 纬度 经度 可真的试一发）")
            report.step("开放定位通道", "ok", LEGACY_LOCATION_SERVICE)
        except Exception as exc:  # noqa: BLE001
            report.step("开放定位通道", "bad", f"{type(exc).__name__}: {exc}")
            traceback.print_exc()
        finally:
            await lockdown.close()
        return verdict(report)

    banner("5. 建立 RSD 隧道")
    rsd = None
    try:
        tunnel = PreferredRsdTunnel(serial=target_device.serial)
        rsd = await tunnel.aopen()
        report.step("RSD 隧道", "ok",
                    f"iOS {getattr(rsd, 'product_version', '?')}　udid={getattr(rsd, 'udid', '?')}")
    except Exception as exc:  # noqa: BLE001
        report.step("RSD 隧道", "bad", f"{type(exc).__name__}: {exc}")
        print("\n    隧道建不起来，后面全部走不通。逐项确认：")
        print("      · iOS 17.4+ 才有 CoreDeviceProxy（17.0–17.3 需要走无线 RemotePairing）")
        print("      · 数据线要能传数据（有些线只能充电）")
        print("      · 上一次会话残留会让隧道报 already active，拔插一次数据线")
        traceback.print_exc()
        return verdict(report)

    try:
        banner("6. RSD 服务表（关键服务在不在）")
        services = rsd_services(rsd)
        print(f"    设备一共报告了 {len(services)} 个服务")
        expected = {name: (name != LEGACY_LOCATION_SERVICE) for name in WATCHED_SERVICES}
        for name, note in WATCHED_SERVICES.items():
            if name in services:
                mark = "✅"
            elif not expected[name]:
                # iOS 17+ 上本来就没有 dt.simulatelocation —— 报 ❌ 会让人以为坏了
                mark = "·（本版本不需要）"
            else:
                mark = "❌"
            print(f"    {mark} {name}　{note}")

        if DVT_HUB_SERVICE in services:
            report.step("DVT 服务入口", "ok", DVT_HUB_SERVICE)
        else:
            report.step(
                "DVT 服务入口",
                "bad",
                f"服务表里没有 {DVT_HUB_SERVICE} —— 这是定位通道打不开的直接原因。"
                "它由开发者镜像提供，请先挂载镜像（界面上的「挂载开发者镜像」按钮），"
                "挂载后若手机重启过，要再挂一次。",
            )

        # 服务名会随版本变化，所以把最接近的几个打出来，便于人眼比对
        near = [name for name in services if "instrument" in name or "simulate" in name or "mounter" in name]
        if near:
            print("    名字相近的服务（供比对）：")
            for name in sorted(near):
                print(f"      · {name}")

        banner("7. DTX 握手 + LocationSimulation 通道")
        try:
            async with DvtProvider(rsd) as dvt, LocationSimulation(dvt) as simulation:
                report.step("DTX 握手", "ok", "已连上 DTX")
                report.step("LocationSimulation 通道", "ok", "已打开")

                banner("8. 实际下发坐标")
                if target is not None:
                    await simulation.set(*target)
                    report.step("下发坐标", "ok", f"{target[0]}, {target[1]}　请看手机确认")
                    print("    → 手机上打开「地图」，并把 App 从后台划掉重开（很多 App 会缓存上次定位）")
                    await simulation.clear()
                    print("    （已清除，设备恢复真实定位）")
                else:
                    print("    （未传 --set，跳过实际下发；加 --set 纬度 经度 可真的试一发）")
                    report.step("下发坐标", "warn", "未测试（加 --set 纬度 经度 可实测）")
        except Exception as exc:  # noqa: BLE001
            report.step("打开定位通道", "bad", f"{type(exc).__name__}: {exc}")
            traceback.print_exc()
    finally:
        await rsd.close()
        print("\n    （隧道已关闭）")

    return verdict(report)


def verdict(report: Report) -> int:
    banner("结论")
    bad = report.first_bad()
    if bad is None:
        print("  这一步之前全部通过。如果界面上仍然连不上，请把上面的输出发出来 ——")
        print("  尤其注意第 6 步的服务表，它决定了后续能不能打开定位通道。")
        return 0

    name, detail = bad
    print(f"  卡在：{name}")
    print(f"  原因：{detail}")
    print()
    print("  把这段输出连同手机型号、iOS 版本一起发出来即可定位。")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="跨 iOS 版本适配诊断")
    parser.add_argument("--udid", default=None, help="指定设备，默认第一台")
    parser.add_argument(
        "--set",
        nargs=2,
        type=float,
        metavar=("纬度", "经度"),
        default=None,
        help="额外真的下发一次坐标，并在结束后清除",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="打开 pymobiledevice3 的日志（排查隧道问题时用）",
    )
    args = parser.parse_args()

    # 默认把底层库的日志压掉：这个脚本自己有一套分步的输出，pmd3 的收尾日志
    # （比如关闭隧道时那句 transport closed）会插进结论区，看着像报错。
    logging.basicConfig(level=logging.WARNING)
    if not args.verbose:
        logging.getLogger("pymobiledevice3").setLevel(logging.ERROR)

    target = tuple(args.set) if args.set else None
    try:
        return asyncio.run(run(args.udid, target))
    except KeyboardInterrupt:
        print("\n已中断。会话断开后设备会自行恢复真实定位。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
