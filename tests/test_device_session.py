"""
DeviceSession 的状态跟踪测试。

不需要真机：这里只测会话对象自身的状态记录逻辑。
存在的直接原因是踩过一个坑 —— clear_location() 传 None 想清空坐标，
却被 note_mode() 里 `if location is not None` 的守卫静默忽略，
状态接口于是一直回显上一个坐标。这个测试把该行为钉死。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.device import DeviceSession  # noqa: E402


class TestSessionState(unittest.TestCase):
    def setUp(self) -> None:
        self.session = DeviceSession()

    def test_初始状态为空(self):
        self.assertFalse(self.session.connected)
        self.assertEqual("idle", self.session.mode)
        self.assertIsNone(self.session.last_location)

    def test_记录固定坐标(self):
        self.session.note_mode("fixed", (39.907505, 116.391276))
        self.assertEqual("fixed", self.session.mode)
        self.assertEqual((39.907505, 116.391276), self.session.last_location)

    def test_传None必须清空坐标(self):
        """这条是回归测试：None 表示"清空"，不是"不改动"。"""
        self.session.note_mode("fixed", (39.907505, 116.391276))
        self.session.note_mode("idle", None)
        self.assertEqual("idle", self.session.mode)
        self.assertIsNone(self.session.last_location, "传 None 时必须清空，不能保留旧坐标")

    def test_模式切换每次都会覆盖坐标(self):
        """连续推点时，坐标必须跟着最新一次更新，不能停在第一次。"""
        self.session.note_mode("joystick", (1.0, 1.0))
        self.session.note_mode("joystick", (2.0, 2.0))
        self.assertEqual((2.0, 2.0), self.session.last_location)

    def test_未连接时会话不可用(self):
        self.assertFalse(self.session.connected)

    def test_断开一个本就未连接的会话是安全的(self):
        """disconnect() 应当幂等 —— 前端可能重复点，不该抛异常。"""
        import asyncio

        asyncio.run(self.session.disconnect())
        asyncio.run(self.session.disconnect())
        self.assertFalse(self.session.connected)


# ---------- 版本自适应的通道选择 ----------
#
# 定位通道随 iOS 版本走两条完全不同的路（iOS 17+ 走隧道 + DVT，更早走 lockdown
# 直连）。第一版只写了前者，于是"iOS 27 能连、换台 iOS 18 就不行"。
# 下面把选路、以及"选错时给什么提示"钉死。


class FakeLockdown:
    def __init__(self, product_version: str = "27.0", udid: str = "FAKE-UDID") -> None:
        self.all_values = {"ProductVersion": product_version, "DeviceName": "测试机"}
        self.udid = udid
        self.closed = False
        self.entered = False

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *exc):
        return False


class FakeContext:
    """通用的假异步上下文管理器，记录自己被用过。"""

    used: list = []

    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.entered = False
        type(self).used.append(self)

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *exc):
        return False


class FakeRsd(FakeContext):
    def __init__(self, serial=None, **kwargs) -> None:
        super().__init__(serial)
        self.product_version = "27.0"
        self.udid = "FAKE-UDID"
        self.peer_info = {
            "Services": {
                "com.apple.instruments.dtservicehub": {"Port": 1234},
                "com.apple.mobile.mobile_image_mounter.shim.remote": {"Port": 1235},
            }
        }


class FakeLegacySimulator:
    used: list = []

    def __init__(self, lockdown) -> None:
        self.lockdown = lockdown
        type(self).used.append(self)

    async def set(self, latitude, longitude) -> None:
        self.last_set = (latitude, longitude)

    async def clear(self) -> None:
        self.cleared = True


def patch_connect(fake_lockdown, *, rsd=None, dvt=None):
    """把 connect() 会用到的四五个接缝一起换掉。"""
    from contextlib import ExitStack

    from unittest.mock import patch

    from server import device as device_module

    stack = ExitStack()

    async def fake_create(**_kwargs):
        return fake_lockdown

    stack.enter_context(patch.object(device_module, "create_using_usbmux", fake_create))
    stack.enter_context(patch.object(device_module, "PreferredRsdTunnel", rsd or FakeRsd))
    stack.enter_context(patch.object(device_module, "DvtProvider", dvt or FakeContext))
    stack.enter_context(patch.object(device_module, "LocationSimulation", FakeContext))
    stack.enter_context(patch.object(device_module, "DtSimulateLocation", FakeLegacySimulator))
    return stack


class SessionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        import asyncio

        self.asyncio = asyncio
        self.session = DeviceSession()
        FakeContext.used = []
        FakeLegacySimulator.used = []

    def connect(self, product_version: str, **kwargs):
        lockdown = FakeLockdown(product_version=product_version)
        with patch_connect(lockdown, **kwargs):
            self.asyncio.run(self.session.connect())
        return lockdown


class TestChannelSelection(SessionTestBase):

    def test_iOS27走隧道加DVT通道(self):
        self.connect("27.0")
        self.assertTrue(self.session.connected)
        self.assertEqual("dvt", self.session.channel)
        self.assertTrue(FakeRsd.used and FakeRsd.used[0].entered, "应当建隧道")
        self.assertEqual([], FakeLegacySimulator.used, "iOS 17+ 不该用 legacy 定位服务")

    def test_iOS18走同一条现代通道(self):
        """18 和 27 是同一条路 —— 这正是"换台手机连不上"时最该先确认的事。"""
        self.connect("18.7.8")
        self.assertEqual("dvt", self.session.channel)

    def test_iOS16走lockdown直连(self):
        lockdown = self.connect("16.7.10")
        self.assertEqual("legacy", self.session.channel)
        self.assertEqual(1, len(FakeLegacySimulator.used), "低版本应当用 dt.simulatelocation")
        self.assertEqual([], FakeContext.used, "低版本不需要隧道")
        self.assertTrue(lockdown.entered, "低版本要留着 lockdown，它本身就是定位服务的入口")

    def test_现代通道会关掉探测用的lockdown(self):
        """设备侧连接槽位是稀缺资源，会话期间只该占隧道那一条。"""
        lockdown = self.connect("27.0")
        self.assertTrue(lockdown.closed, "走隧道后探测用的 lockdown 必须关掉")
        self.assertFalse(lockdown.entered, "不该把它留在上下文栈里")

    def test_隧道里没有DVT服务时给出可操作提示(self):
        """这是 iOS 18 那类"连不上"最可能的落点，报错必须说清下一步做什么。"""
        from pymobiledevice3.exceptions import InvalidServiceError

        class NoServiceRsd(FakeRsd):
            def __init__(self, serial=None, **kwargs):
                super().__init__(serial)
                self.peer_info = {"Services": {"com.apple.something.else": {"Port": 1}}}

        class FailingDvt:
            def __init__(self, rsd) -> None:
                pass

            async def __aenter__(self):
                raise InvalidServiceError("No such service", "FAKE-UDID", "18.7.8")

            async def __aexit__(self, *exc):
                return False

        with self.assertRaises(RuntimeError) as caught:
            self.connect("18.7.8", rsd=NoServiceRsd, dvt=FailingDvt)

        message = str(caught.exception)
        self.assertIn("dtservicehub", message, "要把缺失的服务名报出来")
        self.assertIn("开发者镜像", message, "要指出最可能的原因")
        self.assertIn("挂载", message, "要给出下一步动作")
        self.assertFalse(self.session.connected, "失败后不该留下半个会话")

    def test_服务在但握手失败时提示另一条路(self):
        from pymobiledevice3.exceptions import InvalidServiceError

        class FailingDvt:
            def __init__(self, rsd) -> None:
                pass

            async def __aenter__(self):
                raise InvalidServiceError("handshake failed", "FAKE-UDID", "27.0")

            async def __aexit__(self, *exc):
                return False

        with self.assertRaises(RuntimeError) as caught:
            self.connect("27.0", dvt=FailingDvt)

        message = str(caught.exception)
        self.assertIn("握手失败", message)
        self.assertNotIn("服务列表里没有", message, "服务在，就不该说它不在")

    def test_describe报出关键服务在不在(self):
        self.connect("27.0")
        described = self.session.describe()
        self.assertEqual("27.0", described["product_version"])
        self.assertEqual("dvt", described["channel"])
        self.assertTrue(described["services"]["dvt_hub"])
        self.assertTrue(described["services"]["image_mounter"])
        self.assertFalse(described["services"]["legacy_location"])
        self.assertGreaterEqual(described["service_count"], 2)

class FakeUsbmuxDevice:
    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.connection_type = "USB"


class TestSessionLiveness(SessionTestBase):
    """会话存活核对。

    这一组回归的是真机上最难受的一种失败：手机被拔掉后，隧道和 DVT 通道**不会**
    主动报错，只是变成"死的"。于是状态接口一直说"已连接"，而「连接设备」按钮在
    connected 为真时是**禁用**的 —— 用户既连不上新手机，界面也看不出任何原因，
    任何操作都报 "Channel is closed"。表现就是"怎么都不行"。
    """

    def patch_devices(self, serials):
        from unittest.mock import patch

        from server import device as device_module

        async def fake_list(_address=None):
            return [FakeUsbmuxDevice(serial) for serial in serials]

        return patch.object(device_module.usbmux, "list_devices", fake_list)

    def test_未连接时不算存活(self):
        self.assertFalse(self.asyncio.run(self.session.ensure_alive()))

    def test_设备还在就认为存活(self):
        self.connect("18.7.8")
        with self.patch_devices(["FAKE-UDID"]):
            self.assertTrue(self.asyncio.run(self.session.ensure_alive()))
        self.assertTrue(self.session.connected, "不该误杀一个正常会话")

    def test_设备不在了就作废会话(self):
        self.connect("18.7.8")
        with self.patch_devices([]):
            self.assertFalse(self.asyncio.run(self.session.ensure_alive()))
        self.assertFalse(self.session.connected, "拔掉的设备必须让会话作废，否则按钮是灰的")
        self.assertIsNone(self.session.channel)

    def test_换成另一台设备也算不在(self):
        self.connect("18.7.8")
        with self.patch_devices(["SOME-OTHER-UDID"]):
            self.assertFalse(self.asyncio.run(self.session.ensure_alive()))

    def test_枚举失败时不误杀会话(self):
        """查不动不代表设备没了 —— 宁可留着会话，也不要因为一次枚举失败就断掉
        用户正在用的连接。"""
        from unittest.mock import patch

        from server import device as device_module

        async def boom(_address=None):
            raise OSError("usbmux 暂时没响应")

        self.connect("18.7.8")
        with patch.object(device_module.usbmux, "list_devices", boom):
            self.assertTrue(self.asyncio.run(self.session.ensure_alive()))
        self.assertTrue(self.session.connected)

    def test_推点时通道已死会作废会话(self):
        from pymobiledevice3.exceptions import ConnectionTerminatedError

        self.connect("18.7.8")

        class DeadChannel:
            async def set(self, latitude, longitude):
                raise ConnectionTerminatedError("Channel is closed")

            async def clear(self):
                raise ConnectionTerminatedError("Channel is closed")

        self.session._channel = DeadChannel()

        with self.assertRaises(ConnectionTerminatedError):
            self.asyncio.run(self.session.push_location(1.0, 2.0))

        self.assertFalse(
            self.session.connected,
            "死通道必须把会话作废，否则界面会一直显示已连接、连接按钮一直是灰的",
        )

    def test_清除定位时通道已死也会作废会话(self):
        from pymobiledevice3.exceptions import ConnectionTerminatedError

        self.connect("18.7.8")

        class DeadChannel:
            async def set(self, latitude, longitude):
                raise ConnectionTerminatedError("Channel is closed")

            async def clear(self):
                raise ConnectionTerminatedError("Channel is closed")

        self.session._channel = DeadChannel()

        with self.assertRaises(ConnectionTerminatedError):
            self.asyncio.run(self.session.clear_location())
        self.assertFalse(self.session.connected)

    def test_断开后回到未连接(self):
        self.connect("27.0")
        self.asyncio.run(self.session.disconnect())
        self.assertFalse(self.session.connected)
        self.assertIsNone(self.session.channel)


if __name__ == "__main__":
    unittest.main(verbosity=2)
