"""
iOS 版本适配的测试。

这个模块的价值全在"边界"上：哪个版本走哪条通道、读不到版本时怎么保守处理、
设备返回的镜像条目长什么样才算"开发者镜像"。这些判断**错了不会报错，只会让
某一台手机连不上** —— 所以每条边界都单独钉一遍。

真正的教训来自第一版：它认死了 `PersonalizedImageType == "DeveloperDiskImage"
and IsMounted` 两个键，而 `IsMounted` 在 pymobiledevice3 全源码里一次都没出现过。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import compat  # noqa: E402


class TestParseVersion(unittest.TestCase):
    def test_常规三段版本(self):
        self.assertEqual((18, 7, 8), compat.parse_version("18.7.8"))

    def test_两段版本(self):
        self.assertEqual((27, 0), compat.parse_version("27.0"))

    def test_单位数版本(self):
        self.assertEqual((27,), compat.parse_version("27"))

    def test_空值返回空元组(self):
        self.assertEqual((), compat.parse_version(""))
        self.assertEqual((), compat.parse_version(None))

    def test_非数字返回空元组(self):
        self.assertEqual((), compat.parse_version("abc"))
        self.assertEqual((), compat.parse_version("   "))

    def test_尾部有非数字就停在那里(self):
        # 设备偶尔会带后缀（beta 之类），不该因此整个解析失败
        self.assertEqual((27, 0), compat.parse_version("27.0b4"))
        self.assertEqual((18, 7), compat.parse_version("18.7 (a)"))

    def test_主版本号(self):
        self.assertEqual(18, compat.major_version("18.7.8"))
        self.assertIsNone(compat.major_version(""))
        self.assertIsNone(compat.major_version(None))


class TestProfile(unittest.TestCase):
    """通道选择的边界：正好卡在 17.0 两侧。"""

    def test_iOS17及以上走隧道加DVT(self):
        for version in ("17.0", "17.4", "18.7.8", "26.0", "27.0", "27.0b4"):
            with self.subTest(version=version):
                profile = compat.profile(version)
                self.assertTrue(profile.tunnel, version)
                self.assertEqual("dvt", profile.channel, version)
                self.assertEqual(compat.IMAGE_TYPE_MODERN, profile.image_type, version)

    def test_iOS17以下走lockdown直连(self):
        for version in ("13.5", "15.8.3", "16.7.10"):
            with self.subTest(version=version):
                profile = compat.profile(version)
                self.assertFalse(profile.tunnel, version)
                self.assertEqual("legacy", profile.channel, version)
                self.assertEqual(compat.IMAGE_TYPE_LEGACY, profile.image_type, version)

    def test_读不到版本时按现代通道处理(self):
        """取舍：当前在用的设备几乎都在 17 以上；猜错成 legacy 会得到一个含糊的
        "服务不存在"，而猜成现代会让 device.py 给出带服务名的明确报错。"""
        for version in ("", None):
            profile = compat.profile(version)
            self.assertTrue(profile.tunnel)
            self.assertEqual("dvt", profile.channel)

    def test_界面标签带上版本和通道(self):
        modern = compat.profile("18.7.8")
        self.assertIn("18", modern.label)
        self.assertIn("RSD", modern.label)

        legacy = compat.profile("16.7.10")
        self.assertIn("16", legacy.label)
        self.assertIn("lockdown", legacy.label)

        self.assertIn("未知", compat.profile("").label)

    def test_is_legacy与channel一致(self):
        self.assertTrue(compat.profile("16.7").is_legacy)
        self.assertFalse(compat.profile("18.7.8").is_legacy)


class TestLooksLikeDeveloperImage(unittest.TestCase):
    """镜像条目识别必须宽松 —— 不同 iOS 给的键名和取值都不一样。

    方向性很重要：**漏判会硬拦住一台能用的设备，误判只是让连接去试。**
    """

    def test_iOS27风格的条目(self):
        self.assertTrue(compat.looks_like_developer_image(
            {"PersonalizedImageType": "DeveloperDiskImage", "IsMounted": True}))

    def test_上游is_image_mounted使用的键(self):
        # mobile_image_mounter.py 里判断挂载用的就是 DiskImageType
        self.assertTrue(compat.looks_like_developer_image({"DiskImageType": "Personalized"}))

    def test_旧版时代的Developer类型(self):
        self.assertTrue(compat.looks_like_developer_image({"DiskImageType": "Developer"}))

    def test_只报挂载点也能认出来(self):
        self.assertTrue(compat.looks_like_developer_image({"MountPath": "/System/Developer"}))

    def test_不带类型信息的空条目不算(self):
        self.assertFalse(compat.looks_like_developer_image({}))
        self.assertFalse(compat.looks_like_developer_image({"IsMounted": True}))

    def test_其它类型的镜像不算(self):
        self.assertFalse(compat.looks_like_developer_image({"PersonalizedImageType": "Cryptex1"}))
        self.assertFalse(compat.looks_like_developer_image({"MountPath": "/private/var/foo"}))

    def test_非字典输入不炸(self):
        for value in (None, "Personalized", 42, []):
            self.assertFalse(compat.looks_like_developer_image(value))

    def test_类型键取值不是字符串时不炸(self):
        self.assertFalse(compat.looks_like_developer_image({"DiskImageType": 3}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
