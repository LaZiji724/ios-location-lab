"""
打包脚本里"用户数据要不要跟着包走"的测试。

存在的理由：出包是**发给别人的动作**，而 data/ 里可能有开发者填过的高德 key
（能花钱的凭证）、测试路线、本机痕迹。第一版的做法是"一律删掉"，最安全；
后来加了 --keep-data 按需保留（最常见的需求是把收藏地点分发给同事），
这道口子必须被测试钉住：

  - 默认必须什么都不带
  - 点名才带，且只带点名的那几个
  - **带 config.json 时必须抹掉高德 key**

测试用临时目录，绝不碰项目里真实的 data/。
注意 `packaging` 这个目录名和 PyPI 上的 `packaging` 包同名（而且没 __init__.py），
所以这里用 importlib 按路径加载脚本，避免把真正的 packaging 库顶掉。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location(
    "ios_location_lab_build", REPO_ROOT / "packaging" / "build.py"
)
build = importlib.util.module_from_spec(spec)
sys.modules["ios_location_lab_build"] = build
spec.loader.exec_module(build)  # type: ignore[union-attr]


class PackagingDataTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)

        # 假的"本机 data/"
        source = root / "data"
        source.mkdir()
        (source / "favorites.json").write_text(
            json.dumps([{"id": "a1", "name": "嘉定同济大学"}], ensure_ascii=False), encoding="utf-8"
        )
        (source / "presets.json").write_text("[]", encoding="utf-8")
        (source / "config.json").write_text(
            json.dumps(
                {
                    "motion": {"tick_hz": 20.0},
                    "geocoder": {"provider": "amap", "amap_key": "SECRET-KEY-123", "city": ""},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (source / "routes").mkdir()
        (source / "routes" / "x.gpx").write_text("<gpx/>", encoding="utf-8")

        # 假的"产物目录"（含冒烟测试遗留的 data/，用来验证"先清再拷"）
        app_dir = root / "dist" / "ios-location-lab"
        (app_dir / "data").mkdir(parents=True)
        (app_dir / "data" / "stale.json").write_text("{}", encoding="utf-8")

        self.root, self.app_dir, self.source = root, app_dir, source

        # 把脚本里的模块级路径常量指到临时目录
        self._saved = (build.ROOT, build.APP_DIR)
        build.ROOT = root
        build.APP_DIR = app_dir

    def tearDown(self) -> None:
        build.ROOT, build.APP_DIR = self._saved
        self._tmp.cleanup()

    @property
    def data_dir(self) -> Path:
        return self.app_dir / "data"

    def test_默认不带任何用户数据(self):
        build.prepare_data_dir(set())
        self.assertFalse(self.data_dir.exists(), "默认不该带 data/ 出去")

    def test_清理掉产物里遗留的数据(self):
        """在 dist 目录里跑过 exe 之后会留一份本机数据，必须先清掉。"""
        build.prepare_data_dir({"favorites.json"})
        self.assertFalse((self.data_dir / "stale.json").exists())

    def test_点名才带且只带点名的(self):
        build.prepare_data_dir({"favorites.json"})
        self.assertTrue((self.data_dir / "favorites.json").exists())
        self.assertFalse((self.data_dir / "presets.json").exists())
        self.assertFalse((self.data_dir / "config.json").exists())
        self.assertFalse((self.data_dir / "routes").exists())

    def test_收藏内容原样保留(self):
        build.prepare_data_dir({"favorites.json"})
        copied = json.loads((self.data_dir / "favorites.json").read_text(encoding="utf-8"))
        self.assertEqual([{"id": "a1", "name": "嘉定同济大学"}], copied)

    def test_目录也能带(self):
        build.prepare_data_dir({"routes"})
        self.assertTrue((self.data_dir / "routes" / "x.gpx").exists())

    def test_带config时必须抹掉高德key(self):
        """key 是能花钱的凭证，而填它的人不会想到自己填的 key 会跟着包发给别人。"""
        build.prepare_data_dir({"config.json"})

        copied = json.loads((self.data_dir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual("", copied["geocoder"]["amap_key"], "分发包里不能带真实 key")
        self.assertEqual("amap", copied["geocoder"]["provider"], "抹 key 不该顺手改别的字段")
        self.assertEqual(20.0, copied["motion"]["tick_hz"])

    def test_抹key不修改本机的原文件(self):
        """本机数据是用户的工作副本，打包过程绝不能就地改它。"""
        build.prepare_data_dir({"config.json"})
        original = json.loads((self.source / "config.json").read_text(encoding="utf-8"))
        self.assertEqual("SECRET-KEY-123", original["geocoder"]["amap_key"])

    def test_点名的文件不存在时跳过而不是崩(self):
        build.prepare_data_dir({"favorites.json", "presets.json"})
        (self.source / "favorites.json").unlink()
        build.prepare_data_dir({"favorites.json"})  # 不该抛


class KeepDataWhitelistTest(unittest.TestCase):
    def test_白名单里包含收藏地点(self):
        self.assertIn("favorites.json", build.IMPORTABLE_DATA)

    def test_敏感字段清单不为空(self):
        """这份清单是凭证外泄的最后一道闸，不该被清空。"""
        self.assertIn("amap_key", build._SENSITIVE_CONFIG_KEYS)


class LauncherScriptTest(unittest.TestCase):
    """macOS Finder 双击入口的回归测试。"""

    def setUp(self) -> None:
        self.raw = build.LAUNCHER.read_bytes()
        self.text = self.raw.decode("utf-8")

    def test_使用zsh且为UTF8(self):
        self.assertTrue(self.text.startswith("#!/bin/zsh\n"))
        self.assertIn("启动", self.text)

    def test_使用脚本所在目录且检查主程序(self):
        self.assertIn('cd "$(dirname "$0")"', self.text)
        self.assertIn('[[ ! -x "./ios-location-lab" ]]', self.text)

    def test_不包含Windows启动依赖(self):
        self.assertNotIn(".exe", self.text)
        self.assertNotIn("iTunes", self.text)
        self.assertNotIn("Apple Mobile Device Service", self.text)


class ZipLayoutTest(PackagingDataTest):
    """解压出来应该是「iOS虚拟定位工具/」这样一个一眼认得的目录。"""

    def test_zip最外层是好认的文件夹名(self):
        import zipfile

        executable = self.app_dir / "ios-location-lab"
        executable.write_bytes(b"#!/bin/zsh\n")
        executable.chmod(0o755)
        launcher = self.app_dir / "启动.command"
        launcher.write_bytes(b"#!/bin/zsh\n")
        launcher.chmod(0o755)
        build.DIST = self.root / "dist"

        zip_path = build.make_zip()
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()

        top = {name.split("/")[0] for name in names}
        self.assertEqual({build.ZIP_ROOT}, top, "外层只应有一个目录")
        self.assertIn(f"{build.ZIP_ROOT}/ios-location-lab", names)
        self.assertIn(f"{build.ZIP_ROOT}/启动.command", names)


if __name__ == "__main__":
    unittest.main(verbosity=2)
