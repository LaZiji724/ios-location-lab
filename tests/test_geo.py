"""
geo 模块的验证测试。

放在 tests/ 下，用标准库 unittest 跑，不额外引依赖：
    .venv/bin/python -m unittest discover -s tests -v

测试分两类，两类都要有：
1. **性质测试** —— 往返一致、方向正确、量纲正确。这类不依赖任何记忆中的
   参考数值，抓的是符号写反、经纬度传反、漏 cos 修正这类结构性错误。
2. **实数基准测试** —— 用可手算的解析值（1 度纬线 ≈ 111.19 km）对拍，
   抓的是公式整体量级错误。
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.geo import (  # noqa: E402
    EARTH_RADIUS_M,
    bd09_to_wgs84,
    bearing_deg,
    distance_m,
    gcj02_to_bd09,
    gcj02_to_wgs84,
    offset_position,
    out_of_china,
    wgs84_to_bd09,
    wgs84_to_gcj02,
)

# 覆盖不同纬度、不同经度的国内样本：北京、上海、广州、乌鲁木齐、哈尔滨
CHINA_SAMPLES = [
    (39.907505, 116.391276),  # 北京 天安门
    (31.230416, 121.473701),  # 上海 人民广场
    (23.129163, 113.264435),  # 广州 越秀
    (43.825592, 87.616848),  # 乌鲁木齐
    (45.803775, 126.534967),  # 哈尔滨
]

# 每度纬线长度（米），由球面几何解析可得：πR/180
METERS_PER_DEG_LAT = math.pi * EARTH_RADIUS_M / 180.0


class TestOutOfChina(unittest.TestCase):
    def test_国内坐标判定为境内(self):
        for lat, lon in CHINA_SAMPLES:
            self.assertFalse(out_of_china(lat, lon), f"{lat},{lon} 应判为境内")

    def test_境外坐标判定为境外(self):
        for name, lat, lon in [
            ("东京", 35.6762, 139.6503),
            ("纽约", 40.7128, -74.0060),
            ("伦敦", 51.5074, -0.1278),
            ("悉尼", -33.8688, 151.2093),
        ]:
            self.assertTrue(out_of_china(lat, lon), f"{name} 应判为境外")


class TestGcj02(unittest.TestCase):
    def test_往返一致_误差在亚米级(self):
        """WGS → GCJ → WGS 必须回到原点。这条能抓住迭代逼近写错/不收敛。"""
        for lat, lon in CHINA_SAMPLES:
            back_lat, back_lon = gcj02_to_wgs84(*wgs84_to_gcj02(lat, lon))
            self.assertAlmostEqual(lat, back_lat, places=6, msg=f"{lat},{lon} 纬度往返失真")
            self.assertAlmostEqual(lon, back_lon, places=6, msg=f"{lat},{lon} 经度往返失真")

    def test_境外坐标不做偏移(self):
        for lat, lon in [(35.6762, 139.6503), (40.7128, -74.0060)]:
            self.assertEqual((lat, lon), wgs84_to_gcj02(lat, lon))

    def test_偏移量量级正确(self):
        """国内 GCJ-02 偏移通常在 100–800 米。量级不对说明椭球常数或换算写错了。

        这条是防"编译能过、往返自洽、但整体差一个数量级"的那类错误 ——
        纯往返测试抓不到它，因为偏移方向反了往返照样自洽。
        """
        for lat, lon in CHINA_SAMPLES:
            g_lat, g_lon = wgs84_to_gcj02(lat, lon)
            shift = distance_m(lat, lon, g_lat, g_lon)
            self.assertGreater(shift, 100.0, f"{lat},{lon} 偏移过小，疑似未生效")
            self.assertLess(shift, 800.0, f"{lat},{lon} 偏移过大，量级有误")

    def test_北京偏移方向为东北(self):
        """北京一带 GCJ-02 相对 WGS-84 偏向东北，这是该算法的已知特征。

        专门钉住方向：如果经纬度传反或符号取反，偏移会变成西南，
        但往返测试依然全绿 —— 所以必须单独测方向。
        """
        lat, lon = 39.907505, 116.391276
        g_lat, g_lon = wgs84_to_gcj02(lat, lon)
        self.assertGreater(g_lat, lat, "纬度应偏北")
        self.assertGreater(g_lon, lon, "经度应偏东")


class TestBd09(unittest.TestCase):
    # BD-09 这层偏移的逆运算不是精确可逆的：正向用 sin(y·X_PI)、逆向用
    # sin((y-0.006)·X_PI)，两次辐角不同，所以必然留一点残差（约 1e-6 度 ≈ 11 厘米）。
    # 这是算法固有问题，所有标准实现都一样，不是精度不够。故容差取 5 位小数（度）。

    def test_gcj与bd往返一致(self):
        from server.geo import bd09_to_gcj02

        for lat, lon in CHINA_SAMPLES:
            g_lat, g_lon = wgs84_to_gcj02(lat, lon)
            back_lat, back_lon = bd09_to_gcj02(*gcj02_to_bd09(g_lat, g_lon))
            self.assertAlmostEqual(g_lat, back_lat, places=5, msg="BD-09 纬度往返失真")
            self.assertAlmostEqual(g_lon, back_lon, places=5, msg="BD-09 经度往返失真")

    def test_gcj与bd反复往返不漂移(self):
        """连做多轮转换再逆回来，误差不该累积放大。"""
        from server.geo import bd09_to_gcj02

        r_lat, r_lon = wgs84_to_gcj02(*CHINA_SAMPLES[0])
        for _ in range(5):
            r_lat, r_lon = gcj02_to_bd09(r_lat, r_lon)
        for _ in range(5):
            r_lat, r_lon = bd09_to_gcj02(r_lat, r_lon)

        origin_lat, origin_lon = wgs84_to_gcj02(*CHINA_SAMPLES[0])
        # 5 轮往返后的残差应仍在 1e-5 度量级，即没有随轮数放大
        self.assertAlmostEqual(origin_lat, r_lat, places=5)
        self.assertAlmostEqual(origin_lon, r_lon, places=5)

    def test_wgs与bd往返一致(self):
        for lat, lon in CHINA_SAMPLES:
            back_lat, back_lon = bd09_to_wgs84(*wgs84_to_bd09(lat, lon))
            self.assertAlmostEqual(lat, back_lat, places=5, msg=f"{lat},{lon} 纬度往返失真")
            self.assertAlmostEqual(lon, back_lon, places=5, msg=f"{lat},{lon} 经度往返失真")


class TestOffsetPosition(unittest.TestCase):
    def test_正北走1000米_纬度增量等于解析值(self):
        """走正北时经度不该变，纬度增量应精确等于 距离/每度纬线长度。"""
        d = 1000.0
        lat, lon = offset_position(39.907505, 116.391276, 0.0, d)
        self.assertAlmostEqual(lon, 116.391276, places=9, msg="正北行走不该改变经度")
        self.assertAlmostEqual(lat - 39.907505, d / METERS_PER_DEG_LAT, places=8)

    def test_正东走1000米_经度增量按纬度收缩(self):
        """经度方向必须乘 cos(纬度) 修正。纬度 60 处同样距离跨的经度应是赤道的两倍。"""
        d = 1000.0
        # 赤道
        _, lon_eq = offset_position(0.0, 0.0, 90.0, d)
        expected_eq = d / METERS_PER_DEG_LAT
        self.assertAlmostEqual(lon_eq, expected_eq, places=8)

        # 纬度 60：cos(60°) = 0.5，跨的经度翻倍
        lat60, lon60 = offset_position(60.0, 0.0, 90.0, d)
        self.assertAlmostEqual(lon60, expected_eq / 0.5, places=6)
        self.assertAlmostEqual(lat60, 60.0, places=9, msg="正东行走不该改变纬度")

    def test_距离为零时坐标不变(self):
        self.assertEqual((39.9, 116.4), offset_position(39.9, 116.4, 45.0, 0.0))

    def test_与haversine距离互为逆运算(self):
        """走过去再量距离，应当等于走的步长。抓的是两个公式不同源导致的偏差。"""
        for bearing in (0.0, 45.0, 90.0, 180.0, 270.0, 359.0):
            for dist in (10.0, 500.0, 5000.0):
                new_lat, new_lon = offset_position(31.230416, 121.473701, bearing, dist)
                measured = distance_m(31.230416, 121.473701, new_lat, new_lon)
                # 等距圆柱是小范围近似，误差随距离增长，5000 米处放宽到 0.1%
                self.assertLess(
                    abs(measured - dist) / dist,
                    0.001,
                    f"方位 {bearing} 距离 {dist} 自洽性超差（量得 {measured:.3f}）",
                )

    def test_多步累积与一步直达近似一致(self):
        """摇杆是按 tick 小步走的，200 步小步和 1 步大步的落点应基本重合。

        这条直接对应"丢帧会不会导致路程走短"的担忧：验证小步累积不发散。
        """
        start_lat, start_lon = 39.907505, 116.391276
        bearing, total, steps = 37.0, 2000.0, 200

        step_lat, step_lon = start_lat, start_lon
        for _ in range(steps):
            step_lat, step_lon = offset_position(step_lat, step_lon, bearing, total / steps)

        one_lat, one_lon = offset_position(start_lat, start_lon, bearing, total)

        self.assertLess(distance_m(step_lat, step_lon, one_lat, one_lon), 1.0)


class TestBearing(unittest.TestCase):
    def test_四个正方向(self):
        """走正北/正东/正南/正西，反算出的方位角应回到原值。

        容差取 0.01 度而不是更小：offset_position 用的是等距圆柱近似
        （为摇杆的米级小步优化），bearing_deg 用的是精确大圆公式，
        两个模型在 1 公里尺度上本就差约 0.004 度。这个量级对定位模拟无影响。
        """
        lat, lon = 39.907505, 116.391276
        for expected, bearing in [(0.0, 0.0), (90.0, 90.0), (180.0, 180.0), (270.0, 270.0)]:
            target = offset_position(lat, lon, bearing, 1000.0)
            self.assertAlmostEqual(
                bearing_deg(lat, lon, *target), expected, delta=0.01, msg=f"方位 {bearing} 反算不符"
            )

    def test_返回范围在0到360(self):
        lat, lon = 39.907505, 116.391276
        for bearing in range(0, 360, 17):
            target = offset_position(lat, lon, float(bearing), 1000.0)
            got = bearing_deg(lat, lon, *target)
            self.assertGreaterEqual(got, 0.0)
            self.assertLess(got, 360.0)


class TestDistance(unittest.TestCase):
    def test_同一点距离为零(self):
        self.assertEqual(0.0, distance_m(39.9, 116.4, 39.9, 116.4))

    def test_一度纬线等于解析值(self):
        """1 度纬差 ≈ 111.19 km，这是可手算的解析结果，用来钉住整体量级。"""
        self.assertAlmostEqual(distance_m(0.0, 0.0, 1.0, 0.0), METERS_PER_DEG_LAT, places=3)

    def test_赤道上一度经线等于一度纬线(self):
        """赤道上经线和纬线等长（cos(0)=1）。"""
        self.assertAlmostEqual(
            distance_m(0.0, 0.0, 0.0, 1.0), METERS_PER_DEG_LAT, places=3
        )

    def test_六十度纬线上一度经线约为赤道一半(self):
        """纬度 60 处 cos=0.5，一度经线长度约为赤道的一半。

        注意是"约为"：haversine 算的是两点间**大圆距离**，它比沿纬线圈的弧长
        略短，只有在赤道（纬线圈本身就是大圆）才严格相等。60 度处差约 0.5 米
        （相对 1e-5），所以这里用相对容差，并显式断言"不超过程度弧长"。
        """
        parallel_arc = METERS_PER_DEG_LAT / 2.0
        great_circle = distance_m(60.0, 0.0, 60.0, 1.0)

        self.assertLessEqual(great_circle, parallel_arc, "大圆距离不可能超过纬线弧长")
        self.assertLess(abs(great_circle - parallel_arc) / parallel_arc, 1e-4)

    def test_对称性(self):
        a = (39.907505, 116.391276)
        b = (31.230416, 121.473701)
        self.assertAlmostEqual(distance_m(*a, *b), distance_m(*b, *a), places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
