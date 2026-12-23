"""
设备会话 —— 全进程唯一的隧道 + 定位通道持有者。

**为什么必须是单例、且必须常驻**

三件事决定了这个设计，都不是可选的：

1. macOS 上 `PreferredRsdTunnel` 优先复用系统 `remoted` 的原生隧道，
   失败时由 pymobiledevice3 自动回退到进程内用户态隧道。
2. 会话和定位通道必须与 Web 服务存活在同一进程，当前只支持单台设备。
3. **模拟定位只在会话存活期间有效**。会话一断，设备立刻恢复真实 GPS。
   这正是不能用「每次请求跑一遍 CLI」那种做法、而必须由 Web 服务把会话一直
   持有着的原因。

**跨 iOS 版本的通道选择**

定位通道随 iOS 版本走**两条完全不同的路**，规则见 `compat.py`：

    iOS 17+  → RSD 用户态隧道 → DVT/DTX → LocationSimulation
    iOS < 17 → lockdown 直连     → com.apple.dt.simulatelocation

第一版只写了前者，于是低版本设备会以一个含糊的 DTX 错误告终。现在按版本选，
并且**每条路失败时都给带服务名的可操作提示** —— 跨版本排查最贵的就是
"到底卡在哪一步"，所以这里把"服务在不在"当成一等信息暴露出去。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from typing import Any, Protocol

from pymobiledevice3 import usbmux
from pymobiledevice3.exceptions import ConnectionTerminatedError, InvalidServiceError
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import (
    LocationSimulation,
)
from pymobiledevice3.services.simulate_location import DtSimulateLocation

from . import compat

logger = logging.getLogger(__name__)

# 建立会话的超时（秒）。正常不到 1 秒（实测 0.8s）；
# 超过这个数说明出事了，宁可报错重来，也不要让请求无限悬着。
CONNECT_TIMEOUT = 45.0

# 来自 RSD 握手 peer_info 的服务名。DTX 的 instruments 服务由开发者镜像提供，
# 所以"这个服务在不在"几乎是"开发者镜像有没有生效"的同义词。
DVT_HUB_SERVICE = "com.apple.instruments.dtservicehub"
IMAGE_MOUNTER_SERVICE = "com.apple.mobile.mobile_image_mounter.shim.remote"
LEGACY_LOCATION_SERVICE = "com.apple.dt.simulatelocation"


class LocationChannel(Protocol):
    """定位通道。两种 iOS 时代的实现差异被它抹平，引擎只看到 set/clear。"""

    async def set(self, latitude: float, longitude: float) -> None: ...

    async def clear(self) -> None: ...


class DvtLocationChannel:
    """iOS 17+：DTX 的 LocationSimulation 通道，挂在 RSD 隧道上。

    这是一条**长连接**，必须由本会话一直持有 —— 它一断，定位立刻失效。
    """

    def __init__(self, simulation: LocationSimulation) -> None:
        self._simulation = simulation

    async def set(self, latitude: float, longitude: float) -> None:
        await self._simulation.set(latitude, longitude)

    async def clear(self) -> None:
        await self._simulation.clear()


class LegacyLocationChannel:
    """iOS < 17：lockdown 的 com.apple.dt.simulatelocation 开发者服务。

    与 DVT 通道的语义差别很关键：上游实现里**每条命令都新开一次服务连接**，
    没有可持有的长连接。所以只要 lockdown 还在，随时可以重发命令，
    不需要（也不能）维护一个常驻通道。
    """

    def __init__(self, lockdown) -> None:
        self._delegate = DtSimulateLocation(lockdown)

    async def set(self, latitude: float, longitude: float) -> None:
        await self._delegate.set(latitude, longitude)

    async def clear(self) -> None:
        await self._delegate.clear()


def rsd_services(rsd: Any) -> dict:
    """取 RSD 握手报上来的服务表。拿不到就返回空表。"""
    peer_info = getattr(rsd, "peer_info", None)
    if not isinstance(peer_info, dict):
        return {}
    services = peer_info.get("Services")
    return services if isinstance(services, dict) else {}


def _dvt_unavailable_message(product_version: str, exc: Exception, services: dict) -> str:
    """DVT 通道打不开时，说清楚是"服务不在"还是"服务在但握手失败"。"""
    if DVT_HUB_SERVICE not in services:
        return (
            f"打不开定位通道：这台设备（iOS {product_version or '版本未知'}）的远程服务列表里"
            f"没有 {DVT_HUB_SERVICE}（共 {len(services)} 个服务）。"
            "DTX 的 instruments 服务由开发者镜像提供，所以最常见的原因是开发者镜像没挂载、"
            "或挂载之后手机重启过（重启会让镜像失效）。"
            "请在「前置条件」面板点「挂载开发者镜像」，然后重新连接。"
        )
    return (
        f"打不开定位通道：设备报告了 {DVT_HUB_SERVICE}，但 DTX 握手失败（{exc}）。"
        "通常是上一次会话残留 —— 拔掉数据线重插后重试；若仍不行，重启手机再挂一次开发者镜像。"
    )


class DeviceSession:
    """持有设备连接的会话对象。用 `session`（模块级单例）访问。"""

    def __init__(self) -> None:
        # 用 AsyncExitStack 管理嵌套的异步上下文（隧道 → DVT → 定位通道，
        # 或低版本时的 lockdown），卸载时它会自动逆序关闭，不用手写多层 try/finally。
        self._stack: AsyncExitStack | None = None
        self._channel: LocationChannel | None = None
        self._profile: compat.Profile | None = None
        self._rsd: Any | None = None
        self._lockdown: Any | None = None

        self._udid: str | None = None
        self._product_version: str | None = None

        # 当前模式与最后下发的坐标，供状态接口回显。
        # 引擎接管推点后会由引擎更新（见 engine.py）。
        self._mode: str = "idle"
        self._last_location: tuple[float, float] | None = None

        # set() 在 DTX 上是要等回复的。同一个通道并发调用会互相踩，
        # 所以所有推点操作统一走这把锁串行化。
        self._lock = asyncio.Lock()

    # ---------- 状态查询 ----------

    @property
    def connected(self) -> bool:
        return self._channel is not None

    @property
    def udid(self) -> str | None:
        return self._udid

    @property
    def product_version(self) -> str | None:
        return self._product_version

    @property
    def channel(self) -> str | None:
        """正在用的定位通道："dvt" 或 "legacy"。"""
        return self._profile.channel if self._profile else None

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def last_location(self) -> tuple[float, float] | None:
        return self._last_location

    def describe(self) -> dict:
        """给诊断用的快照：这台设备走哪条路、关键服务在不在。

        跨版本"连不上"时，这两项能直接把范围缩小一半 ——
        是通道选错了，还是设备没把开发者服务暴露出来。
        """
        services = rsd_services(self._rsd) if self._rsd is not None else {}
        return {
            "connected": self.connected,
            "udid": self._udid,
            "product_version": self._product_version,
            "channel": self.channel,
            "channel_label": self._profile.label if self._profile else None,
            "rsd_available": self._rsd is not None,
            "service_count": len(services),
            "services": {
                "dvt_hub": DVT_HUB_SERVICE in services,
                "image_mounter": IMAGE_MOUNTER_SERVICE in services,
                "legacy_location": LEGACY_LOCATION_SERVICE in services,
            },
        }

    def note_mode(self, mode: str, location: tuple[float, float] | None) -> None:
        """记录当前模式与坐标。引擎每推一个点都会调它。

        location 一律**直接赋值**（含清空为 None）。这里曾经写成
        `if location is not None` 才赋值，本意是"允许只改模式"，
        结果是 clear_location 传 None 想清空坐标时被静默忽略，
        状态接口一直回显着上一个坐标。语义模糊的地方就会长 bug，
        所以现在只有一种行为：传什么就是什么。
        """
        self._mode = mode
        self._last_location = location

    # ---------- 存活核对 ----------

    async def ensure_alive(self) -> bool:
        """会话还活着吗？设备从 usbmux 上消失了就把它收干净并返回 False。

        **为什么必须有这一步（实测踩出来的）**

        设备被拔掉时，隧道和 DVT 通道**不会主动报错** —— 它们只是变成"死"的，
        直到下一次真正用到它才抛 `ConnectionTerminatedError("Channel is closed")`。
        在那之前状态接口一直说"已连接"，而前端的「连接设备」按钮恰恰在 connected
        为真时是**禁用**的。于是现场就是：

            换了一台手机插上 → 界面显示"已连接 · iOS 27.0"（上一台，已拔掉）
            → 「连接设备」是灰的，点不了 → 任何操作都报 "Channel is closed"

        看起来就是"怎么都不行"，而且完全看不出是连着一台已经不存在的手机。
        所以状态接口和连接入口都要先核对一次。

        查不动时**返回 True**：宁可留着一个可能还有效的会话，也不要因为一次
        枚举失败就把用户正在用的会话杀掉。
        """
        if not self.connected:
            return False

        if not self._udid:
            return True

        try:
            found = await usbmux.list_devices()
        except Exception as exc:  # noqa: BLE001 - 查不动不代表设备没了
            logger.debug("核对设备存活失败（按仍存活处理）：%s", exc)
            return True

        if any(getattr(device, "serial", None) == self._udid for device in found):
            return True

        logger.warning("设备 %s 已不在 usbmux 上，作废这次会话", self._udid)
        await self.disconnect()
        return False

    async def _mark_dead(self, reason: str) -> None:
        """通道已死时把会话收干净，让状态接口说真话、让「连接设备」重新可点。"""
        logger.warning("会话已失效（%s），正在清理 —— 请重新连接设备", reason)
        await self.disconnect()

    # ---------- 生命周期 ----------

    async def connect(self, udid: str | None = None, timeout: float = CONNECT_TIMEOUT) -> None:
        """建立会话。已经连着就什么都不做。

        **超时必须在内部处理，不能靠外面 asyncio.wait_for 包一层。**
        原因：wait_for 超时是"取消任务"，而被取消的任务里任何 await 都会立刻再抛
        CancelledError —— `stack.aclose()` 根本跑不完，隧道就残留在 PyTCP 的
        进程级全局栈里，之后每次连接都报
        "a userspace tunnel is already active in this process"，只能重启程序。

        asyncio.timeout 则是在块内抛 TimeoutError，**不取消任务**，
        所以异常处理里的清理能正常 await 完成。
        """
        if self.connected:
            logger.info("会话已存在，忽略重复连接")
            return

        logger.info("正在建立会话（udid=%s）…", udid or "第一台设备")
        stack = AsyncExitStack()
        # 先挂上引用：中途失败时也能被 disconnect() 再清理一次。
        # 不这么做的话，失败后连这个 stack 都够不着，全局栈会一直占着。
        self._stack = stack

        try:
            async with asyncio.timeout(timeout):
                # 先读设备版本 —— 通道方案完全由它决定，所以这一步必须在选路之前。
                lockdown = await create_using_usbmux(serial=udid, autopair=True)
                product_version = (getattr(lockdown, "all_values", None) or {}).get("ProductVersion") or ""
                device_profile = compat.profile(product_version)
                logger.info("设备 iOS %s，通道方案：%s", product_version or "未知", device_profile.label)

                if device_profile.tunnel:
                    # iOS 17+：隧道提供 rsd，探测用的 lockdown 就此关掉。
                    # 不占着它是有意的 —— 设备侧的连接槽位是稀缺资源（见 preflight 的
                    # 泄漏事故），会话期间只需要隧道这一条。
                    await lockdown.close()
                    rsd = await stack.enter_async_context(PreferredRsdTunnel(serial=udid))
                    # RSD 报的版本更权威（它是设备自己通过 RemoteXPC 说的）
                    product_version = getattr(rsd, "product_version", None) or product_version
                    device_profile = compat.profile(product_version)

                    self._udid = getattr(rsd, "udid", None) or udid
                    self._rsd = rsd
                    logger.info("隧道就绪：iOS %s", product_version or "?")

                    try:
                        dvt = await stack.enter_async_context(DvtProvider(rsd))
                    except InvalidServiceError as exc:
                        raise RuntimeError(
                            _dvt_unavailable_message(product_version, exc, rsd_services(rsd))
                        ) from exc

                    simulation = await stack.enter_async_context(LocationSimulation(dvt))
                    channel: LocationChannel = DvtLocationChannel(simulation)
                else:
                    # iOS < 17：不需要隧道，lockdown 本身就是定位服务的入口。
                    await stack.enter_async_context(lockdown)
                    self._udid = getattr(lockdown, "udid", None) or udid
                    self._lockdown = lockdown
                    channel = LegacyLocationChannel(lockdown)
                    logger.info("已选用 lockdown 直连通道（iOS %s）", product_version or "?")
        except TimeoutError:
            await self._close_stack()
            raise TimeoutError(
                f"建立连接超过 {timeout:.0f} 秒仍未完成。常见原因：数据线接触不良、"
                "手机被中途拔掉、或上一次会话残留。请插好数据线重试。"
            ) from None
        except BaseException:
            await self._close_stack()
            raise

        self._channel = channel
        self._product_version = product_version
        self._profile = device_profile
        logger.info("设备会话就绪（udid=%s，通道 %s）", self._udid, device_profile.channel)

    async def disconnect(self) -> None:
        """关闭会话。设备的模拟定位随之失效，恢复真实 GPS。

        幂等：连接失败后残留的半成品会话也能被它清掉。
        """
        if self._stack is None:
            return

        self._channel = None
        self._profile = None
        self._mode = "idle"
        self._last_location = None
        self._rsd = None
        self._lockdown = None
        await self._close_stack()
        logger.info("设备会话已关闭，设备应恢复真实 GPS")

    async def _close_stack(self) -> None:
        """逆序关闭隧道 → DVT → 定位通道。

        用 AsyncExitStack 是为了不用手写多层 try/finally，卸载顺序由它保证。
        """
        stack, self._stack = self._stack, None
        if stack is None:
            return
        try:
            await stack.aclose()
        except Exception:  # noqa: BLE001 - 关闭失败不该影响后续重连
            logger.warning("关闭会话时出错", exc_info=True)

    # ---------- 定位操作 ----------

    async def push_location(self, latitude: float, longitude: float) -> None:
        """只推坐标，不改会话模式。

        引擎每帧用这个 —— 模式（route / joystick）由引擎自己维持，
        不该被每次推点覆盖成 fixed。
        """
        channel = self._require_session()
        async with self._lock:
            try:
                await channel.set(latitude, longitude)
            except ConnectionTerminatedError as exc:
                # 通道已死（典型原因：手机被拔掉）。这里必须把会话作废，
                # 否则会一直留着一个"看起来连着"的壳子挡住重新连接。
                await self._mark_dead(str(exc) or "通道已关闭")
                raise

    async def set_location(self, latitude: float, longitude: float) -> None:
        """手动设定一个固定坐标（HTTP 接口用）。"""
        await self.push_location(latitude, longitude)
        self.note_mode("fixed", (latitude, longitude))

    async def clear_location(self) -> None:
        """停止模拟，设备恢复真实 GPS。"""
        channel = self._require_session()
        async with self._lock:
            try:
                await channel.clear()
            except ConnectionTerminatedError as exc:
                await self._mark_dead(str(exc) or "通道已关闭")
                raise
        self.note_mode("idle", None)

    def _require_session(self) -> LocationChannel:
        if self._channel is None:
            raise RuntimeError("设备会话尚未建立，请先连接设备")
        return self._channel


# 模块级单例，全进程共用
session = DeviceSession()
