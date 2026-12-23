"""
地址搜索的测试。

**不发真实网络请求** —— 用 mock 顶掉 HTTP 层，只验解析、坐标转换和错误映射。
真实可达性由 tools/ 下的探测脚本负责，不该混进单元测试（会随网络抖动而红）。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.geo import distance_m, wgs84_to_gcj02  # noqa: E402
from server.geocode import (  # noqa: E402
    AmapGeocoder,
    GeocodeError,
    NominatimGeocoder,
    build_geocoder,
)


class TestAmapParsing(unittest.TestCase):
    def test_解析正常坐标(self):
        self.assertEqual((116.397451, 39.908724), AmapGeocoder._parse_location("116.397451,39.908724"))

    def test_无坐标时返回None(self):
        """高德的 location 在纯行政区名等条目上会是空数组或空串，不是字符串。"""
        for bad in ["", "  ", [], {}, None, "没有逗号", "abc,def", "116.397"]:
            self.assertIsNone(AmapGeocoder._parse_location(bad), f"{bad!r} 应当解析失败")


class TestAmapSearch(unittest.IsolatedAsyncioTestCase):
    """用假的响应体验证：解析、GCJ-02 → WGS-84 转换、错误映射。"""

    POI_RESPONSE = {
        "status": "1",
        "pois": [
            {
                "name": "天安门",
                "location": "116.397517,39.908906",
                "pname": "北京市",
                "cityname": "北京市",
                "adname": "东城区",
                "address": "东长安街",
            },
            # 没有坐标的条目应当被跳过而不是让整次搜索失败
            {"name": "北京市", "location": [], "adname": "北京市"},
        ],
    }

    async def test_搜索结果坐标已转成wgs84(self):
        geocoder = AmapGeocoder("fake_key")
        with patch.object(AmapGeocoder, "_get_json", return_value=self.POI_RESPONSE):
            results = await geocoder.search("天安门")

        self.assertEqual(1, len(results), "无坐标的条目应被跳过")
        item = results[0]
        self.assertEqual("天安门", item.name)
        self.assertEqual("gcj02", item.raw_crs)

        # 关键断言：下发的坐标必须是 WGS-84，且与原始 GCJ-02 差几百米。
        # 若哪天有人删掉那步转换，这里会立刻红。
        shift = distance_m(item.latitude, item.longitude, item.raw_latitude, item.raw_longitude)
        self.assertGreater(shift, 100.0, "看来 GCJ-02 → WGS-84 的转换没生效")
        self.assertLess(shift, 800.0, "偏移量级不对")

        # 反向验证：把结果再转回 GCJ-02 应回到原始值附近
        back_lat, back_lon = wgs84_to_gcj02(item.latitude, item.longitude)
        self.assertAlmostEqual(back_lat, item.raw_latitude, places=5)
        self.assertAlmostEqual(back_lon, item.raw_longitude, places=5)

    async def test_地址拼接了省市区(self):
        geocoder = AmapGeocoder("fake_key")
        with patch.object(AmapGeocoder, "_get_json", return_value=self.POI_RESPONSE):
            results = await geocoder.search("天安门")
        self.assertIn("北京市", results[0].address)
        self.assertIn("东城区", results[0].address)

    async def test_无key时给出可操作的提示(self):
        geocoder = AmapGeocoder("")
        with self.assertRaises(GeocodeError) as ctx:
            await geocoder.search("天安门")
        self.assertIn("console.amap.com", str(ctx.exception), "错误信息要告诉用户去哪申请 key")

    async def test_无效key翻译成中文提示(self):
        geocoder = AmapGeocoder("bad")
        with patch.object(
            AmapGeocoder, "_get_json", return_value={"status": "0", "info": "INVALID_USER_KEY"}
        ):
            with self.assertRaises(GeocodeError) as ctx:
                await geocoder.search("x")
        message = str(ctx.exception)
        self.assertNotIn("INVALID_USER_KEY", message, "不该把原始错误码直接甩给用户")
        self.assertIn("Web 服务", message)

    async def test_未知错误码原样带出(self):
        geocoder = AmapGeocoder("k")
        with patch.object(
            AmapGeocoder, "_get_json", return_value={"status": "0", "info": "某个新错误码"}
        ):
            with self.assertRaises(GeocodeError) as ctx:
                await geocoder.search("x")
        self.assertIn("某个新错误码", str(ctx.exception))

    async def test_输入提示会跳过无坐标条目(self):
        geocoder = AmapGeocoder("k")
        tips = {
            "status": "1",
            "tips": [
                {"name": "国贸", "district": "北京市朝阳区", "location": "116.461,39.909", "address": ""},
                {"name": "北京市", "district": "北京市", "location": [], "address": []},
            ],
        }
        with patch.object(AmapGeocoder, "_get_json", return_value=tips):
            results = await geocoder.suggest("国贸")
        self.assertEqual(1, len(results))
        self.assertEqual("国贸", results[0].name)
        self.assertEqual("gcj02", results[0].raw_crs)


class TestNominatimParsing(unittest.IsolatedAsyncioTestCase):
    RESPONSE = [
        {
            "lat": "39.9073590",
            "lon": "116.3912630",
            "display_name": "天安门, 西长安街, 东城区, 北京市, 中国",
            "name": "天安门",
            "type": "city",
        },
        # 缺经纬度的条目应当被跳过
        {"display_name": "坏数据"},
    ]

    async def test_坐标直接就是wgs84_不做转换(self):
        geocoder = NominatimGeocoder()
        with patch.object(NominatimGeocoder, "_get_json", return_value=self.RESPONSE):
            results = await geocoder.search("天安门")

        self.assertEqual(1, len(results))
        item = results[0]
        self.assertEqual("wgs84", item.raw_crs)
        self.assertAlmostEqual(39.9073590, item.latitude, places=6)
        # 原始值与转换值应完全相同 —— Nominatim 本来就是 WGS-84
        self.assertEqual(item.latitude, item.raw_latitude)
        self.assertEqual(item.longitude, item.raw_longitude)

    async def test_没有独立名称时从地址里取(self):
        geocoder = NominatimGeocoder()
        payload = [{"lat": "1.0", "lon": "2.0", "display_name": "某某路 1 号, 某市, 中国"}]
        with patch.object(NominatimGeocoder, "_get_json", return_value=payload):
            results = await geocoder.search("某某路")
        self.assertEqual("某某路 1 号", results[0].name)

    async def test_返回结构异常时返回空列表(self):
        geocoder = NominatimGeocoder()
        with patch.object(NominatimGeocoder, "_get_json", return_value={"不是": "列表"}):
            self.assertEqual([], await geocoder.search("x"))


class TestFactory(unittest.TestCase):
    def test_按名字构造(self):
        self.assertIsInstance(build_geocoder("nominatim"), NominatimGeocoder)
        self.assertIsInstance(build_geocoder("amap", "key"), AmapGeocoder)

    def test_未知服务商退回免密钥的那个(self):
        """至少保证能搜 —— 总比抛异常让用户卡住强。"""
        self.assertIsInstance(build_geocoder("不存在的服务商"), NominatimGeocoder)

    def test_两种服务商的坐标基准标注正确(self):
        self.assertEqual("wgs84", build_geocoder("nominatim").crs)
        self.assertEqual("gcj02", build_geocoder("amap", "k").crs)
        self.assertFalse(build_geocoder("nominatim").requires_key)
        self.assertTrue(build_geocoder("amap", "k").requires_key)


if __name__ == "__main__":
    unittest.main(verbosity=2)
