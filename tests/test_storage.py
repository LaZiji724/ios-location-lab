"""
持久化与场景库的测试。

用临时目录，不碰项目里真实的 data/。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.config import Settings  # noqa: E402
from server.library import Library  # noqa: E402
from server.storage import read_json, write_json  # noqa: E402


class TestStorage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_文件不存在时返回默认值(self):
        self.assertEqual([], read_json(self.dir / "没有这个文件.json", []))

    def test_写入后能读回(self):
        path = self.dir / "a.json"
        write_json(path, {"中文": "值", "数字": 1})
        self.assertEqual({"中文": "值", "数字": 1}, read_json(path, {}))

    def test_写入是原子替换_不留临时文件(self):
        path = self.dir / "a.json"
        write_json(path, {"x": 1})
        write_json(path, {"x": 2})
        self.assertEqual({"x": 2}, read_json(path, {}))
        leftovers = list(self.dir.glob("*.tmp"))
        self.assertEqual([], leftovers, "不该留下临时文件")

    def test_损坏的文件会被备份而不是静默丢弃(self):
        path = self.dir / "broken.json"
        path.write_text("{ 这不是合法 json", encoding="utf-8")

        self.assertEqual({}, read_json(path, {}))
        self.assertTrue(
            (self.dir / "broken.json.corrupt").exists(),
            "损坏文件应被改名保留，用户至少还能去捞数据",
        )

    def test_中文不被转义成ascii(self):
        """文件是给人看的，中文直接存原字符。"""
        path = self.dir / "a.json"
        write_json(path, {"名字": "天安门"})
        self.assertIn("天安门", path.read_text(encoding="utf-8"))


class TestSettingsPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _settings(self) -> Settings:
        s = Settings()
        s.data_dir = self.dir
        return s

    def test_首次载入会生成默认配置文件(self):
        s = self._settings()
        self.assertFalse(s.config_path.exists())
        s.load()
        self.assertTrue(s.config_path.exists(), "首次运行应把默认配置写出来，用户才找得到这个文件")
        self.assertIn("motion", json.loads(s.config_path.read_text(encoding="utf-8")))

    def test_保存后能载入回来(self):
        s = self._settings()
        s.apply_motion({"acceleration": 3.5, "noise_sigma_m": 2.0})
        s.default_tile_source = "gaode"
        s.geocoder_provider = "amap"
        s.amap_key = "abc123"
        s.geocode_city = "北京"
        s.save()

        restored = self._settings()
        restored.load()

        self.assertAlmostEqual(3.5, restored.acceleration)
        self.assertAlmostEqual(2.0, restored.noise_sigma_m)
        self.assertEqual("gaode", restored.default_tile_source)
        self.assertEqual("amap", restored.geocoder_provider)
        self.assertEqual("abc123", restored.amap_key)
        self.assertEqual("北京", restored.geocode_city)

    def test_配置文件里的非法值会被忽略(self):
        """这个文件用户是可以手改的，一个笔误不该让服务起不来。"""
        s = self._settings()
        s.save()
        s.config_path.write_text(
            json.dumps({"tile_source": "根本不存在的底图", "geocoder": {"provider": "乱写"}}),
            encoding="utf-8",
        )

        restored = self._settings()
        restored.load()
        self.assertEqual("osm", restored.default_tile_source, "非法底图应退回默认值")
        self.assertEqual("nominatim", restored.geocoder_provider, "非法服务商应退回默认值")

    def test_配置文件内容不是对象时不影响启动(self):
        s = self._settings()
        s.config_path.parent.mkdir(parents=True, exist_ok=True)
        s.config_path.write_text("[1, 2, 3]", encoding="utf-8")
        s.load()  # 不该抛异常
        self.assertEqual("osm", s.default_tile_source)


class TestLibrary(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.lib = Library(self.dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---------- 收藏 ----------

    def test_收藏增删查(self):
        self.assertEqual([], self.lib.list_favorites())

        item = self.lib.add_favorite("天安门", 39.907505, 116.391276, "起点")
        self.assertTrue(item["id"])
        self.assertEqual("天安门", item["name"])
        self.assertEqual(1, len(self.lib.list_favorites()))

        self.assertTrue(self.lib.remove_favorite(item["id"]))
        self.assertEqual([], self.lib.list_favorites())

    def test_删除不存在的收藏返回False(self):
        self.assertFalse(self.lib.remove_favorite("不存在"))

    def test_收藏没名字时用坐标兜底(self):
        item = self.lib.add_favorite("   ", 39.9, 116.4)
        self.assertIn("39.9", item["name"])

    def test_收藏持久化到磁盘(self):
        self.lib.add_favorite("国贸", 39.907016, 116.455647)
        self.assertTrue((self.dir / "favorites.json").exists())
        # 换一个实例读，验的是真的落盘了
        self.assertEqual(1, len(Library(self.dir).list_favorites()))

    # ---------- 预设 ----------

    def test_预设新建与覆盖(self):
        created = self.lib.save_preset({"name": "场景A", "mode": "fixed", "latitude": 1.0, "longitude": 2.0})
        self.assertEqual(1, len(self.lib.list_presets()))

        updated = self.lib.save_preset(
            {"id": created["id"], "name": "场景A改", "mode": "fixed", "latitude": 3.0, "longitude": 4.0}
        )
        self.assertEqual(created["id"], updated["id"])
        self.assertEqual(1, len(self.lib.list_presets()), "传了 id 应当覆盖而不是新增")
        self.assertEqual("场景A改", self.lib.list_presets()[0]["name"])

    def test_预设删除(self):
        created = self.lib.save_preset({"name": "x", "mode": "fixed", "latitude": 1.0, "longitude": 2.0})
        self.assertTrue(self.lib.remove_preset(created["id"]))
        self.assertEqual([], self.lib.list_presets())

    # ---------- 路线库 ----------

    def test_路线保存与载入(self):
        points = [(39.9075, 116.3913), (39.9075, 116.4000), (39.9080, 116.4100)]
        saved = self.lib.save_route("长安街", points)

        self.assertEqual("长安街", saved["name"])
        self.assertEqual(3, saved["points"])
        self.assertGreater(saved["total_length"], 0)

        track = self.lib.load_route(saved["id"])
        self.assertEqual(3, len(track.points))
        for original, back in zip(points, track.points):
            self.assertAlmostEqual(original[0], back[0], places=6)
            self.assertAlmostEqual(original[1], back[1], places=6)

    def test_路线列表带元数据(self):
        self.lib.save_route("测试路线", [(0.0, 0.0), (0.0, 0.01)])
        listing = self.lib.list_routes()
        self.assertEqual(1, len(listing))
        self.assertEqual("测试路线", listing[0]["name"])
        self.assertEqual(2, listing[0]["points"])
        self.assertIn("total_length", listing[0])

    def test_空路线库返回空列表(self):
        self.assertEqual([], self.lib.list_routes())

    def test_删除路线(self):
        saved = self.lib.save_route("x", [(0.0, 0.0), (0.0, 0.01)])
        self.assertTrue(self.lib.remove_route(saved["id"]))
        self.assertEqual([], self.lib.list_routes())
        self.assertFalse(self.lib.remove_route(saved["id"]))

    def test_路径穿越会被拒绝(self):
        """路线 id 来自 URL，不做校验的话就能读写 data/ 之外的任意文件。"""
        for evil in ["../../etc/passwd", "..\\..\\windows\\system32", "a/b", "a.b"]:
            with self.assertRaises(ValueError, msg=f"{evil} 应当被拒绝"):
                self.lib.load_route(evil)

    def test_坏文件不影响整个列表(self):
        """data/routes/ 下的文件用户可以自己往里丢，坏的不能把列表搞挂。"""
        self.lib.save_route("好路线", [(0.0, 0.0), (0.0, 0.01)])
        (self.dir / "routes" / "坏文件.gpx").write_text("这不是 gpx", encoding="utf-8")

        listing = self.lib.list_routes()
        self.assertEqual(1, len(listing), "应跳过坏文件并保住好文件")
        self.assertEqual("好路线", listing[0]["name"])

    def test_手工丢进去的gpx会被识别(self):
        """不建索引文件就是为了这个：外部工具导出的 GPX 丢进去就能用。"""
        source = Library(self.dir)
        saved = source.save_route("外部路线", [(0.0, 0.0), (0.0, 0.01)])
        gpx = (self.dir / "routes" / f"{saved['id']}.gpx").read_text(encoding="utf-8")

        # 换个文件名模拟"从别处拷进来的"
        (self.dir / "routes" / "手动放入的.gpx").write_text(gpx, encoding="utf-8")

        names = {item["name"] for item in self.lib.list_routes()}
        self.assertIn("外部路线", names)
        self.assertEqual(2, len(self.lib.list_routes()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
