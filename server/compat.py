"""iOS 版本适配 —— 同一个能力在不同 iOS 上走不同通道，规则集中在这里。

**为什么要有这个模块**

"哪些版本能用哪条通道"不是我们发明的，而是上游 pymobiledevice3 已经定死的规则，
散落在它自己的 CLI 帮助文字和 mac 版分派里：

| 能力 | iOS < 17 | iOS 17+ |
|---|---|---|
| 开发者服务怎么到达设备 | 直接走 lockdown（usbmux） | 走 RSD 用户态隧道 |
| 定位模拟走哪条通道 | lockdown 的 `com.apple.dt.simulatelocation` | DVT/DTX 的 `com.apple.instruments.server.services.LocationSimulation` |
| 开发者镜像的 ImageType | `Developer`（普通 DDI） | `Personalized`（个性化 DDI） |

依据是上游自己的代码：
- `pymobiledevice3/cli/developer/simulate_location.py` 的命令帮助写着 "on iOS versions below 17"
- `pymobiledevice3/cli/developer/dvt/simulate_location.py` 写着 "through DVT on iOS 17 and newer"
- `pymobiledevice3/services/mobile_image_mounter.py::auto_mount` 按 `< 17.0` 分派两种 mounter

**本项目第一版踩过的坑（这就是本模块存在的直接原因）**

第一版把"iOS 17+ 的通道"当成唯一通道硬写死，还自己编了一个 `IsMounted` 键来判断
开发者镜像是否挂载 —— 而 `IsMounted` 在 pymobiledevice3 全源码里一次都没出现过，
设备返回的条目结构本来就随 iOS 版本变化（上游代码里就记着 iOS 27.0 的
ImageSignature 为空、iOS 12.5.7 的 mobile_storage_proxy 会挂断连接等版本差异）。
结果就是"某台手机能完美适配、换一台就连不上"。

所以：**版本判断只在这里做，别处不许再写 `>= 17` 这类字面量。**
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "TUNNEL_MIN_MAJOR",
    "DVT_LOCATION_MIN_MAJOR",
    "IMAGE_TYPE_MODERN",
    "IMAGE_TYPE_LEGACY",
    "IMAGE_TYPE_ALIASES",
    "DEV_IMAGE_TYPE_KEYS",
    "IMAGE_VERSION_KEYS",
    "parse_version",
    "major_version",
    "Profile",
    "profile",
    "looks_like_developer_image",
]

# iOS 17.0 起开发者服务走 RSD 隧道（此前直接走 lockdown）
TUNNEL_MIN_MAJOR = 17

# iOS 17.0 起定位模拟走 DVT；更早走 lockdown 的 com.apple.dt.simulatelocation
DVT_LOCATION_MIN_MAJOR = 17

# 开发者镜像的 ImageType。两个时代叫法不同，别再自己发明第三个。
IMAGE_TYPE_MODERN = "Personalized"  # iOS 17+
IMAGE_TYPE_LEGACY = "Developer"  # iOS < 17

# 用来**宽松识别**设备返回的镜像条目：不同 iOS 版本给的键名和取值都不完全一样，
# 判定"挂没挂上"时应当在多个候选里找，而不是只认一个。
# 上游自己也不统一：mobile_image_mounter.is_image_mounted 用 DiskImageType，
# cli/mounter.py 的 query-personalization-manifest 又用 PersonalizedImageType。
DEV_IMAGE_TYPE_KEYS = ("DiskImageType", "PersonalizedImageType", "ImageType")
IMAGE_TYPE_ALIASES = ("Personalized", "DeveloperDiskImage", "Developer")
IMAGE_VERSION_KEYS = (
    "PersonalizedImageVersion",
    "ImageVersion",
    "ProductBuildVersion",
    "BuildVersion",
)


def parse_version(text: str | None) -> tuple[int, ...]:
    """把 "18.7.8" 解析成 (18, 7, 8)。解析不出来就返回空元组。

    每段只取**开头连续的数字**，所以在 "27.0b4" 上得到 (27, 0) 而不是 (27, 4) ——
    测试版后缀不该把主版本号带偏。任意一段开头不是数字就停在那一层。

    故意不引 `packaging`：设备版本号就是"数字.数字.数字"，用一个纯函数说清楚
    比多拉一个依赖划算，而且这里的行为要能被单元测试完全钉死。
    """
    if not text:
        return ()

    parts: list[int] = []
    for chunk in str(text).strip().split("."):
        digits = ""
        for char in chunk.strip():
            if not char.isdigit():
                break
            digits += char
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def major_version(text: str | None) -> int | None:
    """主版本号。读不到时返回 None（由调用方决定怎么保守处理）。"""
    parsed = parse_version(text)
    return parsed[0] if parsed else None


@dataclass(frozen=True)
class Profile:
    """一台设备按 iOS 版本应当采用的通道方案。"""

    product_version: str
    major: int | None
    #: 是否需要 RSD 用户态隧道（iOS 17+）
    tunnel: bool
    #: 定位模拟通道："dvt"（iOS 17+）或 "legacy"（iOS < 17）
    channel: str
    #: 该版本时代开发者镜像的 ImageType
    image_type: str

    @property
    def label(self) -> str:
        """给界面显示的一行说明。"""
        major = self.major
        if major is None:
            return "版本未知，按 iOS 17+ 通道处理"
        if self.tunnel:
            return f"iOS {major} · RSD 隧道 + DVT 定位"
        return f"iOS {major} · lockdown 直连 + dt.simulatelocation 定位"

    @property
    def is_legacy(self) -> bool:
        return not self.tunnel


def profile(product_version: str | None) -> Profile:
    """按 iOS 版本给出通道方案。

    **读不到版本时按 iOS 17+ 处理。** 这是刻意的取舍：当前在用的设备几乎都在 17 以上，
    而 17+ 那条路走不通时我们会抛出带具体服务名的错误（见 device.py），
    比反过来猜成 legacy、然后报一个含糊的"服务不存在"要好排查得多。
    """
    major = major_version(product_version)
    modern = major is None or major >= TUNNEL_MIN_MAJOR

    return Profile(
        product_version=str(product_version or ""),
        major=major,
        tunnel=modern,
        channel="dvt" if modern else "legacy",
        image_type=IMAGE_TYPE_MODERN if modern else IMAGE_TYPE_LEGACY,
    )


def looks_like_developer_image(entry: dict) -> bool:
    """判断一条 CopyDevices 条目是否就是开发者镜像（宽松匹配，跨版本可用）。

    不在任何键名和取值上做"只认一种"的假设 —— 设备返回的结构本来就随版本变化，
    这里宁可宽一点：**漏判会硬拦住一台本来能用的设备，误判只是让连接去试，试不通还有明确报错。**
    """
    if not isinstance(entry, dict):
        return False

    for key in DEV_IMAGE_TYPE_KEYS:
        value = entry.get(key)
        if isinstance(value, str) and value in IMAGE_TYPE_ALIASES:
            return True

    # 有的版本不报类型，只报挂载点
    mount_path = entry.get("MountPath")
    if isinstance(mount_path, str) and "Developer" in mount_path:
        return True

    return False
