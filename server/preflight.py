"""
连接前的前置条件体检。

四道关卡，缺一不可，顺序也是固定的：
    1. 设备插着（usbmux 能看到）
    2. 已配对（电脑被手机「信任」过）
    3. 开发者模式开着（iOS 16+，有锁屏密码时苹果拒绝自动开启，必须手动开）
    4. 开发者镜像已挂载（每次重启后要重挂一次）

任何一步没过，后面建隧道都会失败，而且失败信息通常很难懂。所以这里主动把四步
分别探一遍，让界面能直接告诉用户"去手机上做哪件事"，而不是抛个 DTX 错误。

**关于第 4 步的版本适配（跨 iOS 18 / 26 / 27）**

判断"镜像挂没挂上"这件事，第一版是自己扫 `CopyDevices` 的返回、认
`PersonalizedImageType == "DeveloperDiskImage" and IsMounted` 两个键。
这是错的：`IsMounted` 这个键在 pymobiledevice3 全源码里一次都没出现过，是我们
自己编的，而设备返回的条目结构本来就随 iOS 版本变化 —— 上游代码里就记着
iOS 27.0 的 Personalized 镜像 `ImageSignature` 会是空的、iOS 12.5.7 的
mobile_storage_proxy 会在收到未知命令后挂断连接之类的版本差异。

后果就是"一台手机完美适配、换一台就连不上"。

现在改为：**以 pymobiledevice3 自己的 `is_image_mounted()` 为准**（它已经把那些
版本怪癖都处理掉了），再叠一层跨版本的宽松扫描做兜底；两者都拿不到结论时返回
"未知"而**不是** False —— 漏判会硬拦住一台本来能用的设备，而误判只是让连接去试，
试不通时 device.py 会给出带服务名的明确报错。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pymobiledevice3 import usbmux
from pymobiledevice3.exceptions import (
    AlreadyMountedError,
    ConnectionFailedToUsbmuxdError,
    DeveloperDiskImageNotFoundError,
    DeveloperModeIsNotEnabledError,
    MessageNotSupportedError,
    NoSuchBuildIdentityError,
    NotPairedError,
    PyMobileDevice3Exception,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.common import get_home_folder
from pymobiledevice3.services.mobile_image_mounter import (
    DeveloperDiskImageMounter,
    MobileImageMounterService,
    PersonalizedImageMounter,
    auto_mount,
)

from . import compat
from .models import DeviceSummary, PreflightReport

logger = logging.getLogger(__name__)

# 体检时不做自动配对：配对会在手机上弹「信任」对话框，用户不点就一直挂着。
# 体检应该是只读且快速的，配对留给用户主动点「连接」时再做。
_PROBE_PAIR_TIMEOUT = 3.0
_PROBE_SERVICE_TIMEOUT = 8.0

# 挂载开发者镜像要联网下载（镜像从 Apple 的 DDI 仓库取），给足时间。
_MOUNT_TIMEOUT = 180.0


def _repair_personalized_ddi_cache() -> None:
    """Recover a DDI cache left owned by root after an earlier sudo run.

    Upstream overwrites Image.dmg when its build changes. A readable but root-owned
    cache therefore fails with EACCES even though the download itself succeeded.
    Keep the old directory as a backup and copy its payload into a user-owned one.
    """
    parent = get_home_folder()
    cache = parent / "Xcode_iOS_DDI_Personalized"
    if not cache.exists():
        return
    if not cache.is_dir() or cache.is_symlink():
        raise PermissionError(f"开发者镜像缓存路径不是普通目录：{cache}")

    payload_names = ("Image.dmg", "BuildManifest.plist", "Image.trustcache")
    if os.access(cache, os.W_OK) and all(
        not (cache / name).exists() or os.access(cache / name, os.W_OK)
        for name in payload_names
    ):
        return

    staging = Path(tempfile.mkdtemp(prefix=".ddi-repair-", dir=parent))
    backup = parent / f"Xcode_iOS_DDI_Personalized.root-backup-{uuid.uuid4().hex[:8]}"
    try:
        for name in payload_names:
            source = cache / name
            if source.is_file():
                shutil.copyfile(source, staging / name)
        cache.rename(backup)
        try:
            staging.rename(cache)
        except OSError:
            backup.rename(cache)
            raise
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    logger.warning("已修复开发者镜像缓存权限；原目录保存在 %s", backup)

def usbmux_unavailable_hint() -> str:
    """给出宿主系统对应的 USB 通信修复提示。"""
    if sys.platform == "darwin":
        return (
            "macOS 内置的 iPhone USB 通信服务暂时不可用。"
            "请解锁 iPhone，重新插拔数据线，在手机上点「信任」，"
            "并确认 Finder 能看到该设备；仍失败时重启 Mac 和 iPhone。"
        )
    return "无法连接 usbmux 设备通信服务，请确认系统能正常识别 iPhone。"


def _describe(exc: Exception) -> str:
    """把异常说成人话。

    设备中途掉线时，底层抛出的异常往往**没有消息**，直接格式化就成了
    "无法查询xxx：" 这种只有冒号的提示，用户完全不知道发生了什么。
    消息为空时退回类名，至少能看出是哪类故障。
    """
    text = str(exc).strip()
    if text:
        return text
    name = exc.__class__.__name__
    if "Disconnect" in name or "NoDevice" in name or "Connection" in name:
        return "设备已断开，请检查数据线是否松动，然后重试"
    return name


def _summarize_entry(entry: Any) -> dict:
    """把一条镜像条目压成能安全塞进 JSON 的形式。

    原始条目里有 bytes（ImageSignature），直接进 API 响应会序列化失败；
    这里只留基本类型，并把长字符串截断 —— 它的用途是"让用户/我们看清设备到底
    报了什么"，不是完整转储。
    """
    if not isinstance(entry, dict):
        return {"_raw": str(entry)[:80]}

    summary: dict[str, Any] = {}
    for key, value in entry.items():
        if isinstance(value, (bool, int, float)):
            summary[key] = value
        elif isinstance(value, str):
            summary[key] = value[:80]
        elif isinstance(value, bytes):
            summary[key] = f"<{len(value)} 字节>"
        elif isinstance(value, list):
            summary[key] = f"<{len(value)} 项>"
        elif isinstance(value, dict):
            summary[key] = f"<{len(value)} 个键>"
    return summary


def _image_type_of(mounter_class: type[MobileImageMounterService]) -> str:
    """从 mounter 类上取它认的 ImageType（上游把它定在 IMAGE_TYPE 上）。"""
    return getattr(mounter_class, "IMAGE_TYPE", "") or ""


def mounter_class_for(product_version: str | None) -> type[MobileImageMounterService]:
    """按 iOS 版本挑 mounter。与上游 `auto_mount` 的分派规则一致。

    单独抽成函数是为了让测试能把这个接缝替换掉（真机上它会去连设备）。
    """
    if compat.profile(product_version).tunnel:
        return PersonalizedImageMounter
    return DeveloperDiskImageMounter


@dataclass
class ImageInspection:
    """开发者镜像的体检结果。"""

    mounted: bool | None = None
    version: str | None = None
    entries: list[dict] = field(default_factory=list)
    #: 判定依据。出问题时这一行是唯一能看出"到底怎么判的"的东西。
    detail: str = ""


async def inspect_image(lockdown, product_version: str | None) -> ImageInspection:
    """查开发者镜像挂没挂上。跨 iOS 版本可用。

    判定顺序（从权威到兜底）：
      1. 上游的 `is_image_mounted()` —— 它按该版本的正确 ImageType 查，
         并且已经处理了各版本的已知怪癖
      2. 扫 `CopyDevices` 的条目，用宽松的多键名匹配
      3. 两者都拿不到结论 → None（未知），不硬判成"没挂"
    """
    mounter_class = mounter_class_for(product_version)
    image_type = _image_type_of(mounter_class) or compat.IMAGE_TYPE_MODERN
    result = ImageInspection()

    # 必须用 async with 进入：MobileImageMounterService 继承自 LockdownService，
    # 不进上下文就等于开了连接永远不关，每次体检泄漏一个。泄漏两次之后设备
    # 连接槽位耗尽，之后所有调用永久挂起（3 秒超时也不管用，因为卡在设备侧）。
    # 症状极具迷惑性："体检前两次正常，第三次开始一直转圈"。
    try:
        async with mounter_class(lockdown) as mounter:
            by_type: bool | None = None
            try:
                by_type = await mounter.is_image_mounted(image_type)
            except MessageNotSupportedError:
                result.detail = "设备不支持查询镜像挂载状态（旧版 mobile_storage_proxy）"
            except PyMobileDevice3Exception as exc:
                result.detail = f"查询镜像失败：{_describe(exc)}"

            entries: list[dict] | None = None
            try:
                entries = await mounter.copy_devices()
            except MessageNotSupportedError:
                result.detail = (result.detail + "；" if result.detail else "") + "设备不支持 CopyDevices"
            except PyMobileDevice3Exception as exc:
                result.detail = (result.detail + "；" if result.detail else "") + f"枚举镜像失败：{_describe(exc)}"
    except PyMobileDevice3Exception as exc:
        result.detail = f"无法查询已挂载镜像：{_describe(exc)}"
        return result

    if entries is not None:
        result.entries = [_summarize_entry(entry) for entry in entries]
        for entry in entries:
            if compat.looks_like_developer_image(entry):
                for key in compat.IMAGE_VERSION_KEYS:
                    value = entry.get(key)
                    if isinstance(value, str) and value:
                        result.version = value
                        break
                break

    scanned = any(compat.looks_like_developer_image(entry) for entry in entries or [])

    if by_type is True or scanned:
        result.mounted = True
    elif by_type is False and entries is not None:
        # 两条权威路径都正常返回且都说没有 —— 这才是可信的"未挂载"
        result.mounted = False
    else:
        # 查不动（命令不支持 / 出错）。**不判成 False**：
        # 那会硬拦住一台本来能用的设备，而放行只会在连接时失败并给出明确报错。
        result.mounted = None

    if not result.detail:
        result.detail = {
            True: f"{image_type} 镜像已挂载",
            False: f"{image_type} 镜像未挂载",
            None: "无法确定镜像状态",
        }[result.mounted]
    return result


async def list_devices() -> list[DeviceSummary]:
    """列出当前 USB/WiFi 上可见的设备（只读，不需要配对）。"""
    try:
        found = await usbmux.list_devices()
    except PyMobileDevice3Exception as exc:
        logger.warning("枚举设备失败: %s", exc)
        return []

    return [
        DeviceSummary(
            udid=device.serial,
            connection_type=getattr(device, "connection_type", None),
        )
        for device in found
    ]


async def collect(selected_udid: str | None = None) -> PreflightReport:
    """对指定设备（或第一台设备）做一次完整体检。"""
    report = PreflightReport(selected_udid=selected_udid)

    try:
        devices = await usbmux.list_devices()
    except ConnectionFailedToUsbmuxdError:
        # 驱动/服务没装 —— 和"没插手机"是两回事，必须分开报，否则用户会一直去查数据线
        report.problems["device"] = usbmux_unavailable_hint()
        return report
    except PyMobileDevice3Exception as exc:
        report.problems["device"] = f"无法连接 usbmux：{_describe(exc)}"
        return report

    logger.debug("枚举到 %d 台设备", len(devices))

    if not devices:
        report.problems["device"] = "没有检测到设备。请用数据线连接 iPhone，并在手机上点「信任」。"
        return report

    target = next((d for d in devices if d.serial == selected_udid), devices[0])
    report.selected_udid = target.serial
    report.devices = [
        DeviceSummary(udid=d.serial, connection_type=getattr(d, "connection_type", None))
        for d in devices
    ]

    # 只探一台设备。多台时用户需要先选，否则报错会串味。
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=target.serial, autopair=False),
            timeout=_PROBE_PAIR_TIMEOUT,
        )
    except (NotPairedError, asyncio.TimeoutError):
        report.problems["pair"] = "设备未受信任，请在手机上点「信任此电脑」并输入锁屏密码"
        return report
    except PyMobileDevice3Exception as exc:
        report.problems["lockdown"] = f"读取设备信息失败：{_describe(exc)}"
        return report

    async with lockdown:
        info = lockdown.all_values
        product_version = info.get("ProductVersion") or ""
        report.product_version = product_version
        report.devices = [
            DeviceSummary(
                udid=d.serial,
                connection_type=getattr(d, "connection_type", None),
                name=info.get("DeviceName") if d.serial == target.serial else None,
                product_type=info.get("ProductType") if d.serial == target.serial else None,
                product_version=info.get("ProductVersion") if d.serial == target.serial else None,
                build_version=info.get("BuildVersion") if d.serial == target.serial else None,
            )
            for d in devices
        ]
        report.paired = True

        # 按版本定通道方案，并把结果放进报告 —— 界面要显示"这台机器走哪条路"，
        # 出问题时这行字是最快的线索。
        device_profile = compat.profile(product_version)
        report.channel = device_profile.channel
        report.channel_label = device_profile.label

        # 开发者模式：iOS 16 起才有这个概念，低版本直接视为不适用
        try:
            async with asyncio.timeout(_PROBE_SERVICE_TIMEOUT):
                report.developer_mode = bool(await lockdown.get_developer_mode_status())
        except TimeoutError:
            report.developer_mode = None
            report.problems["developer_mode"] = "查询开发者模式超时。请解锁手机并重新插拔数据线。"
        except PyMobileDevice3Exception as exc:
            report.developer_mode = None
            report.problems["developer_mode"] = f"无法查询开发者模式：{_describe(exc)}"

        if report.developer_mode is False:
            report.problems["developer_mode"] = (
                "开发者模式未开启。请在手机上进入 "
                "设置 → 隐私与安全性 → 开发者模式 打开（会重启一次）"
            )

        # 开发者镜像：每次设备重启后都要重新挂载。
        try:
            async with asyncio.timeout(_PROBE_SERVICE_TIMEOUT):
                inspection = await inspect_image(lockdown, product_version)
        except TimeoutError:
            inspection = ImageInspection(mounted=None, detail="查询镜像状态超时，请解锁手机后重试")
        except Exception as exc:  # noqa: BLE001 - 体检本身绝不该把服务带崩
            logger.warning("检查开发者镜像时出错", exc_info=True)
            inspection = ImageInspection(mounted=None, detail=f"检查镜像时出错：{_describe(exc)}")

        report.image_mounted = inspection.mounted
        report.image_version = inspection.version
        report.image_detail = inspection.detail
        report.image_entries = inspection.entries

        if inspection.mounted is False:
            report.problems["image"] = (
                "开发者镜像未挂载。每次手机重启后都要重挂一次 —— "
                "点上面的「挂载开发者镜像」按钮即可；本机没有缓存时才会下载。"
            )
        elif inspection.mounted is None:
            # 判定不了就放行，由连接阶段给出精确报错。见模块文档串里的取舍说明。
            logger.info("开发者镜像状态未知，将放行连接：%s", inspection.detail)

    return report


async def mount_developer_image(udid: str | None = None) -> dict:
    """挂载开发者镜像。**在进程内完成，不依赖任何外部 CLI。**

    上游的 `auto_mount` 自己按 iOS 版本分派（< 17 下载普通 DDI，>= 17 下载个性化
    DDI），所以这里不需要再写版本判断。

    为什么要做成 API 而不是让用户敲命令：打包分发的产物里**没有**
    `pymobiledevice3` CLI（PyInstaller 只产出一个 ios-location-lab 主程序，控制台脚本
    不在收集范围内），而第一版的使用说明和界面提示恰恰让用户去跑那个命令。
    结果就是：一台从没连过 Xcode 的手机，用户根本没有办法把镜像挂上去 ——
    这正是"换一台 iOS 18 的手机就连不上"的一个直接原因。
    """
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=udid, autopair=True), timeout=10.0
        )
    except TimeoutError:
        raise RuntimeError("连接手机超时。请解锁 iPhone 并重新插拔数据线后重试。") from None
    async with lockdown:
        product_version = (lockdown.all_values or {}).get("ProductVersion") or ""

        try:
            if compat.profile(product_version).tunnel:
                _repair_personalized_ddi_cache()
            async with asyncio.timeout(_MOUNT_TIMEOUT):
                await auto_mount(lockdown)
        except AlreadyMountedError:
            return {"mounted": True, "already": True, "product_version": product_version,
                    "message": "开发者镜像本来就已经挂载了。"}
        except DeveloperModeIsNotEnabledError:
            raise RuntimeError(
                "设备上的开发者模式没开，无法挂载开发者镜像。"
                "请在手机上进入 设置 → 隐私与安全性 → 开发者模式 打开（会重启一次）。"
            ) from None
        except DeveloperDiskImageNotFoundError:
            raise RuntimeError(
                "镜像仓库里没有与这台设备匹配的开发者镜像。"
                "通常是因为设备系统版本太新 —— 请升级本工具（它内置的下载地址会随之更新）。"
            ) from None
        except NoSuchBuildIdentityError:
            raise RuntimeError(
                "Apple 的签名服务里没有这台设备的构建标识，无法为它签名开发者镜像。"
                "请确认手机系统版本正常，然后重试。"
            ) from None
        except TimeoutError:
            raise RuntimeError(
                f"挂载开发者镜像超过 {_MOUNT_TIMEOUT:.0f} 秒未完成。"
                "镜像需要联网从 Apple 的仓库下载，请检查网络后重试。"
            ) from None
        except MessageNotSupportedError:
            raise RuntimeError(
                "这台设备不支持挂载开发者镜像所需的命令，可能是系统版本过旧。"
            ) from None
        except OSError as exc:
            raise RuntimeError(
                f"准备或下载开发者镜像失败（{_describe(exc)}）。"
                "请检查镜像缓存目录权限和网络连接后重试。"
            ) from None
        except PyMobileDevice3Exception as exc:
            if "DeviceLocked" in str(exc):
                raise RuntimeError(
                    "手机已锁定，无法接收开发者镜像。请解锁 iPhone、保持屏幕亮着，然后重新挂载。"
                ) from None
            raise RuntimeError(f"挂载开发者镜像失败：{_describe(exc)}") from exc

        return {"mounted": True, "already": False, "product_version": product_version,
                "message": "开发者镜像已挂载。"}
