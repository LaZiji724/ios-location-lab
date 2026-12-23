"""HTTP / WebSocket 的请求与响应模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, computed_field


class DeviceSummary(BaseModel):
    """一台通过 usbmux 看到的设备。"""

    udid: str
    connection_type: str | None = None
    name: str | None = None
    product_type: str | None = None
    product_version: str | None = None
    build_version: str | None = None


class PreflightReport(BaseModel):
    """
    连接前的前置条件体检报告。

    前端拿这个渲染引导页：哪一步没做就告诉用户去哪做，
    而不是让用户对着一个失败的连接干瞪眼。
    """

    devices: list[DeviceSummary] = Field(default_factory=list)
    selected_udid: str | None = None

    paired: bool = False
    developer_mode: bool | None = None
    image_mounted: bool | None = None
    image_version: str | None = None

    # 这台设备按 iOS 版本该走哪条通道，以及镜像判定的依据。
    # 跨版本出问题时，这两项是最快的线索，所以在界面上也要显示出来。
    product_version: str | None = None
    channel: str | None = None
    channel_label: str | None = None
    image_detail: str = ""
    image_entries: list[dict] = Field(default_factory=list)

    session_connected: bool = False

    # 每一步各自的失败原因，键为步骤名。有值就说明那一步没过。
    problems: dict[str, str] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ready(self) -> bool:
        """四道关卡全过才可连接。前端拿它直接决定「连接」按钮是否可点。

        **只看 image_mounted is not False，不要求它 is True。**
        镜像状态可能是"未知"（设备的查询命令不支持或出错）—— 那时硬判成没过就会
        拦住一台本来能用的设备，而放行最多是连接失败并给出明确报错。
        两个方向不对称，所以往宽松那边靠。
        """
        return (
            self.paired
            and self.developer_mode is True
            and self.image_mounted is not False
            and not self.problems
        )


class ConnectRequest(BaseModel):
    udid: str | None = None
    #: 跳过"开发者镜像未挂载"这一道门，直接尝试连接。
    #: 给镜像状态误判留的逃生口 —— 让用户能自己试一次，而不是被界面锁死。
    force: bool = False


class MountImageRequest(BaseModel):
    udid: str | None = None


class SessionStatus(BaseModel):
    connected: bool
    udid: str | None = None
    product_version: str | None = None
    mode: Literal["idle", "fixed", "route", "joystick"] = "idle"
    latitude: float | None = None
    longitude: float | None = None

    # 路线/摇杆模式的进度信息，供前端画进度与里程
    travelled: float = 0.0
    total: float | None = None
    finished: bool = False
    speed: float | None = None  # 用户设定的目标速度
    current_speed: float = 0.0  # 实际速度，受加减速与弯道限制
    bearing: float | None = None


class RoutePlayRequest(BaseModel):
    """沿一串途经点回放。坐标为 WGS-84。"""

    points: list[tuple[float, float]] = Field(
        min_length=2, description="途经点，至少两个，格式 [[纬度, 经度], ...]"
    )
    speed: float = Field(default=1.4, gt=0.0, le=120.0, description="速度，米/秒")
    name: str = "未命名路线"


class JoystickStartRequest(BaseModel):
    """从指定点开始用摇杆控制。"""

    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    speed: float = Field(default=1.4, ge=0.0, le=120.0)


class RouteImportResponse(BaseModel):
    name: str
    points: list[tuple[float, float]]
    total_length: float


class MotionSettings(BaseModel):
    """移动手感参数。全部可选 —— 只传要改的那几个，其余保持不动。"""

    tick_hz: float | None = Field(
        default=None, ge=1.0, le=30.0, description="推点频率。本机实测设备上限 30.8 Hz，别超过 30"
    )
    acceleration: float | None = Field(
        default=None, ge=0.05, le=20.0, description="加减速上限，米/秒²。人走路约 0.5–1，汽车约 1.5–2.5"
    )
    turn_slowdown_angle: float | None = Field(
        default=None, ge=0.0, le=180.0, description="超过这个转角开始减速"
    )
    turn_slowdown_factor: float | None = Field(
        default=None, ge=0.0, le=1.0, description="掉头时速度压到目标速度的这个倍数"
    )
    joystick_deceleration: float | None = Field(
        default=None, ge=0.0, le=50.0, description="摇杆松手后的减速度。0 表示瞬停"
    )
    noise_sigma_m: float | None = Field(
        default=None, ge=0.0, le=50.0, description="轨迹噪声标准差，米。0 表示关闭"
    )


class GeocoderConfig(BaseModel):
    """地址搜索服务商配置。key 存在项目目录的 data/config.json 里。"""

    provider: Literal["nominatim", "amap"] | None = None
    amap_key: str | None = None
    city: str | None = Field(default=None, description="限定搜索城市，留空为全国")


class AppSettings(BaseModel):
    """会落盘的设置。字段全部可选，只传要改的。"""

    tile_source: str | None = None
    geocoder: GeocoderConfig | None = None


class FavoriteCreate(BaseModel):
    name: str = ""
    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    note: str = ""


class PresetSave(BaseModel):
    """场景预设：把「坐标/路线 + 速度 + 手感 + 底图」打包，一键恢复整套测试场景。"""

    id: str | None = None
    name: str = "未命名场景"
    mode: Literal["fixed", "route", "joystick"] = "fixed"
    latitude: float | None = None
    longitude: float | None = None
    points: list[tuple[float, float]] = Field(default_factory=list)
    speed: float | None = None
    motion: dict = Field(default_factory=dict)
    tile_source: str | None = None
    note: str = ""


class RouteSave(BaseModel):
    """把一条路线存进路线库。"""

    id: str | None = Field(default=None, description="传了就覆盖同一条，不传则新建")
    name: str = "未命名路线"
    points: list[tuple[float, float]] = Field(min_length=2)


class GeocodeQuery(BaseModel):
    query: str
    limit: int = Field(default=8, ge=1, le=20)


class LocationRequest(BaseModel):
    """设定固定坐标。坐标一律为 WGS-84。"""

    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)


class CoordinateConversion(BaseModel):
    """把一组坐标的四种表示一起返回给前端，便于在界面上对照显示。"""

    wgs84: tuple[float, float]
    gcj02: tuple[float, float]


class ApiError(BaseModel):
    detail: str
