"""
场景库：收藏地点、场景预设、GPX 路线库。

全部存在项目目录下的 data/，删掉 data/ 即恢复出厂。

**路线库为什么不建索引文件**：每条路线就是一个 .gpx，直接扫目录。
这样你把别的工具导出的 .gpx 丢进 data/routes/ 就能直接出现在列表里，
不用管索引文件对不上。代价是列目录时要解析每个文件，所以按
「文件名 + 修改时间 + 大小」做了缓存，没改动就不重新解析。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from pathlib import Path

from .config import settings
from .route import RouteTrack
from .storage import read_json, write_json

logger = logging.getLogger(__name__)


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _clean_name(name: str, fallback: str) -> str:
    name = (name or "").strip()
    return name[:80] if name else fallback


class Library:
    def __init__(self, data_dir: Path) -> None:
        self._dir = data_dir
        self._favorites_path = data_dir / "favorites.json"
        self._presets_path = data_dir / "presets.json"
        self._routes_dir = data_dir / "routes"
        self._routes_dir.mkdir(parents=True, exist_ok=True)

        # 路线列表缓存：路径 -> (修改时间, 大小, 元数据)
        self._route_cache: dict[str, tuple[float, int, dict]] = {}

    # ---------- 收藏地点 ----------

    def list_favorites(self) -> list[dict]:
        items = read_json(self._favorites_path, [])
        return items if isinstance(items, list) else []

    def add_favorite(self, name: str, latitude: float, longitude: float, note: str = "") -> dict:
        items = self.list_favorites()
        entry = {
            "id": _new_id(),
            "name": _clean_name(name, f"{latitude:.5f}, {longitude:.5f}"),
            "latitude": round(float(latitude), 7),
            "longitude": round(float(longitude), 7),
            "note": (note or "")[:200],
            "created": _now(),
        }
        items.append(entry)
        write_json(self._favorites_path, items)
        return entry

    def remove_favorite(self, favorite_id: str) -> bool:
        items = self.list_favorites()
        remaining = [item for item in items if item.get("id") != favorite_id]
        if len(remaining) == len(items):
            return False
        write_json(self._favorites_path, remaining)
        return True

    # ---------- 场景预设 ----------

    def list_presets(self) -> list[dict]:
        items = read_json(self._presets_path, [])
        return items if isinstance(items, list) else []

    def save_preset(self, payload: dict) -> dict:
        """保存场景预设。传了 id 就覆盖，否则新建。"""
        items = self.list_presets()
        preset_id = payload.get("id")

        entry = {
            "id": preset_id or _new_id(),
            "name": _clean_name(payload.get("name"), "未命名场景"),
            "mode": payload.get("mode", "fixed"),
            "latitude": payload.get("latitude"),
            "longitude": payload.get("longitude"),
            "points": payload.get("points") or [],
            "speed": payload.get("speed"),
            "motion": payload.get("motion") or {},
            "tile_source": payload.get("tile_source"),
            "note": (payload.get("note") or "")[:200],
            "created": _now(),
        }

        for index, item in enumerate(items):
            if item.get("id") == entry["id"]:
                entry["created"] = item.get("created", entry["created"])
                items[index] = entry
                break
        else:
            items.append(entry)

        write_json(self._presets_path, items)
        return entry

    def remove_preset(self, preset_id: str) -> bool:
        items = self.list_presets()
        remaining = [item for item in items if item.get("id") != preset_id]
        if len(remaining) == len(items):
            return False
        write_json(self._presets_path, remaining)
        return True

    # ---------- 路线库 ----------

    def list_routes(self) -> list[dict]:
        """列出路线库。按文件名 + 修改时间 + 大小做缓存，未改动的不重复解析。"""
        seen: set[str] = set()
        routes: list[dict] = []

        for path in sorted(self._routes_dir.glob("*.gpx")):
            key = path.name
            seen.add(key)
            try:
                stat = path.stat()
            except OSError:
                continue

            cached = self._route_cache.get(key)
            if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
                routes.append(cached[2])
                continue

            try:
                track = RouteTrack.from_gpx(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001 - 坏文件不该让整个列表挂掉
                logger.warning("跳过无法解析的路线文件 %s：%s", path.name, exc)
                continue

            meta = {
                "id": path.stem,
                "name": track.name,
                "points": len(track.points),
                "total_length": round(track.total_length, 2),
                "created": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                "start": list(track.start),
                "end": list(track.end),
            }
            self._route_cache[key] = (stat.st_mtime, stat.st_size, meta)
            routes.append(meta)

        # 清掉已被删除文件的缓存
        for key in list(self._route_cache):
            if key not in seen:
                del self._route_cache[key]

        return routes

    def _route_path(self, route_id: str) -> Path:
        # id 是我们自己生成的十六进制串，但仍校验一次，防止路径穿越
        safe = "".join(ch for ch in route_id if ch.isalnum())
        if not safe or safe != route_id:
            raise ValueError("路线 id 非法")
        return self._routes_dir / f"{safe}.gpx"

    def save_route(self, name: str, points: list[tuple[float, float]], route_id: str | None = None) -> dict:
        track = RouteTrack(points=[tuple(point) for point in points], name=_clean_name(name, "未命名路线"))
        target = self._route_path(route_id) if route_id else self._routes_dir / f"{_new_id()}.gpx"
        target.write_text(track.to_gpx(), encoding="utf-8")
        self._route_cache.pop(target.name, None)
        logger.info("路线已保存：%s（%d 个点）", target.name, len(track.points))
        return {
            "id": target.stem,
            "name": track.name,
            "points": len(track.points),
            "total_length": round(track.total_length, 2),
        }

    def load_route(self, route_id: str) -> RouteTrack:
        path = self._route_path(route_id)
        if not path.exists():
            raise FileNotFoundError(f"路线不存在：{route_id}")
        return RouteTrack.from_gpx(path.read_text(encoding="utf-8"))

    def remove_route(self, route_id: str) -> bool:
        path = self._route_path(route_id)
        if not path.exists():
            return False
        path.unlink()
        self._route_cache.pop(path.name, None)
        return True


# 全进程共用。data/ 在项目目录里，删掉它即恢复出厂。
library = Library(settings.data_dir)
