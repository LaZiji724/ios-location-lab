"""
位置引擎的推进逻辑测试。

不需要真机：用一个假的 session 顶替，只验"下一帧位置怎么算"这部分纯数学。

分两组：
  * **几何类**（方向、距离、按时间推进）—— 把加速度调到极大，让速度曲线退化成匀速，
    这样测的是几何而不是手感，前提条件清晰。
  * **手感类**（加速、刹车、过弯减速、摇杆滑行）—— 用真实加速度值，直接验速度曲线。
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import engine as engine_module  # noqa: E402
from server.engine import PositionEngine  # noqa: E402
from server.geo import EARTH_RADIUS_M, distance_m  # noqa: E402
from server.route import RouteTrack  # noqa: E402

METERS_PER_DEG_LAT = math.pi * EARTH_RADIUS_M / 180.0

# 大到让"从静止加速到目标速度"在一帧内完成，于是速度曲线退化为匀速
NO_RAMP = 1e6


class FakeSession:
    """顶替 DeviceSession，只记录推了什么，不碰真设备。"""

    def __init__(self) -> None:
        self.pushed: list[tuple[float, float]] = []
        self.mode: str | None = None
        self.position: tuple[float, float] | None = None

    async def push_location(self, latitude: float, longitude: float) -> None:
        self.pushed.append((latitude, longitude))

    async def set_location(self, latitude: float, longitude: float) -> None:
        self.pushed.append((latitude, longitude))

    def note_mode(self, mode: str, position: tuple[float, float] | None) -> None:
        self.mode = mode
        self.position = position


class EngineTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeSession()
        self.engine = PositionEngine(self.fake)

    def arm_route_on(self, engine: PositionEngine, track: RouteTrack, speed: float, ramp: bool) -> None:
        """摆好路线模式状态，绕开 tick 循环的任务调度，保证测试可重复。

        ramp=False 时把当前速度直接设为目标速度（等价于恒定速度），
        用于几何类断言；ramp=True 时从静止起步，用于手感类断言。
        """
        engine._mode = "route"
        engine._track = track
        engine._position = track.start
        engine._speed = speed
        engine._current_speed = 0.0 if ramp else speed
        engine._travelled = 0.0
        engine._finished = False

    def arm_route(self, track: RouteTrack, speed: float, ramp: bool = False) -> None:
        self.arm_route_on(self.engine, track, speed, ramp)

    def arm_joystick(
        self, lat: float, lon: float, bearing: float, speed: float, active: bool, ramp: bool = False
    ) -> None:
        self.engine._mode = "joystick"
        self.engine._track = None
        self.engine._position = (lat, lon)
        self.engine._travelled = 0.0
        self.engine._current_speed = 0.0 if ramp else (speed if active else 0.0)
        self.engine._joystick.bearing = bearing
        self.engine._joystick.speed = speed
        self.engine._joystick.active = active

    def run_advance(self, seconds: float, steps: int = 1) -> None:
        for _ in range(steps):
            self.engine._advance(seconds / steps)


class TestRouteGeometry(EngineTestBase):
    """恒定速度下的几何正确性。"""

    def setUp(self) -> None:
        super().setUp()
        self.track = RouteTrack(points=[(0.0, 0.0), (0.0, 1.0)])  # 赤道上正东 1 度

    def test_恒定速度下一秒走速度那么远(self):
        with patch.object(engine_module.settings, "acceleration", NO_RAMP):
            self.arm_route(self.track, speed=10.0)
            self.engine._advance(1.0)
        self.assertAlmostEqual(self.engine._travelled, 10.0, places=6)

    def test_拆成多帧与一次走完结果相同(self):
        """按真实经过时间推进：10 帧各 0.1 秒 == 1 帧 1.0 秒。"""
        with patch.object(engine_module.settings, "acceleration", NO_RAMP):
            self.arm_route(self.track, speed=10.0)
            self.run_advance(1.0, steps=10)
            many = self.engine._position

            fresh = PositionEngine(FakeSession())
            self.arm_route_on(fresh, self.track, speed=10.0, ramp=False)
            fresh._advance(1.0)
            one = fresh._position

        self.assertAlmostEqual(many[0], one[0], places=9)
        self.assertAlmostEqual(many[1], one[1], places=9)

    def test_帧间隔变大会自动补偿(self):
        """某帧被拖慢到 2 秒，走的应是 2 秒的量，而不是 1 帧的量。"""
        with patch.object(engine_module.settings, "acceleration", NO_RAMP):
            self.arm_route(self.track, speed=10.0)
            self.engine._advance(0.1)
            self.engine._advance(2.0)
        self.assertAlmostEqual(self.engine._travelled, 21.0, places=6)

    def test_走的方向正确(self):
        """正东走 10 公里：纬度不变，经度增加。"""
        with patch.object(engine_module.settings, "acceleration", NO_RAMP):
            self.arm_route(self.track, speed=1000.0)
            self.engine._advance(10.0)
        lat, lon = self.engine._position
        self.assertAlmostEqual(lat, 0.0, places=9)
        self.assertAlmostEqual(lon, 10_000.0 / METERS_PER_DEG_LAT, places=6)


class TestRouteRamp(EngineTestBase):
    """加减速曲线。这是"像不像真的在移动"的关键，也是本轮改动的主体。"""

    def setUp(self) -> None:
        super().setUp()
        # 用长路线，避免终点刹车干扰起步阶段的断言
        self.track = RouteTrack(points=[(0.0, 0.0), (0.0, 5.0), (5.0, 5.0)])

    def test_从静止起步速度线性增长(self):
        accel = engine_module.settings.acceleration
        self.arm_route(self.track, speed=100.0, ramp=True)
        self.engine._advance(1.0)
        self.assertAlmostEqual(self.engine._current_speed, accel * 1.0, places=6)

    def test_加速不会超过目标速度(self):
        accel = engine_module.settings.acceleration
        self.arm_route(self.track, speed=3.0, ramp=True)
        # 走足够多步确保跨过"加到目标速度"的时刻
        for _ in range(int(6.0 / accel) + 10):
            self.engine._advance(0.05)
        self.assertLessEqual(self.engine._current_speed, 3.0 + 1e-9)

    def test_起步阶段走得比匀速慢(self):
        """同样是 1 秒，从静止起步走出的距离必须小于按目标速度算的距离。"""
        self.arm_route(self.track, speed=10.0, ramp=True)
        self.engine._advance(1.0)
        self.assertLess(self.engine._travelled, 10.0)
        self.assertGreater(self.engine._travelled, 0.0)

    def test_接近终点时会减速并最终停在终点(self):
        accel = engine_module.settings.acceleration
        track = RouteTrack(points=[(0.0, 0.0), (0.0, 0.002)])  # 约 222 米
        self.arm_route(track, speed=20.0, ramp=True)

        peak = 0.0
        for _ in range(4000):
            self.engine._advance(0.05)
            peak = max(peak, self.engine._current_speed)
            if self.engine._finished:
                break

        self.assertTrue(self.engine._finished, "应当到达终点")
        self.assertAlmostEqual(self.engine._travelled, track.total_length, places=6)
        # 峰值速度应明显低于目标，因为路线太短，还没加到 20 就得开始刹车
        self.assertLess(peak, 20.0, "短路线上不该跑到目标速度")
        self.assertAlmostEqual(self.engine._current_speed, 0.0, places=6)
        # 终点速度理论上不该超过 匀减速公式 给出的上限
        self.assertLessEqual(peak, math.sqrt(2 * accel * track.total_length) + 1e-6)

    def test_长路线上能加到目标速度(self):
        track = RouteTrack(points=[(0.0, 0.0), (0.0, 2.0)])  # 约 222 公里
        self.arm_route(track, speed=20.0, ramp=True)
        for _ in range(4000):
            self.engine._advance(0.05)
            if self.engine._current_speed >= 20.0 - 1e-9:
                break
        self.assertAlmostEqual(self.engine._current_speed, 20.0, places=6)

    def test_直角弯前会减速(self):
        """一条长直路接一个 90° 直角弯，过弯前速度必须被压下来。

        注意路线长度要留够加速距离：目标 25 m/s、加速度 1.2 m/s²，
        光加速到目标就要 260 米。
        """
        # 约 1 公里向东，再约 1 公里向北
        track = RouteTrack(points=[(0.0, 0.0), (0.0, 0.009), (0.009, 0.009)])
        self.arm_route(track, speed=25.0, ramp=True)

        corner_at = distance_m(0.0, 0.0, 0.0, 0.009)
        speeds_near_corner: list[float] = []

        for _ in range(8000):  # 400 秒，足够走完
            self.engine._advance(0.05)
            if 0 < corner_at - self.engine._travelled < 20.0:
                speeds_near_corner.append(self.engine._current_speed)
            if self.engine._travelled > corner_at + 20.0:
                break

        self.assertTrue(speeds_near_corner, "应当经过拐点附近")
        self.assertLess(
            min(speeds_near_corner),
            25.0 * 0.75,
            "直角弯前速度应被明显压低（不足目标速度的 75%）",
        )

    def test_缓弯不触发减速(self):
        """30° 的缓弯在阈值 45° 以下，不该减速 —— 否则路线稍微一弯就掉速，很假。"""
        track = RouteTrack(points=[(0.0, 0.0), (0.0, 0.02), (0.0115, 0.0372)])
        self.assertLess(track.turn_angle_at(500.0, 300.0), 45.0)  # 确认这条测试路线确实是缓弯
        self.assertAlmostEqual(track.turn_angle_at(500.0, 1.0), 0.0, places=6)  # 预判不到就不减速

    def test_直线路段不触发弯道减速(self):
        track = RouteTrack(points=[(0.0, 0.0), (0.0, 2.0)])
        self.assertAlmostEqual(track.turn_angle_at(1000.0, 50.0), 0.0, places=6)


class TestJoystick(EngineTestBase):
    def test_未按下且速度为0时位置不动(self):
        self.arm_joystick(39.9, 116.4, bearing=45.0, speed=10.0, active=False)
        self.engine._advance(5.0)
        self.assertEqual((39.9, 116.4), self.engine._position)

    def test_按下后朝正北移动(self):
        with patch.object(engine_module.settings, "acceleration", NO_RAMP):
            self.arm_joystick(0.0, 0.0, bearing=0.0, speed=10.0, active=True)
            self.engine._advance(1.0)
        lat, lon = self.engine._position
        self.assertAlmostEqual(lat, 10.0 / METERS_PER_DEG_LAT, places=6)
        self.assertAlmostEqual(lon, 0.0, places=9)

    def test_按下后朝正东移动(self):
        with patch.object(engine_module.settings, "acceleration", NO_RAMP):
            self.arm_joystick(0.0, 0.0, bearing=90.0, speed=10.0, active=True)
            self.engine._advance(1.0)
        lat, lon = self.engine._position
        self.assertAlmostEqual(lat, 0.0, places=9)
        self.assertAlmostEqual(lon, 10.0 / METERS_PER_DEG_LAT, places=6)

    def test_移动距离与推算一致(self):
        with patch.object(engine_module.settings, "acceleration", NO_RAMP):
            self.arm_joystick(39.907505, 116.391276, bearing=37.0, speed=3.0, active=True)
            start = self.engine._position
            self.engine._advance(4.0)
        self.assertAlmostEqual(distance_m(*start, *self.engine._position), 12.0, places=4)

    def test_松手后会滑行一段再停(self):
        """摇杆惯性：松手不是瞬停，而是按减速度滑行到 0。"""
        self.arm_joystick(39.907505, 116.391276, bearing=90.0, speed=10.0, active=True)
        # 先加速到接近目标速度
        for _ in range(200):
            self.engine._advance(0.05)
        speed_before = self.engine._current_speed
        self.assertGreater(speed_before, 1.0)

        self.engine.steer(active=False)
        position_at_release = self.engine._position
        for _ in range(200):
            self.engine._advance(0.05)

        coasted = distance_m(*position_at_release, *self.engine._position)
        self.assertGreater(coasted, 0.0, "松手后应当继续滑行一段")
        self.assertAlmostEqual(self.engine._current_speed, 0.0, places=6)

        # 滑行距离应接近 v²/(2×减速度) 的理论值（离散积分会有误差，放宽到 30%）
        decel = engine_module.settings.joystick_deceleration
        expected = speed_before**2 / (2 * decel)
        self.assertLess(abs(coasted - expected) / expected, 0.3, f"滑行 {coasted:.2f} 米，理论约 {expected:.2f} 米")

    def test_松手后不再前进一旦速度归零(self):
        self.arm_joystick(39.907505, 116.391276, bearing=90.0, speed=10.0, active=True)
        for _ in range(200):
            self.engine._advance(0.05)
        self.engine.steer(active=False)
        for _ in range(400):  # 足够停稳
            self.engine._advance(0.05)
        settled = self.engine._position
        for _ in range(100):
            self.engine._advance(0.05)
        self.assertEqual(settled, self.engine._position, "停稳后不该再动")

    def test_从未按下时不滑行(self):
        self.arm_joystick(39.9, 116.4, bearing=90.0, speed=10.0, active=False)
        for _ in range(50):
            self.engine._advance(0.05)
        self.assertEqual((39.9, 116.4), self.engine._position)

    def test_steer_会把方位角规范到0到360(self):
        self.engine.steer(bearing=450.0)
        self.assertAlmostEqual(self.engine._joystick.bearing, 90.0)
        self.engine.steer(bearing=-90.0)
        self.assertAlmostEqual(self.engine._joystick.bearing, 270.0)

    def test_steer_不接受负速度(self):
        self.engine.steer(speed=-5.0)
        self.assertEqual(self.engine._joystick.speed, 0.0)


class TestNoise(EngineTestBase):
    def test_默认关闭时下发位置等于内部位置(self):
        with patch.object(engine_module.settings, "noise_sigma_m", 0.0):
            self.engine._mode = "fixed"
            self.engine._position = (39.9, 116.4)
            self.assertEqual((39.9, 116.4), self.engine._reported_position())

    def test_开启后下发位置围绕内部位置抖动(self):
        with patch.object(engine_module.settings, "noise_sigma_m", 5.0):
            self.engine._position = (39.9, 116.4)
            samples = [self.engine._reported_position() for _ in range(400)]

        offsets = [distance_m(39.9, 116.4, *s) for s in samples]
        mean_offset = sum(offsets) / len(offsets)

        # 二维高斯抖动的平均偏移约为 1.25σ，这里只要求量级落在合理范围
        self.assertGreater(mean_offset, 2.0, "抖动幅度过小，噪声可能没生效")
        self.assertLess(mean_offset, 12.0, "抖动幅度过大，量级不对")
        # 至少要真的产生不同的点，而不是每次都一样
        self.assertGreater(len({(round(s[0], 9), round(s[1], 9)) for s in samples}), 300)

    def test_噪声不影响内部位置与里程(self):
        """抖动只加在下发值上；内部位置若被污染，路程统计会随噪声漂移。"""
        track = RouteTrack(points=[(0.0, 0.0), (0.0, 1.0)])
        with patch.object(engine_module.settings, "acceleration", NO_RAMP):
            with patch.object(engine_module.settings, "noise_sigma_m", 10.0):
                self.arm_route(track, speed=10.0)
                self.engine._advance(10.0)
                travelled = self.engine._travelled
                snapped = self.engine._position
                reported = [self.engine._reported_position() for _ in range(20)]

        self.assertAlmostEqual(travelled, 100.0, places=6)
        self.assertAlmostEqual(snapped[0], 0.0, places=9)
        self.assertAlmostEqual(snapped[1], 100.0 / METERS_PER_DEG_LAT, places=6)
        # 下发值应各有不同，但都不该离内部位置太远
        for point in reported:
            self.assertLess(distance_m(*snapped, *point), 60.0)


class TestModeReporting(unittest.IsolatedAsyncioTestCase):
    """引擎设的模式必须真的反映到会话上。

    这条曾经挂过：set_fixed / start_joystick 里调了 session.set_location()，
    而它会顺手把会话模式标成 "fixed" —— 于是摇杆模式在界面上显示成"固定坐标"，
    引擎内部却在按摇杆推点，两边对不上。
    """

    async def asyncSetUp(self) -> None:
        self.fake = FakeSession()
        self.engine = PositionEngine(self.fake)

    async def asyncTearDown(self) -> None:
        await self.engine.stop()

    async def test_固定点模式上报为fixed(self):
        await self.engine.set_fixed(39.907505, 116.391276)
        self.assertEqual("fixed", self.fake.mode)
        self.assertEqual((39.907505, 116.391276), self.fake.position)

    async def test_摇杆模式不会被覆盖成fixed(self):
        await self.engine.start_joystick(39.907505, 116.391276, 5.0)
        self.assertEqual("joystick", self.fake.mode, "start_joystick 后会话模式必须是 joystick")

    async def test_固定点切到摇杆时模式跟着变(self):
        await self.engine.set_fixed(39.9, 116.4)
        self.assertEqual("fixed", self.fake.mode)
        await self.engine.start_joystick(39.9, 116.4, 5.0)
        self.assertEqual("joystick", self.fake.mode)

    async def test_停止后回到idle(self):
        await self.engine.set_fixed(39.9, 116.4)
        await self.engine.stop()
        self.assertEqual("idle", self.engine.mode)


class TestEngineState(unittest.TestCase):
    def test_固定点模式不推进(self):
        fake = FakeSession()
        engine = PositionEngine(fake)
        engine._mode = "fixed"
        engine._position = (39.9, 116.4)
        engine._advance(99.0)
        self.assertEqual((39.9, 116.4), engine._position)
        self.assertEqual(0.0, engine._current_speed)

    def test_初始为未运行状态(self):
        self.assertFalse(PositionEngine(FakeSession()).running)

    def test_初始速度为零(self):
        self.assertEqual(0.0, PositionEngine(FakeSession()).progress()["current_speed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
