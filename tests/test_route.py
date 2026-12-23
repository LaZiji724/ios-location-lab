"""
RouteTrack 与 GPX 读写的测试。

路线回放的每一帧都要问"走了 d 米之后我在哪、朝哪个方向"，这两个问题答错
不会报错、只会让手机走到错误的地方，所以必须用可手算的几何值钉死。
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.geo import EARTH_RADIUS_M, bearing_deg, distance_m  # noqa: E402
from server.route import RouteTrack  # noqa: E402

METERS_PER_DEG_LAT = math.pi * EARTH_RADIUS_M / 180.0  # 111194.9 米


class TestRouteTrackGeometry(unittest.TestCase):
    def setUp(self) -> None:
        # 赤道上沿纬线（正东）1 度，再折向北 1 度，形成一个直角拐弯
        self.track = RouteTrack(points=[(0.0, 0.0), (0.0, 1.0), (1.0, 1.0)], name="直角")

    def test_总长等于两段之和(self):
        first = distance_m(0.0, 0.0, 0.0, 1.0)
        second = distance_m(0.0, 1.0, 1.0, 1.0)
        self.assertAlmostEqual(self.track.total_length, first + second, places=6)

    def test_起点与终点(self):
        self.assertEqual((0.0, 0.0), self.track.start)
        self.assertEqual((1.0, 1.0), self.track.end)

    def test_负距离夹到起点(self):
        self.assertEqual((0.0, 0.0), self.track.position_at(-500.0))

    def test_超出总长夹到终点(self):
        self.assertEqual((1.0, 1.0), self.track.position_at(self.track.total_length + 9999.0))

    def test_第一段中点(self):
        """走一半第一段，应在赤道、经度 0.5 处。"""
        half = distance_m(0.0, 0.0, 0.0, 1.0) / 2
        lat, lon = self.track.position_at(half)
        self.assertAlmostEqual(lat, 0.0, places=9)
        self.assertAlmostEqual(lon, 0.5, places=6)

    def test_拐点处位置精确落在顶点(self):
        """走到第一段末了，应正好在拐点 (0,1)，不能因为插值误差偏离。"""
        corner = distance_m(0.0, 0.0, 0.0, 1.0)
        lat, lon = self.track.position_at(corner)
        self.assertAlmostEqual(lat, 0.0, places=9)
        self.assertAlmostEqual(lon, 1.0, places=9)

    def test_第二段中点(self):
        corner = distance_m(0.0, 0.0, 0.0, 1.0)
        half = distance_m(0.0, 1.0, 1.0, 1.0) / 2
        lat, lon = self.track.position_at(corner + half)
        self.assertAlmostEqual(lat, 0.5, places=6)
        self.assertAlmostEqual(lon, 1.0, places=9)

    def test_方位角在拐弯前后都是对的(self):
        """第一段朝正东（90°），第二段朝正北（0°）。"""
        corner = distance_m(0.0, 0.0, 0.0, 1.0)
        self.assertAlmostEqual(self.track.bearing_at(corner * 0.5), 90.0, delta=0.01)
        self.assertAlmostEqual(
            self.track.bearing_at(corner + (self.track.total_length - corner) * 0.5), 0.0, delta=0.01
        )

    def test_重采样点数与间距相符(self):
        spacing = 1000.0
        resampled = self.track.resampled(spacing)
        expected = math.ceil(self.track.total_length / spacing) + 1
        self.assertEqual(len(resampled), expected)
        self.assertAlmostEqual(resampled[0][0], 0.0, places=9)
        # 最后一点必须精确落在终点，否则累计误差会让终点差出一截
        self.assertAlmostEqual(resampled[-1][0], 1.0, places=6)
        self.assertAlmostEqual(resampled[-1][1], 1.0, places=6)

    def test_重采样后相邻点间距大致均匀(self):
        resampled = self.track.resampled(2000.0)
        gaps = [distance_m(*a, *b) for a, b in zip(resampled, resampled[1:])]
        self.assertLess(max(gaps) - min(gaps), 2000.0 * 0.15, "间距波动过大")


class TestRouteTrackConstruction(unittest.TestCase):
    def test_少于两个点报错(self):
        with self.assertRaises(ValueError):
            RouteTrack(points=[(0.0, 0.0)])

    def test_所有点重合报错(self):
        with self.assertRaises(ValueError):
            RouteTrack(points=[(1.0, 1.0), (1.0, 1.0), (1.0, 1.0)])

    def test_从轨迹记录构造会去掉重复点(self):
        track = RouteTrack.from_track_log(
            [(0.0, 0.0), (0.0, 0.0), (0.0, 0.5), (0.0, 0.5), (0.0, 1.0)]
        )
        self.assertEqual(3, len(track.points))

    def test_轨迹点太少报错(self):
        with self.assertRaises(ValueError):
            RouteTrack.from_track_log([(0.0, 0.0), (0.0, 0.0)])


class TestGpx(unittest.TestCase):
    def setUp(self) -> None:
        self.track = RouteTrack(points=[(39.907505, 116.391276), (39.908505, 116.392276)], name="测试路线")

    def test_gpx往返保持坐标(self):
        restored = RouteTrack.from_gpx(self.track.to_gpx())
        self.assertEqual(len(self.track.points), len(restored.points))
        for original, back in zip(self.track.points, restored.points):
            self.assertAlmostEqual(original[0], back[0], places=6)
            self.assertAlmostEqual(original[1], back[1], places=6)

    def test_gpx往返保持名称(self):
        restored = RouteTrack.from_gpx(self.track.to_gpx())
        self.assertEqual("测试路线", restored.name)

    def test_解析非法gpx报错(self):
        with self.assertRaises(Exception):
            RouteTrack.from_gpx("<gpx>这不是合法的 gpx</gpx>")

    def test_解析缺少轨迹的gpx报错(self):
        empty = '<?xml version="1.0"?><gpx version="1.1"><trk><name>空</name></trk></gpx>'
        with self.assertRaises(ValueError):
            RouteTrack.from_gpx(empty)


if __name__ == "__main__":
    unittest.main(verbosity=2)
