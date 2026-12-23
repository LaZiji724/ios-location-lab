"""
运行配置。

集中放在这里，是为了让"推点频率""速度档位""地图源"这些会随环境和设备变化的
参数不用去代码里翻。
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .storage import read_json, write_json

logger = logging.getLogger(__name__)

# 是否运行在 PyInstaller 打包出来的程序里
FROZEN = bool(getattr(sys, "frozen", False))


def resource_dir() -> Path:
    """只读资源的根目录（网页文件、内置数据）。

    打包后 PyInstaller 会把资源解到临时目录，路径在 sys._MEIPASS；
    开发时就是项目根目录。
    """
    if FROZEN:
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


@lru_cache(maxsize=1)
def writable_data_dir() -> Path:
    """可写数据目录。

    打包后**不能**用资源目录 —— 那里退出即删，写进去的东西下次就没了。
    优先用可执行文件同级的 data/（拷走整个文件夹数据跟着走）；
    若那里不可写（例如只读介质），退回 macOS 的 Application Support，
    否则程序会因为写配置失败而起不来。

    带缓存：这个函数会做一次真实的写探测，而 Settings() 每次构造都会用到它
    （motion_defaults 就会新建一个 Settings），不该反复去碰磁盘。
    """
    if not FROZEN:
        return Path(__file__).resolve().parent.parent / "data"

    candidate = Path(sys.executable).resolve().parent / "data"
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        probe = candidate / ".write_test"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return candidate
    except OSError as exc:
        fallback = Path.home() / "Library" / "Application Support" / "iOS Location Lab"
        fallback.mkdir(parents=True, exist_ok=True)
        logger.warning("程序目录不可写（%s），数据改存到 %s", exc, fallback)
        return fallback


BASE_DIR = resource_dir()

# 地图瓦片源。默认 OSM，免密钥即可跑；国内网络可能较慢，可在下面换成本地源。
# 只放 XYZ 模板，不写死任何密钥 —— 需要密钥的源请自行申请后填在这里。
#
# 模板语法是 **Leaflet** 的：只认 {s}（子域，配合 subdomains 用）、{x}/{y}/{z}。
# 注意别把 OpenLayers 那种 `webrd0{1-4}` 写法搬过来 —— Leaflet 不认，
# 会静默地一张瓦片都加载不出来（只在 console 里报 "No value provided for variable"）。
TILE_SOURCES = {
    "osm": {
        "url": "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
        "subdomains": "abc",
        "attribution": "&copy; OpenStreetMap contributors",
        "max_zoom": 19,
        # OSM 是 WGS-84 基准，与我们下发给设备的坐标系一致
        "crs": "wgs84",
    },
    # 若要用高德/腾讯底图：它们是 GCJ-02 基准，选点必须转成 WGS-84 再下发，
    # 这一步由 server/geo.py 负责，前端只需把 crs 标对。
    "gaode": {
        "url": "https://webrd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}",
        "subdomains": "1234",
        "attribution": "&copy; 高德地图",
        "max_zoom": 18,
        "crs": "gcj02",
    },
}


@dataclass
class Settings:
    # 只监听本机。这是个能改手机定位的工具，不该暴露到局域网。
    host: str = "127.0.0.1"
    port: int = 8765

    # 位置引擎的推点频率（Hz）。
    # 阶段 0 实测：本机 iPhone 16 Pro / iOS 27.0 上稳定上限约 30.8 Hz，
    # 单次 set() 往返中位 45.9 ms。取 20 Hz 是折中 ——
    # 位移比 10 Hz 明显更细腻（尤其加减速时），同时离 30.8 的上限还有一半余量，
    # 不会因为偶尔的抖动把循环压到跑不满。可按需上调，别超过 30。
    tick_hz: float = 20.0

    # 摇杆速度档位，米/秒。取值参照常见运动速度。
    speed_presets: dict[str, float] = field(
        default_factory=lambda: {
            "步行": 1.4,
            "快走": 2.0,
            "跑步": 3.0,
            "骑行": 5.5,
            "驾车": 15.0,
            "高速": 30.0,
        }
    )
    default_speed: str = "步行"

    # ---------- 移动手感 ----------

    # 加减速上限（米/秒²）。这是"像不像真的在移动"最关键的一个参数：
    # 匀速直线加硬拐弯一眼就是模拟的，起步/到点有缓入缓出才自然。
    # 人走路起步约 0.5–1，汽车约 1.5–2.5。取 1.2 是偏温和的折中。
    acceleration: float = 1.2

    # 拐弯减速。前方转角超过 turn_slowdown_angle 度时开始压速度，
    # 转角越大压得越狠，180°（掉头）压到 turn_slowdown_factor 倍。
    # 压多少走的是开方曲线，所以 45° 以内的缓弯不受影响、直角弯压到约 62%。
    # 真车过弯要减速，直角弯全速冲过去一眼就看出是模拟的。
    turn_slowdown_angle: float = 45.0
    turn_slowdown_factor: float = 0.35
    # 预判距离的下限（米）。实际预判距离取「该值」与「当前速度的刹车距离 v²/(2a)」
    # 中的较大者 —— 只提前几十米看弯是来不及减速的。
    turn_lookahead_min_m: float = 25.0

    # 摇杆松手后的减速度（米/秒²）。0 表示立刻停住。
    # 设成非零会有"滑行一段"的手感，更像有惯性。
    joystick_deceleration: float = 3.0

    # 轨迹噪声：给下发的坐标叠加高斯抖动，模拟真实 GPS 的定位误差（米，1σ）。
    # **默认关闭**：这是测试工具，可预测比"像真的"更重要。
    # 需要骗过会检查轨迹平滑度的检测时再打开，真实 GPS 误差通常在 3–5 米。
    noise_sigma_m: float = 0.0

    # ---------- 地址搜索 ----------

    # 地理编码服务商。nominatim 免密钥开箱可用，amap 中文模糊搜索强得多但要 key。
    geocoder_provider: str = "nominatim"
    # 高德 Web 服务 key。**不预置任何密钥** —— 存到 data/config.json（项目目录内）。
    amap_key: str = ""
    # 限定搜索城市，留空为全国。填了能显著提高"国贸"这类重名词的准确度。
    geocode_city: str = ""


    # 地图默认视野（中国全域）
    map_center_lat: float = 35.0
    map_center_lon: float = 105.0
    map_zoom: int = 4
    default_tile_source: str = "osm"

    # 用 default_factory 而不是直接算好 —— 这两个值在打包后是动态决定的，
    # 而且数据目录还要做"可写性探测"，不该在类定义时就算死。
    data_dir: Path = field(default_factory=writable_data_dir)
    web_dir: Path = field(default_factory=lambda: resource_dir() / "web")

    def tile_config(self) -> dict:
        return TILE_SOURCES.get(self.default_tile_source, TILE_SOURCES["osm"])

    def motion_config(self) -> dict:
        """移动手感的全部可调参数。这些需要在界面上实时试 —— 改一次代码重启一次是调不出来的。"""
        return {
            "tick_hz": self.tick_hz,
            "acceleration": self.acceleration,
            "turn_slowdown_angle": self.turn_slowdown_angle,
            "turn_slowdown_factor": self.turn_slowdown_factor,
            "joystick_deceleration": self.joystick_deceleration,
            "noise_sigma_m": self.noise_sigma_m,
        }

    def apply_motion(self, values: dict) -> dict:
        """应用一批手感参数，返回实际生效的值。

        只接受已知字段，其余一律忽略 —— 免得前端笔误把 settings 写脏。
        """
        allowed = {
            "tick_hz",
            "acceleration",
            "turn_slowdown_angle",
            "turn_slowdown_factor",
            "joystick_deceleration",
            "noise_sigma_m",
        }
        for key, value in values.items():
            if key in allowed and value is not None:
                setattr(self, key, value)
        return self.motion_config()

    def motion_defaults(self) -> dict:
        """手感参数的默认值。

        直接新建一个 Settings 取，而不是再抄一份常量 ——
        抄一份就一定会有一天和字段默认值对不上。
        """
        return Settings().motion_config()

    # ---------- 持久化 ----------

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.json"

    def persistable(self) -> dict:
        """要落盘的那部分设置。"""
        return {
            "motion": self.motion_config(),
            "tile_source": self.default_tile_source,
            "geocoder": {
                "provider": self.geocoder_provider,
                "amap_key": self.amap_key,
                "city": self.geocode_city,
            },
        }

    def load(self) -> None:
        """载入 data/config.json 里上次的设置。文件不存在就先写一份默认值出来。

        对每个字段都做白名单校验 —— 这个文件用户是可以手改的，
        一个笔误不该让服务起不来。
        """
        if not self.config_path.exists():
            # 首次运行时把默认配置写出来，用户至少能看到这个文件存在、知道去哪改
            self.save()
            logger.info("首次运行，已生成默认配置：%s", self.config_path)
            return

        data = read_json(self.config_path, {})
        if not isinstance(data, dict):
            logger.warning("%s 内容不是对象，已忽略", self.config_path.name)
            return

        self.apply_motion(data.get("motion") or {})

        tile_source = data.get("tile_source")
        if tile_source in TILE_SOURCES:
            self.default_tile_source = tile_source

        geocoder = data.get("geocoder") or {}
        provider = geocoder.get("provider")
        if provider in ("nominatim", "amap"):
            self.geocoder_provider = provider
        self.amap_key = str(geocoder.get("amap_key") or "")
        self.geocode_city = str(geocoder.get("city") or "")

        logger.info("已载入配置：%s", self.config_path)

    def save(self) -> None:
        write_json(self.config_path, self.persistable())


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
(settings.data_dir / "routes").mkdir(parents=True, exist_ok=True)
