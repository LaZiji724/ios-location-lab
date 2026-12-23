"""
坐标系转换与地理推算。

这个模块存在的唯一理由：iOS 设备收的是 **WGS-84** 原始坐标，
而国内地图底图（高德/腾讯用 GCJ-02，百度用 BD-09）显示的是加密坐标。
两边不做转换，虚拟定位就会偏几十到几百米 —— 这是本工具最容易出的错。

约定：
- 对外接口（HTTP/WS）一律收发 **WGS-84**，转换只在本模块出入口发生。
- 所有经纬度参数单位为**十进制度**，纬度在前、经度在后（与 Apple 的
  `simulateLocationWithLatitude:longitude:` 参数顺序一致）。
- 所有距离单位为**米**，方位角为**真北起算的顺时针角度**（0=正北，90=正东）。
"""

from __future__ import annotations

import math

__all__ = [
    "EARTH_RADIUS_M",
    "wgs84_to_gcj02",
    "gcj02_to_wgs84",
    "gcj02_to_bd09",
    "bd09_to_gcj02",
    "wgs84_to_bd09",
    "bd09_to_wgs84",
    "out_of_china",
    "offset_position",
    "distance_m",
    "bearing_deg",
]

# IUGG 平均地球半径。用于小范围（几公里内）等距圆柱近似，
# 这个尺度下误差远小于 GPS 本身的抖动。
EARTH_RADIUS_M = 6371008.8

# 克拉索夫斯基椭球参数 —— GCJ-02 加密算法就是在它上面做的偏移，
# 换成 WGS-84 椭球参数会导致偏移量对不上，必须用原算法的这两个常数。
_A = 6378245.0
_EE = 0.00669342162296594323

# 中国大致外接矩形。境外不做偏移（GCJ-02 算法只在中国境内生效）。
_CHINA_LON_MIN, _CHINA_LON_MAX = 72.004, 137.8347
_CHINA_LAT_MIN, _CHINA_LAT_MAX = 0.8293, 55.8271


def out_of_china(latitude: float, longitude: float) -> bool:
    """判断坐标是否在中国境外（境外不做 GCJ-02 偏移）。

    用的是业界通行的外接矩形判定。它会把边境线附近一小圈也判成"境外"，
    但对于定位模拟这个用途，误差是可控的，且与各大 SDK 行为一致。
    """
    return not (
        _CHINA_LON_MIN < longitude < _CHINA_LON_MAX
        and _CHINA_LAT_MIN < latitude < _CHINA_LAT_MAX
    )


def _transform_latitude(x: float, y: float) -> float:
    """GCJ-02 纬度偏移量的多项式 + 三角函数混合式（原算法，勿改常数）。"""
    ret = (
        -100.0
        + 2.0 * x
        + 3.0 * y
        + 0.2 * y * y
        + 0.1 * x * y
        + 0.2 * math.sqrt(abs(x))
    )
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_longitude(x: float, y: float) -> float:
    """GCJ-02 经度偏移量的多项式 + 三角函数混合式（原算法，勿改常数）。"""
    ret = (
        300.0
        + x
        + 2.0 * y
        + 0.1 * x * x
        + 0.1 * x * y
        + 0.1 * math.sqrt(abs(x))
    )
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def _delta(latitude: float, longitude: float) -> tuple[float, float]:
    """算出该点 WGS-84 → GCJ-02 的纬度、经度增量（度）。

    注意传参是 (经度-105, 纬度-35)，顺序与函数名相反 —— 这是原算法的固定写法。
    """
    d_lat = _transform_latitude(longitude - 105.0, latitude - 35.0)
    d_lon = _transform_longitude(longitude - 105.0, latitude - 35.0)

    rad_lat = latitude / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1 - _EE * magic * magic
    sqrt_magic = math.sqrt(magic)

    # 把多项式结果从"投影平面上的米"换算回"度"
    d_lat = (d_lat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrt_magic) * math.pi)
    d_lon = (d_lon * 180.0) / (_A / sqrt_magic * math.cos(rad_lat) * math.pi)
    return d_lat, d_lon


def wgs84_to_gcj02(latitude: float, longitude: float) -> tuple[float, float]:
    """WGS-84（设备原始 GPS）→ GCJ-02（高德/腾讯底图）。

    境外坐标原样返回。
    """
    if out_of_china(latitude, longitude):
        return latitude, longitude
    d_lat, d_lon = _delta(latitude, longitude)
    return latitude + d_lat, longitude + d_lon


