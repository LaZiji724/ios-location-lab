"""
地址搜索（地理编码）。

两个 provider，各有取舍，都实现成同一套接口：

| provider | 密钥 | 坐标基准 | 中文模糊搜索 | 说明 |
|---|---|---|---|---|
| Nominatim（OSM） | 不需要 | WGS-84 | 一般 | 开箱可用，但中文 POI/商户名覆盖弱 |
| 高德 | 需要 | **GCJ-02** | 很强 | 国内模糊搜索最好用，响应也快得多 |

**坐标基准的差别是这里最要紧的一件事**：高德返回的是 GCJ-02 加密坐标，
直接下发给设备会偏几百米，必须转成 WGS-84。转换统一在本模块完成，
上层拿到的 `GeoResult.latitude/longitude` 一律是 WGS-84，同时保留原始坐标
供界面显示对照。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from .geo import gcj02_to_wgs84

logger = logging.getLogger(__name__)

# 高德常见的错误码，翻译成能看懂的中文。
# 不翻译的话用户只会看到一个 INVALID_USER_KEY，不知道该去哪申请。
_AMAP_ERRORS = {
    "INVALID_USER_KEY": "高德 key 无效。请到 console.amap.com 申请「Web 服务」类型的 key（不是 JS API 类型）",
    "SERVICE_NOT_AVAILABLE": "高德该服务未开通，请在控制台为这个 key 勾选「Web 服务」",
    "DAILY_QUERY_OVER_LIMIT": "高德今日配额已用完",
    "INVALID_USER_SCODE": "高德 key 缺少安全密钥，或需要在控制台配置白名单",
    "USER_KEY_PLATFORM_ERROR": "高德 key 类型不对，必须是「Web 服务」类型",
    "INVALID_PARAMS": "高德认为请求参数有问题",
}

_REQUEST_TIMEOUT = 12.0


class GeocodeError(RuntimeError):
    """地址搜索失败。消息面向用户，可直接显示在界面上。"""


@dataclass
class GeoResult:
    """一条搜索结果。latitude/longitude 一律是 WGS-84。"""

    name: str
    address: str
    latitude: float
    longitude: float
    source: str
    # 服务返回的原始坐标。高德是 GCJ-02，显示出来便于和手机上的地图对照
    raw_latitude: float = 0.0
    raw_longitude: float = 0.0
    raw_crs: str = "wgs84"
    district: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "address": self.address,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "source": self.source,
            "raw_latitude": self.raw_latitude,
            "raw_longitude": self.raw_longitude,
            "raw_crs": self.raw_crs,
            "district": self.district,
        }


class Geocoder:
    """搜索接口。子类只需实现 _fetch。"""

    name = "base"
    crs = "wgs84"
    requires_key = False
    # 服务方要求的最小请求间隔（秒）。Nominatim 的条款明确写了不超过 1 次/秒。
    min_interval = 0.0

    def __init__(self) -> None:
        self._last_request = 0.0

    async def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        wait = self.min_interval - (time.monotonic() - self._last_request)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request = time.monotonic()

    async def _get_json(self, url: str, headers: dict | None = None, attempts: int = 3) -> object:
        """在事件循环外发请求，带退避重试。

        地理编码是低频操作，不值得为它引入 HTTP 客户端依赖（urllib 够用）。

        重试是必需的：Nominatim 在频率略高时会直接回 403，而用户第一次搜索
        就撞上、只看到一句"403"是完全没法处理的。退避一两秒后重试通常就通了。
        """
        last_error: Exception | None = None

        for attempt in range(attempts):
            await self._throttle()

            def fetch() -> object:
                request = urllib.request.Request(url, headers=headers or {})
                with urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT) as response:
                    return json.loads(response.read().decode("utf-8", errors="replace"))

            try:
                return await asyncio.to_thread(fetch)
            except urllib.error.HTTPError as exc:
                last_error = exc
                # 403/429 多半是触发频率限制，5xx 是服务端抖动 —— 都值得退避重试。
                # 4xx 里其余的都是请求本身有问题，重试没意义，直接抛。
                retryable = exc.code in (403, 429) or 500 <= exc.code < 600
                if not retryable or attempt + 1 >= attempts:
                    raise
                delay = 1.5 * (attempt + 1)
                logger.warning("%s 返回 HTTP %s，%.1fs 后重试（第 %d 次）", self.name, exc.code, delay, attempt + 1)
                await asyncio.sleep(delay)
            except urllib.error.URLError as exc:
                last_error = exc
                if attempt + 1 >= attempts:
                    raise
                delay = 1.0 * (attempt + 1)
                logger.warning("%s 网络异常（%s），%.1fs 后重试", self.name, exc.reason, delay)
                await asyncio.sleep(delay)

        if last_error is not None:
            raise last_error
        raise GeocodeError("请求未能完成")

    async def search(self, query: str, limit: int = 8) -> list[GeoResult]:
        raise NotImplementedError

    async def suggest(self, query: str, limit: int = 8) -> list[GeoResult]:
        """模糊/自动补全。默认退化成 search。"""
        return await self.search(query, limit)


class NominatimGeocoder(Geocoder):
    """OpenStreetMap 的 Nominatim。免密钥，坐标本身就是 WGS-84，不需要转换。"""

    name = "nominatim"
    crs = "wgs84"
    requires_key = False
    min_interval = 1.05  # 条款要求 ≤1 次/秒，留一点余量

    BASE = "https://nominatim.openstreetmap.org/search"

    def __init__(self, language: str = "zh-CN") -> None:
        super().__init__()
        self._language = language

    async def search(self, query: str, limit: int = 8) -> list[GeoResult]:
        params = urllib.parse.urlencode(
            {
                "q": query,
                "format": "jsonv2",
                "limit": max(1, min(20, limit)),
                "accept-language": self._language,
                "addressdetails": 1,
            }
        )
        # Nominatim 的条款要求 User-Agent 能识别出调用方，用泛化的浏览器 UA 会被 403
        headers = {
            "User-Agent": "ios-location-lab/1.0 (local iOS location testing tool)",
            "Accept-Language": self._language,
        }

        try:
            payload = await self._get_json(f"{self.BASE}?{params}", headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                raise GeocodeError(
                    "Nominatim 拒绝了请求（403）。通常是请求过于频繁或 User-Agent 不被接受，"
                    "稍后重试，或改用在设置里填高德 key"
                ) from exc
            raise GeocodeError(f"Nominatim 返回 HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise GeocodeError(f"连不上 Nominatim：{exc.reason}") from exc
        except Exception as exc:  # noqa: BLE001
            raise GeocodeError(f"地址搜索失败：{exc}") from exc

        if not isinstance(payload, list):
            return []

        results = []
        for item in payload:
            try:
                latitude = float(item["lat"])
                longitude = float(item["lon"])
            except (KeyError, TypeError, ValueError):
                continue

            address = item.get("display_name", "")
            results.append(
                GeoResult(
                    name=item.get("name") or address.split(",")[0] or query,
                    address=address,
                    latitude=latitude,
                    longitude=longitude,
                    raw_latitude=latitude,
                    raw_longitude=longitude,
                    raw_crs="wgs84",
                    district=item.get("type", ""),
                    source=self.name,
                )
            )
        return results


class AmapGeocoder(Geocoder):
    """高德 Web 服务。中文模糊搜索强得多，但返回 GCJ-02，必须转换。"""

    name = "amap"
    crs = "gcj02"
    requires_key = True
    min_interval = 0.05  # 个人开发者配额有限，稍作节流避免连点打爆

    TEXT = "https://restapi.amap.com/v3/place/text"
    TIPS = "https://restapi.amap.com/v3/assistant/inputtips"

    def __init__(self, key: str, city: str = "") -> None:
        super().__init__()
        self._key = (key or "").strip()
        self._city = city.strip()

    async def _call(self, url: str, params: dict) -> dict:
        if not self._key:
            raise GeocodeError("尚未配置高德 key。请到 console.amap.com 申请「Web 服务」类型的 key")

        query = urllib.parse.urlencode({**params, "key": self._key})
        try:
            payload = await self._get_json(f"{url}?{query}")
        except urllib.error.URLError as exc:
            raise GeocodeError(f"连不上高德：{exc.reason}") from exc
        except Exception as exc:  # noqa: BLE001
            raise GeocodeError(f"高德请求失败：{exc}") from exc

        if not isinstance(payload, dict):
            raise GeocodeError("高德返回了预期之外的内容")

        # 高德用字符串 "1"/"0" 表示成功失败，不是布尔
        if payload.get("status") != "1":
            info = payload.get("info", "未知错误")
            raise GeocodeError(_AMAP_ERRORS.get(info, f"高德返回错误：{info}"))

        return payload

    @staticmethod
    def _parse_location(raw: object) -> tuple[float, float] | None:
        """高德的 location 是 "经度,纬度" 字符串；无坐标时会是空数组或空串。"""
        if not isinstance(raw, str) or "," not in raw:
            return None
        longitude_text, _, latitude_text = raw.partition(",")
        try:
            return float(longitude_text), float(latitude_text)
        except ValueError:
            return None

    def _to_result(self, name: str, address: str, location: tuple[float, float], district: str) -> GeoResult:
        raw_lon, raw_lat = location
        # 这一步不能省：高德给的是 GCJ-02，直接下发会偏几百米
        wgs_lat, wgs_lon = gcj02_to_wgs84(raw_lat, raw_lon)
        return GeoResult(
            name=name,
            address=address,
            latitude=wgs_lat,
            longitude=wgs_lon,
            raw_latitude=raw_lat,
            raw_longitude=raw_lon,
            raw_crs="gcj02",
            district=district,
            source=self.name,
        )

    async def search(self, query: str, limit: int = 8) -> list[GeoResult]:
        params = {
            "keywords": query,
            "offset": max(1, min(25, limit)),
            "page": 1,
            "extensions": "base",
        }
        if self._city:
            params["city"] = self._city

        payload = await self._call(self.TEXT, params)

        results = []
        for poi in payload.get("pois", []) or []:
            location = self._parse_location(poi.get("location"))
            if location is None:
                continue
            name = poi.get("name", "") or query
            address = "".join(
                part for part in (poi.get("pname", ""), poi.get("cityname", ""), poi.get("adname", ""), poi.get("address", ""))
                if isinstance(part, str)
            )
            results.append(self._to_result(name, address, location, poi.get("adname", "")))
        return results

    async def suggest(self, query: str, limit: int = 8) -> list[GeoResult]:
        """输入提示。这是高德最适合"模糊词搜索"的接口，打字过程中就能出候选。"""
        params = {"keywords": query, "datatype": "all"}
        if self._city:
            params["city"] = self._city
            params["citylimit"] = "false"

        payload = await self._call(self.TIPS, params)

        results = []
        for tip in payload.get("tips", []) or []:
            location = self._parse_location(tip.get("location"))
            if location is None:
                # 有些条目（比如纯行政区名）不带坐标，跳过
                continue
            district = tip.get("district", "")
            if isinstance(district, list):  # 偶尔会是空数组
                district = ""
            address = tip.get("address", "")
            if isinstance(address, list):
                address = ""
            results.append(
                self._to_result(tip.get("name", "") or query, f"{district}{address}", location, district)
            )
        return results[:limit]


def build_geocoder(provider: str, amap_key: str = "", city: str = "") -> Geocoder:
    """按配置构造 geocoder。provider 不认识时退回 Nominatim（免密钥，至少能用）。"""
    if provider == "amap":
        return AmapGeocoder(amap_key, city)
    return NominatimGeocoder()
