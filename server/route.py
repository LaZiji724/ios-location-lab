"""
路线模型与 GPX 读写。

一条路线就是一串 WGS-84 坐标点（GPX 本身就是 WGS-84 基准，和我们下发给设备的
坐标系一致，所以 GPX 不需要任何坐标转换）。

核心是 RouteTrack：把折线预先算好累计长度，之后就能 O(log n) 地回答
"沿这条路走了 d 米之后，我在哪、朝哪个方向"。路线回放的每帧都要问这两个问题。
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field

import gpxpy

from .geo import bearing_deg, distance_m

# 相邻两点近到这个距离就当作同一点，避免出现零长度段导致插值除零
_MIN_SEGMENT_M = 1e-6


@dataclass
class RouteTrack:
    """一条折线路线，带累计里程索引。"""

    points: list[tuple[float, float]]  # [(lat, lon), ...] WGS-84
    name: str = "未命名路线"

    # 由 __post_init__ 算出的累计里程表：cum[i] 表示从起点走到 points[i] 的米数
    _cumulative: list[float] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        if len(self.points) < 2:
            raise ValueError("路线至少需要两个点")

        self._cumulative = [0.0]
        for start, end in zip(self.points, self.points[1:]):
            step = distance_m(*start, *end)
            self._cumulative.append(self._cumulative[-1] + step)

        if self.total_length <= _MIN_SEGMENT_M:
            raise ValueError("路线总长度为 0，所有点几乎重合")

    @property
    def total_length(self) -> float:
        """路线总长，米。"""
        return self._cumulative[-1]

    @property
    def start(self) -> tuple[float, float]:
        return self.points[0]

    @property
    def end(self) -> tuple[float, float]:
        return self.points[-1]

    def position_at(self, travelled: float) -> tuple[float, float]:
        """沿路线走了 travelled 米之后的位置，超出两端则夹在端点。"""
        if travelled <= 0:
            return self.points[0]
        if travelled >= self.total_length:
            return self.points[-1]

        # 二分找到所在段，再在段内做线性插值
        index = bisect.bisect_right(self._cumulative, travelled) - 1
        segment_length = self._cumulative[index + 1] - self._cumulative[index]
        ratio = (travelled - self._cumulative[index]) / segment_length

        start, end = self.points[index], self.points[index + 1]
        return (
            start[0] + (end[0] - start[0]) * ratio,
            start[1] + (end[1] - start[1]) * ratio,
        )

    def bearing_at(self, travelled: float) -> float:
        """在 travelled 米处的行进方位角（真北起算顺时针）。

        注意设备端的定位接口**没有航向字段**，所以手机的指南针朝向完全由
        连续两点的位移方向决定 —— 站着不动时朝向不会更新。
        """
        if travelled >= self.total_length:
            index = len(self.points) - 2
        else:
            index = max(0, bisect.bisect_right(self._cumulative, travelled) - 1)

        return bearing_deg(*self.points[index], *self.points[index + 1])

    def turn_angle_at(self, travelled: float, lookahead: float) -> float:
        """前方 lookahead 米内最急的转角，度。

        直线返回 0，直角弯返回 90，掉头返回 180。
        用来做过弯减速 —— 真车过弯要减速，直角弯全速冲过去一眼就看出是模拟的。
        """
        if len(self.points) < 3:
            return 0.0

        index = max(0, min(bisect.bisect_right(self._cumulative, travelled) - 1, len(self.points) - 3))
        horizon = travelled + max(0.0, lookahead)
        sharpest = 0.0

        for i in range(index, len(self.points) - 2):
            vertex_distance = self._cumulative[i + 1]
            if vertex_distance < travelled:
                continue
            if vertex_distance > horizon:
                break

            incoming = bearing_deg(*self.points[i], *self.points[i + 1])
            outgoing = bearing_deg(*self.points[i + 1], *self.points[i + 2])
            # 归一化到 -180..180 后取绝对值，避免 350° 与 10° 被当成大转角
            delta = abs((outgoing - incoming + 180.0) % 360.0 - 180.0)
            sharpest = max(sharpest, delta)

        return sharpest

    def resampled(self, spacing: float) -> list[tuple[float, float]]:
        """按固定间距重采样，用于把稀疏的路线点变密（例如 GPX 只有几个拐点）。"""
        if spacing <= 0:
            raise ValueError("间距必须为正数")

        count = max(2, math.ceil(self.total_length / spacing) + 1)
        # 等分总长，最后一点强制落在终点上，避免累计误差让终点差几十厘米
        return [self.position_at(self.total_length * i / (count - 1)) for i in range(count)]

    # ---------- GPX ----------

    @classmethod
    def from_gpx(cls, text: str) -> RouteTrack:
        """解析 GPX 文本。取第一条轨迹的第一个分段。

        GPX 是 WGS-84 基准，与设备所需坐标系一致，无需转换。
        """
        gpx = gpxpy.parse(text)
        for track in gpx.tracks:
            for segment in track.segments:
                if len(segment.points) >= 2:
                    return cls(
                        points=[(p.latitude, p.longitude) for p in segment.points],
                        name=track.name or gpx.name or "导入的路线",
                    )
        raise ValueError("GPX 里没有可用的轨迹（至少需要一条含两个点的轨迹段）")

    def to_gpx(self) -> str:
        """导出为 GPX 文本。"""
        gpx = gpxpy.gpx.GPX()
        track = gpxpy.gpx.GPXTrack(name=self.name)
        gpx.tracks.append(track)
        segment = gpxpy.gpx.GPXTrackSegment()
        track.segments.append(segment)

        for latitude, longitude in self.points:
            segment.points.append(gpxpy.gpx.GPXTrackPoint(latitude=latitude, longitude=longitude))

        return gpx.to_xml()

    @classmethod
    def from_track_log(cls, points: list[tuple[float, float]], name: str = "已走轨迹") -> RouteTrack:
        """从轨迹记录（例如摇杆走过留下的一串点）构造路线。"""
        # 去掉相邻的重复点，否则累计里程里会出现零长度段
        cleaned: list[tuple[float, float]] = []
        for point in points:
            if not cleaned or distance_m(*cleaned[-1], *point) > _MIN_SEGMENT_M:
                cleaned.append(point)

        if len(cleaned) < 2:
            raise ValueError("轨迹点太少，无法构成路线")
        return cls(points=cleaned, name=name)
