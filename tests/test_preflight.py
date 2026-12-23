"""
前置条件体检的测试。

不需要真机：usbmux / lockdown / 镜像服务全部用假的顶替。

这里面有两条**特别重要的回归测试**：

1. `MobileImageMounterService` 必须被当作异步上下文管理器使用。曾经写成
   `await MobileImageMounterService(lockdown).copy_devices()`，从没进入上下文 ——
   服务连接开了就再也不关，每次体检泄漏一个。泄漏两次之后设备连接槽位耗尽，
   之后所有调用永久挂起（3 秒超时都不管用，因为卡在设备侧）。
   症状极具迷惑性："体检前两次正常，第三次开始一直转圈"，查了很久。

2. **判断"镜像挂没挂上"不能认死某个键名。** 曾经认的是
   `PersonalizedImageType == "DeveloperDiskImage" and IsMounted`，而 `IsMounted`
   这个键在 pymobiledevice3 全源码里一次都没出现过 —— 设备返回的条目结构本来就
   随 iOS 版本变化。结果就是"一台手机完美适配、换一台就连不上"。
   下面用几组不同版本风格的条目把这个行为钉死。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import preflight  # noqa: E402
from pymobiledevice3.exceptions import (  # noqa: E402
    ConnectionFailedToUsbmuxdError,
    MessageNotSupportedError,
)


class FakeDevice:
    def __init__(self, serial: str = "FAKE-UDID") -> None:
        self.serial = serial
        self.connection_type = "USB"


class FakeLockdown:
    """假的 lockdown 客户端。"""

    def __init__(self, developer_mode: bool = True, product_version: str = "27.0") -> None:
        self.all_values = {
            "DeviceName": "测试机",
            "ProductType": "iPhone17,2",
            "ProductVersion": product_version,
            "BuildVersion": "24A5390f",
        }
        self.udid = "FAKE-UDID"
        self._developer_mode = developer_mode
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False

    async def get_developer_mode_status(self) -> bool:
        return self._developer_mode


# 不同 iOS 版本风格的 CopyDevices 条目。**这就是"换台手机就连不上"的现场**：
# 键名、取值、挂载点写法都不一样，只有宽松匹配才能全部认出来。
ENTRIES_IOS27 = [
    {"PersonalizedImageType": "DeveloperDiskImage", "IsMounted": True,
     "PersonalizedImageVersion": "642.4"},
]
ENTRIES_DISK_IMAGE_TYPE = [
    # 上游 is_image_mounted 认的就是这个键，且**根本没有 IsMounted**
    {"DiskImageType": "Personalized", "ImageSignature": b"\x01\x02\x03"},
]
ENTRIES_MOUNT_PATH_ONLY = [
    # 只报挂载点，连类型字段都没有
    {"MountPath": "/System/Developer", "ImageSignature": b"\x04\x05"},
]
ENTRIES_EMPTY: list[dict] = []


def make_fake_mounter(*, images=None, mounted: bool = True,
                      copy_error: Exception | None = None,
                      lookup_error: Exception | None = None):
    """造一个假的 mounter 类，记录是否被当作上下文管理器使用。"""

    class FakeMounter:
        IMAGE_TYPE = "Personalized"
        instances: list = []

        def __init__(self, lockdown) -> None:
            self.lockdown = lockdown
            self.entered = False
            self.exited = False
            self.images = images if images is not None else ENTRIES_IOS27
            FakeMounter.instances.append(self)

        async def __aenter__(self):
            self.entered = True
            return self

        async def __aexit__(self, *exc):
            self.exited = True
            return False

        async def is_image_mounted(self, image_type):
            if lookup_error is not None:
                raise lookup_error
            return mounted

        async def copy_devices(self):
            if copy_error is not None:
                raise copy_error
            return self.images

    return FakeMounter


def patch_usbmux(devices):
    async def fake_list(_address=None):
        return devices

    return patch.object(preflight.usbmux, "list_devices", fake_list)


def patch_lockdown(lockdown):
    async def fake_create(**_kwargs):
        return lockdown

    return patch.object(preflight, "create_using_usbmux", fake_create)


class TestPreflight(unittest.TestCase):
    def collect(self, devices=None, lockdown=None, mounter=None):
        devices = devices if devices is not None else [FakeDevice()]
        lockdown = lockdown or FakeLockdown()
        mounter = mounter or make_fake_mounter()
        with patch_usbmux(devices), patch_lockdown(lockdown):
            with patch.object(preflight, "mounter_class_for", lambda _pv: mounter):
                return asyncio.run(preflight.collect()), mounter

    # ---------- 四道关卡 ----------

    def test_全部通过(self):
        report, _ = self.collect()
        self.assertTrue(report.ready)
        self.assertTrue(report.paired)
        self.assertIs(True, report.developer_mode)
        self.assertIs(True, report.image_mounted)
        self.assertEqual("642.4", report.image_version)
        self.assertEqual({}, report.problems)

    def test_没有设备(self):
        report, _ = self.collect(devices=[])
        self.assertFalse(report.ready)
        self.assertIn("device", report.problems)

    def test_macOS_usbmux不可用时给出系统原生排查指引(self):

        async def boom(_address=None):
            raise ConnectionFailedToUsbmuxdError

        with patch.object(preflight.usbmux, "list_devices", boom):
            report = asyncio.run(preflight.collect())

        message = report.problems["device"]
        self.assertIn("macOS", message)
        self.assertIn("Finder", message)
        self.assertIn("信任", message)
        self.assertNotIn("iTunes", message, "macOS 不需要 Windows 驱动")
        self.assertNotIn("usbmux", message.lower(), "别把底层术语甩给用户")

    def test_开发者模式未开(self):
        report, _ = self.collect(lockdown=FakeLockdown(developer_mode=False))
        self.assertIs(False, report.developer_mode)
        self.assertFalse(report.ready)
        self.assertIn("设置", report.problems["developer_mode"])

    def test_镜像未挂载(self):
        report, _ = self.collect(mounter=make_fake_mounter(images=ENTRIES_EMPTY, mounted=False))
        self.assertIs(False, report.image_mounted)
        self.assertFalse(report.ready)
        # 提示必须指向**程序里真实存在的**做法。第一版让用户去跑
        # `pymobiledevice3 mounter auto-mount`，而打包产物里根本没有那个 exe。
        self.assertIn("挂载开发者镜像", report.problems["image"])

    # ---------- 回归：跨版本的镜像判定 ----------

    def test_只有DiskImageType键也能认出已挂载(self):
        """上游判断挂载用的就是 DiskImageType，且条目里没有 IsMounted。"""
        report, _ = self.collect(mounter=make_fake_mounter(images=ENTRIES_DISK_IMAGE_TYPE))
        self.assertIs(True, report.image_mounted)
        self.assertTrue(report.ready)

    def test_只报挂载点也能认出已挂载(self):
        report, _ = self.collect(mounter=make_fake_mounter(images=ENTRIES_MOUNT_PATH_ONLY))
        self.assertIs(True, report.image_mounted)

    def test_查询命令不支持时不判定为未挂载(self):
        """查不动 ≠ 没挂。硬判成 False 会拦住一台本来能用的设备。

        这是取舍：漏判（误报未挂载）会挡住可用设备，误判（放行）只是让连接去试，
        试不通时 device.py 会给出带服务名的明确报错。两个方向代价不对称。
        """
        report, _ = self.collect(
            mounter=make_fake_mounter(
                images=ENTRIES_EMPTY,
                mounted=False,
                copy_error=MessageNotSupportedError(),
                lookup_error=MessageNotSupportedError(),
            )
        )
        self.assertIsNone(report.image_mounted)
        self.assertNotIn("image", report.problems, "判定不了就不该拦住用户")
        self.assertTrue(report.ready)

    def test_镜像条目被压成可序列化的形式(self):
        """原始条目里有 bytes，直接进 API 响应会序列化失败。"""
        report, _ = self.collect(mounter=make_fake_mounter(images=ENTRIES_DISK_IMAGE_TYPE))
        self.assertEqual(1, len(report.image_entries))
        entry = report.image_entries[0]
        self.assertEqual("Personalized", entry["DiskImageType"])
        self.assertIsInstance(entry["ImageSignature"], str)
        import json

        json.dumps(report.model_dump())  # 不该抛

    # ---------- 回归：上下文管理器 ----------

    def test_镜像服务必须被当作上下文管理器使用(self):
        """不进入上下文就会泄漏设备连接，泄漏两次后所有调用永久挂起。

        这个 bug 真机实测踩到过，症状是"体检前两次正常、第三次开始转圈"。
        """
        _, mounter = self.collect()
        self.assertEqual(1, len(mounter.instances))

        instance = mounter.instances[0]
        self.assertTrue(instance.entered, "mounter 必须用 async with 进入")
        self.assertTrue(instance.exited, "退出时必须释放，否则连接会泄漏")

    # ---------- 版本适配 ----------

    def test_设备信息被填进报告(self):
        report, _ = self.collect()
        device = report.devices[0]
        self.assertEqual("测试机", device.name)
        self.assertEqual("27.0", device.product_version)
        self.assertEqual("FAKE-UDID", report.selected_udid)

    def test_报告里带上通道方案(self):
        report, _ = self.collect()
        self.assertEqual("27.0", report.product_version)
        self.assertEqual("dvt", report.channel)
        self.assertIn("RSD", report.channel_label)

    def test_低版本设备走lockdown通道(self):
        """iOS 16 上不该出现"需要隧道"的判断 —— 那条路在 17 以下不存在。"""
        report, _ = self.collect(lockdown=FakeLockdown(product_version="16.7.10"))
        self.assertEqual("legacy", report.channel)
        self.assertIn("lockdown", report.channel_label)

    def test_低版本设备用Developer镜像类型(self):
        seen: list[str] = []

        class Recorder(make_fake_mounter()):
            IMAGE_TYPE = "Developer"

        def factory(product_version):
            seen.append(product_version)
            return Recorder

        lockdown = FakeLockdown(product_version="16.7.10")
        with patch_usbmux([FakeDevice()]), patch_lockdown(lockdown):
            with patch.object(preflight, "mounter_class_for", factory):
                asyncio.run(preflight.collect())

        self.assertEqual(["16.7.10"], seen)


class TestMounterSelection(unittest.TestCase):
    """版本 → mounter 的分派规则必须与上游 auto_mount 一致。"""

    def test_现代版本用个性化镜像(self):
        from pymobiledevice3.services.mobile_image_mounter import PersonalizedImageMounter

        self.assertIs(PersonalizedImageMounter, preflight.mounter_class_for("27.0"))
        self.assertIs(PersonalizedImageMounter, preflight.mounter_class_for("18.7.8"))
        self.assertIs(PersonalizedImageMounter, preflight.mounter_class_for("17.0"))

    def test_低版本用普通开发者镜像(self):
        from pymobiledevice3.services.mobile_image_mounter import DeveloperDiskImageMounter

        self.assertIs(DeveloperDiskImageMounter, preflight.mounter_class_for("16.7"))
        self.assertIs(DeveloperDiskImageMounter, preflight.mounter_class_for("15.8.3"))


class TestDescribe(unittest.TestCase):
    def test_空消息退回类名(self):
        """设备中途掉线时底层异常往往没有消息，只显示一个冒号毫无帮助。"""

        class SomeError(Exception):
            pass

        self.assertEqual("SomeError", preflight._describe(SomeError()))

    def test_掉线类异常给出人话(self):
        class DeviceDisconnectedError(Exception):
            pass

        self.assertIn("断开", preflight._describe(DeviceDisconnectedError()))

    def test_有消息就用消息(self):
        self.assertEqual("具体原因", preflight._describe(Exception("具体原因")))


class TestDdiCacheRepair(unittest.TestCase):
    def test_不可写缓存被复制到用户可写目录(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            cache = home / "Xcode_iOS_DDI_Personalized"
            cache.mkdir()
            for name in ("Image.dmg", "BuildManifest.plist", "Image.trustcache"):
                (cache / name).write_bytes(name.encode())

            with patch.object(preflight, "get_home_folder", return_value=home):
                with patch.object(preflight.os, "access", return_value=False):
                    preflight._repair_personalized_ddi_cache()

            self.assertEqual(b"Image.dmg", (cache / "Image.dmg").read_bytes())
            self.assertTrue(preflight.os.access(cache / "Image.dmg", preflight.os.W_OK))
            self.assertEqual(1, len(list(home.glob("Xcode_iOS_DDI_Personalized.root-backup-*"))))


if __name__ == "__main__":
    unittest.main(verbosity=2)