def gcj02_to_wgs84(latitude: float, longitude: float) -> tuple[float, float]:
    """GCJ-02（高德/腾讯底图选的点）→ WGS-84（发给设备的坐标）。

    这个方向没有解析解，用迭代逼近：不断拿当前估计值正向算一遍，
    用残差反向修正，直到残差小于 1e-9 度（约 0.1 毫米）。
    偏移量本身是平滑的，所以通常三五轮就收敛，30 轮是保险上限。
    """
    if out_of_china(latitude, longitude):
        return latitude, longitude

    est_lat, est_lon = latitude, longitude
    for _ in range(30):
        got_lat, got_lon = wgs84_to_gcj02(est_lat, est_lon)
        d_lat = got_lat - latitude
        d_lon = got_lon - longitude
        if abs(d_lat) < 1e-9 and abs(d_lon) < 1e-9:
            break
        est_lat -= d_lat
        est_lon -= d_lon
    return est_lat, est_lon


def gcj02_to_bd09(latitude: float, longitude: float) -> tuple[float, float]:
    """GCJ-02 → BD-09（百度底图）。百度在国测局偏移之上又叠了一层自家偏移。"""
    x, y = longitude, latitude
    z = math.sqrt(x * x + y * y) + 0.00002 * math.sin(y * math.pi * 3000.0 / 180.0)
    theta = math.atan2(y, x) + 0.000003 * math.cos(x * math.pi * 3000.0 / 180.0)
    return z * math.sin(theta) + 0.006, z * math.cos(theta) + 0.0065


def bd09_to_gcj02(latitude: float, longitude: float) -> tuple[float, float]:
    """BD-09 → GCJ-02。是 gcj02_to_bd09 的解析逆运算（百度这层是可逆的）。"""
    x, y = longitude - 0.0065, latitude - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * math.pi * 3000.0 / 180.0)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * math.pi * 3000.0 / 180.0)
    return z * math.sin(theta), z * math.cos(theta)


def wgs84_to_bd09(latitude: float, longitude: float) -> tuple[float, float]:
    """WGS-84 → BD-09（走 WGS-84 → GCJ-02 → BD-09 两步）。"""
    return gcj02_to_bd09(*wgs84_to_gcj02(latitude, longitude))


def bd09_to_wgs84(latitude: float, longitude: float) -> tuple[float, float]:
    """BD-09 → WGS-84（走 BD-09 → GCJ-02 → WGS-84 两步）。"""
    return gcj02_to_wgs84(*bd09_to_gcj02(latitude, longitude))


def offset_position(
    latitude: float, longitude: float, bearing: float, distance: float
) -> tuple[float, float]:
    """从某点沿指定方位角前进指定距离，返回新坐标（航位推算）。

    摇杆的核心就是这个函数：前端给方向和速度，服务端按真实经过时间
    乘以速度得到距离，再算出新落点。

    用等距圆柱近似（把局部地表当平面），几公里内误差在厘米级，
    而摇杆每秒走的距离是米级的，完全够用。经度方向的 1 度实际长度
    随纬度收缩，所以要乘 cos(纬度) 修正 —— 在高纬度忘了这步会明显跑偏。

    :param bearing: 方位角，真北起算顺时针，0=正北，90=正东
    :param distance: 前进距离，米
    """
    if distance == 0:
        return latitude, longitude

    rad_lat = math.radians(latitude)
    rad_bearing = math.radians(bearing)

    d_lat = distance * math.cos(rad_bearing) / EARTH_RADIUS_M
    # 靠近两极时 cos(lat) → 0 会让 1 度经线长度趋于 0，此处夹住避免除零爆炸
    cos_lat = max(math.cos(rad_lat), 1e-12)
    d_lon = distance * math.sin(rad_bearing) / (EARTH_RADIUS_M * cos_lat)

    return math.degrees(rad_lat + d_lat), longitude + math.degrees(d_lon)


def distance_m(
    latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float
) -> float:
    """两点间大圆距离（haversine），米。用于统计已走里程和路线总长。"""
    phi_a, phi_b = math.radians(latitude_a), math.radians(latitude_b)
    d_phi = phi_b - phi_a
    d_lambda = math.radians(longitude_b - longitude_a)

    h = (
        math.sin(d_phi / 2) ** 2
        + math.cos(phi_a) * math.cos(phi_b) * math.sin(d_lambda / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def bearing_deg(
    latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float
) -> float:
    """从 A 到 B 的方位角（真北起算顺时针），返回 0–360。

    用于路线回放时算出当前航向；注意设备端只有坐标接口、没有航向字段，
    所以手机的指南针朝向完全由"连续两点的位移方向"决定。
    """
    phi_a, phi_b = math.radians(latitude_a), math.radians(latitude_b)
    d_lambda = math.radians(longitude_b - longitude_a)

    y = math.sin(d_lambda) * math.cos(phi_b)
    x = math.cos(phi_a) * math.sin(phi_b) - math.sin(phi_a) * math.cos(phi_b) * math.cos(d_lambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
