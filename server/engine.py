"""
位置引擎 —— 唯一往设备推坐标的地方。

固定点、路线回放、摇杆三种模式**共用同一个 tick 循环**。之所以不各写一套，
是因为三种模式的差别只有"下一帧位置怎么算"这一点；分成三套的话，
节流、错误处理、轨迹记录、断线停摆这些逻辑要重复三遍，迟早改漏一处。

两个关键设计：

1. **按真实经过时间推进，不按 tick 数累加。** 每帧算出距上一帧的真实秒数 dt，
   再用 速度×dt 推距离。这样即使某一帧因为网络抖动被拖慢或跳过，
   走出的总路程依然对得上时间，不会"走短"。

2. **背压靠 await 天然形成。** `set()` 在 DTX 上要等设备回复，所以循环本身
   跑不快于一次往返（实测中位 45.9 ms）。不需要额外的"上一帧没回就跳过"逻辑 ——
   await 已经保证了这一点，而 dt 会自然变大来补偿。
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .config import settings
from .device import session
from .geo import offset_position
from .route import RouteTrack

if TYPE_CHECKING:
    from .device import DeviceSession

logger = logging.getLogger(__name__)

# 轨迹记录上限。20 Hz 下约 16 分钟，够用且不会无限占内存。
_MAX_HISTORY = 20000

# 每度纬线的长度（米），用于把米换算成度
_METERS_PER_DEG_LAT = 111194.9

# 刹车阶段速度按 v=√(2as) 收敛到 0，是渐近的（永远到不了）。
# 剩最后这么点距离就直接判定到达终点，否则会以极低速度磨很久。
_FINISH_EPSILON_M = 0.3


def _approach(current: float, target: float, max_delta: float) -> float:
    """让 current 每次最多变化 max_delta 地逼近 target。"""
    if target >= current:
        return min(target, current + max_delta)
    return max(target, current - max_delta)


@dataclass
class JoystickState:
    """摇杆输入。由前端通过 WebSocket 持续更新。"""

    bearing: float = 0.0  # 真北起算顺时针，0=正北
    speed: float = 1.4  # 米/秒
    active: bool = False  # 是否按住


class PositionEngine:
    def __init__(self, session: "DeviceSession") -> None:
        self._session = session
        self._interval = 1.0 / settings.tick_hz

        self._task: asyncio.Task | None = None
        self._mode = "idle"

        self._position: tuple[float, float] | None = None
        self._track: RouteTrack | None = None
        self._travelled = 0.0
        self._speed = 1.4  # 目标速度（用户设定）
        self._current_speed = 0.0  # 实际速度，受加减速限制，逐步逼近目标
        self._joystick = JoystickState()

        self._history: list[tuple[float, float]] = []
        self._subscribers: set[asyncio.Queue] = set()
        self._finished = False

    # ---------- 状态 ----------

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def position(self) -> tuple[float, float] | None:
        return self._position

    @property
    def history(self) -> list[tuple[float, float]]:
        return self._history

    def progress(self) -> dict:
        """路线模式下回报进度，供前端画进度条。"""
        return {
            "travelled": self._travelled,
            "total": self._track.total_length if self._track else None,
            "finished": self._finished,
            "bearing": self._joystick.bearing,
            "speed": self._speed,  # 用户设定的目标速度
            "current_speed": self._current_speed,  # 实际速度，含加减速
        }

    # ---------- 订阅（WebSocket 广播用） ----------

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=64)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def _publish(self, payload: dict) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                # 前端消费不过来就丢帧，绝不阻塞推点循环
                pass

    # ---------- 模式启动 ----------

    async def set_fixed(self, latitude: float, longitude: float) -> None:
        """固定在一点，不起 tick 循环。"""
        await self._stop_task()
        self._mode = "fixed"
        self._position = (latitude, longitude)
        self._track = None
        self._current_speed = 0.0
        self._joystick.active = False
        self._history = [(latitude, longitude)]
        self._finished = False

        # 用 push_location 而不是 set_location：后者会把会话模式改写成 "fixed"，
        # 而模式该由引擎自己说了算。引擎是唯一的推点方，模式也归它管。
        await self._session.push_location(latitude, longitude)
        self._session.note_mode(self._mode, self._position)
        self._publish(self._tick_payload())

    async def play_route(self, track: RouteTrack, speed: float) -> None:
        """沿路线前进。速度受加减速与弯道限制，不会一上来就是设定速度。"""
        await self._stop_task()
        self._mode = "route"
        self._track = track
        self._travelled = 0.0
        self._speed = speed
        self._current_speed = 0.0  # 从静止起步
        self._joystick.active = False
        self._position = track.start
        self._history = [track.start]
        self._finished = False

        self._task = asyncio.create_task(self._tick_loop(), name="engine-route")
        logger.info(
            "开始回放路线「%s」：全长 %.0f 米，目标速度 %.1f m/s，加减速 %.1f m/s²",
            track.name,
            track.total_length,
            speed,
            settings.acceleration,
        )

    async def start_joystick(self, latitude: float, longitude: float, speed: float) -> None:
        """从当前点起用摇杆控制方向。"""
        await self._stop_task()
        self._mode = "joystick"
        self._position = (latitude, longitude)
        self._track = None
        self._speed = speed
        self._current_speed = 0.0
        self._joystick = JoystickState(bearing=self._joystick.bearing, speed=speed, active=False)
        self._history = [(latitude, longitude)]
        self._finished = False

        # 同上：必须用 push_location，否则会把刚设好的 "joystick" 模式覆盖成 "fixed"
        await self._session.push_location(latitude, longitude)
        self._session.note_mode(self._mode, self._position)
        self._publish(self._tick_payload())

        self._task = asyncio.create_task(self._tick_loop(), name="engine-joystick")
        logger.info("摇杆模式就绪，起点 %.6f, %.6f", latitude, longitude)

    # ---------- 摇杆输入 ----------

    def steer(self, bearing: float | None = None, speed: float | None = None, active: bool | None = None) -> None:
        """更新摇杆输入。同步方法，前端每帧调一次，不能等锁。"""
        if bearing is not None:
            self._joystick.bearing = bearing % 360.0
        if speed is not None:
            self._joystick.speed = max(0.0, speed)
        if active is not None:
            self._joystick.active = active

    def set_tick_hz(self, hz: float) -> None:
        """改变推点频率。

        只改间隔即可 —— 正在跑的 tick 循环每帧都会读 self._interval，
        下一帧就生效，不需要重启任务。上限由 device 侧决定（本机实测 30.8 Hz）。
        """
        self._interval = 1.0 / max(1.0, min(30.0, hz))

    # ---------- 停止 ----------

    async def stop(self) -> None:
        """停止推点并清除模拟定位。"""
        await self._stop_task()
        self._mode = "idle"
        self._position = None
        self._track = None
        self._travelled = 0.0
        self._current_speed = 0.0
        self._joystick.active = False
        self._finished = False
        self._publish({"type": "stopped"})

    async def _stop_task(self) -> None:
        if self._task is None:
            return
        task, self._task = self._task, None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - 停任务时的异常不该扩散出去
            logger.warning("停止推点循环时出错", exc_info=True)

    # ---------- tick 循环 ----------

    async def _tick_loop(self) -> None:
        last = time.perf_counter()
        try:
            while True:
                started = time.perf_counter()
                dt = started - last
                last = started

                self._advance(dt)

                if self._position is None:
                    break

                # 推给设备的是"上报位置"，可能带轨迹噪声；内部位置始终精确
                await self._session.push_location(*self._reported_position())
                self._session.note_mode(self._mode, self._position)

                self._history.append(self._position)
                if len(self._history) > _MAX_HISTORY:
                    del self._history[: len(self._history) - _MAX_HISTORY]

                self._publish(self._tick_payload())

                if self._finished:
                    logger.info("路线回放结束，共行进 %.0f 米", self._travelled)
                    break

                # 扣掉本帧实际耗时，让推点尽量贴住目标频率。
                # 若 set() 比间隔还慢，这里为 0，循环自然退化成"能多快就多快"。
                elapsed = time.perf_counter() - started
                await asyncio.sleep(max(0.0, self._interval - elapsed))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # 出错必须停下来，否则会以每秒十次的频率刷同一份错误日志
            logger.exception("推点循环异常终止：%s", exc)
            self._mode = "idle"
            self._publish({"type": "error", "detail": str(exc)})

    def _advance(self, dt: float) -> None:
        """按真实经过的秒数推进当前位置。"""
        if self._position is None:
            return

        if self._mode == "route" and self._track is not None:
            self._advance_route(dt)
        elif self._mode == "joystick":
            self._advance_joystick(dt)

        # fixed 模式不需要推进：位置就是设定的那一点

    def _advance_route(self, dt: float) -> None:
        """沿路线前进。速度不是恒定的 —— 受加速上限、终点刹车、前方弯道三者约束。"""
        track = self._track
        assert track is not None

        target = self._route_target_speed()
        self._current_speed = _approach(self._current_speed, target, settings.acceleration * dt)

        remaining = track.total_length - self._travelled
        step = self._current_speed * dt

        # 刹车是靠 v=√(2as) 压速度，理论上渐近于终点而永不抵达；
        # 剩最后一点距离就直接落点收尾，不然会以极低速度磨很久。
        if remaining - step <= _FINISH_EPSILON_M:
            self._travelled = track.total_length
            self._position = track.end
            self._current_speed = 0.0
            self._finished = True
            return

        self._travelled += step
        self._position = track.position_at(self._travelled)

    def _route_target_speed(self) -> float:
        """本帧允许的速度上限：目标速度、终点刹车、弯道限速三者取最小。"""
        track = self._track
        assert track is not None

        limit = self._speed

        # 终点刹车：匀减速到 0 需要 s = v²/(2a)，反过来算当前允许的 v = √(2as)
        remaining = track.total_length - self._travelled
        limit = min(limit, math.sqrt(max(0.0, 2.0 * settings.acceleration * remaining)))

        # 弯道限速：转角越大压得越狠。
        # 用开方曲线而不是线性——线性在 90° 直角弯只压到 82%，几乎看不出来；
        # 开方让中等转角就明显减速，同时 45° 以内的缓弯仍不受影响。
        #
        # 预判距离必须是**刹车距离** v²/(2a)，不是随便给个固定值：
        # 从 25 m/s 降到 15 m/s 需要约 150 米，只提前 37 米看弯根本来不及减速。
        braking_distance = (self._current_speed**2) / (2.0 * settings.acceleration)
        lookahead = max(settings.turn_lookahead_min_m, braking_distance)
        angle = track.turn_angle_at(self._travelled, lookahead)
        if angle > settings.turn_slowdown_angle:
            span = max(1e-6, 180.0 - settings.turn_slowdown_angle)
            ratio = math.sqrt(min(1.0, (angle - settings.turn_slowdown_angle) / span))
            limit = min(limit, self._speed * (1.0 - ratio * (1.0 - settings.turn_slowdown_factor)))

        return max(0.0, limit)

    def _advance_joystick(self, dt: float) -> None:
        """摇杆推进。松手后按单独的减速度滑行到停，而不是瞬停。"""
        target = self._joystick.speed if self._joystick.active else 0.0
        # 加速与减速用不同的速率：加速受 acceleration 限制，松手用 joystick_deceleration，
        # 后者调小就能得到"滑行一段"的手感
        rate = settings.acceleration if self._joystick.active else settings.joystick_deceleration
        self._current_speed = _approach(self._current_speed, target, rate * dt)

        if self._current_speed <= 0.0:
            return

        distance = self._current_speed * dt
        self._position = offset_position(
            self._position[0], self._position[1], self._joystick.bearing, distance
        )
        self._travelled += distance

    def _reported_position(self) -> tuple[float, float]:
        """真正下发给设备的坐标。

        与内部位置分开是为了支持轨迹噪声：抖动只加在下发值上，
        内部位置保持精确，否则路程统计会随噪声漂移。
        """
        assert self._position is not None
        sigma = settings.noise_sigma_m
        if sigma <= 0.0:
            return self._position

        d_lat = random.gauss(0.0, sigma) / _METERS_PER_DEG_LAT
        # 经度方向 1 度对应的实际长度随纬度收缩，换算时要把 cos 补回去
        cos_lat = max(math.cos(math.radians(self._position[0])), 1e-9)
        d_lon = random.gauss(0.0, sigma) / (_METERS_PER_DEG_LAT * cos_lat)
        return (self._position[0] + d_lat, self._position[1] + d_lon)

    def _tick_payload(self) -> dict:
        return {
            "type": "position",
            "latitude": self._position[0] if self._position else None,
            "longitude": self._position[1] if self._position else None,
            "mode": self._mode,
            **self.progress(),
        }


# 全进程共用的引擎实例，绑定到 device 模块里的会话单例
engine = PositionEngine(session)
