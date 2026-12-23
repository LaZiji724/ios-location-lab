"""HTTP 与 WebSocket 路由。"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse
from pymobiledevice3.exceptions import PyMobileDevice3Exception

from . import preflight
from .config import TILE_SOURCES, settings
from .device import session
from .engine import engine
from .geocode import GeocodeError, build_geocoder
from .geo import gcj02_to_wgs84, wgs84_to_gcj02
from .library import library
from .models import (
    AppSettings,
    ConnectRequest,
    FavoriteCreate,
    GeocoderConfig,
    JoystickStartRequest,
    LocationRequest,
    MotionSettings,
    MountImageRequest,
    PreflightReport,
    PresetSave,
    RouteImportResponse,
    RoutePlayRequest,
    RouteSave,
    SessionStatus,
)
from .route import RouteTrack

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


def _fail(exc: Exception, action: str) -> HTTPException:
    """把底层异常转成能看懂的中文错误，别把 DTX 堆栈甩给用户。"""
    logger.warning("%s 失败: %s", action, exc, exc_info=True)
    return HTTPException(status_code=502, detail=f"{action}失败：{exc}")


# ---------- 配置 ----------

@router.get("/config")
async def get_config() -> dict:
    """前端初始化需要的全部配置：地图源、视野、速度档位、推点频率。"""
    tile = settings.tile_config()
    return {
        "tile": {
            "url": tile["url"],
            "attribution": tile["attribution"],
            "max_zoom": tile["max_zoom"],
            "crs": tile["crs"],
        },
        # 所有候选底图源，供界面切换。
        # crs 字段很关键：它标明该底图的坐标基准 —— 在 GCJ-02 的底图上点选，
        # 拿到的就是加密坐标，必须先转成 WGS-84 才能下发给设备，否则偏几百米。
        "tile_sources": TILE_SOURCES,
        "default_tile_source": settings.default_tile_source,
        "map": {
            "center": [settings.map_center_lat, settings.map_center_lon],
            "zoom": settings.map_zoom,
        },
        "speed_presets": settings.speed_presets,
        "default_speed": settings.default_speed,
        "tick_hz": settings.tick_hz,
        "motion": settings.motion_config(),
        "motion_defaults": settings.motion_defaults(),
    }


@router.post("/motion")
async def update_motion(payload: MotionSettings) -> dict:
    """调整移动手感参数。

    做这类参数必须能边跑边试 —— 改一次代码重启一次是调不出手感的。
    正在跑的推点循环下一帧就会用上新值。
    """
    applied = settings.apply_motion(payload.model_dump(exclude_none=True))
    engine.set_tick_hz(applied["tick_hz"])
    settings.save()  # 手感参数也落盘，重启后不用重调
    logger.info("手感参数已更新并保存：%s", applied)
    return applied


# ---------- 前置条件与连接 ----------

@router.get("/preflight", response_model=PreflightReport)
async def get_preflight(udid: str | None = Query(default=None)) -> PreflightReport:
    """体检四道关卡：设备在不在、配没配对、开发者模式、开发者镜像。"""
    report = await preflight.collect(udid)
    report.session_connected = session.connected
    return report


@router.post("/device/connect", response_model=SessionStatus)
async def connect_device(payload: ConnectRequest | None = None) -> SessionStatus:
    udid = payload.udid if payload else None
    force = bool(payload.force) if payload else False

    if session.connected:
        # **先核对这个会话还活着、而且就是用户想连的那台。**
        # 这里曾经是无条件 `return _session_status()` —— 于是设备被拔掉之后
        # 残留的死会话会一直挡着：「连接设备」按钮在 connected 为真时是禁用的，
        # 用户既连不上新手机，界面上也看不出任何原因（实测踩到：换手机后界面
        # 显示"已连接 · iOS 27.0"，所有操作报 "Channel is closed"）。
        await session.ensure_alive()

        if session.connected and (udid is None or session.udid == udid):
            return _session_status()

        if session.connected:
            logger.info("请求的是另一台设备（%s → %s），先收掉当前会话", session.udid, udid)
            await session.disconnect()

    report = await preflight.collect(udid)

    # force 只放行「开发者镜像未挂载」这一道门。其余三项没过时连接必然失败，
    # 放行只会让人对着一个更难的错误发呆。
    blocked = {key: value for key, value in report.problems.items() if not (force and key == "image")}
    if blocked:
        # 把最该先解决的那一步作为错误信息返回，避免用户面对一串失败无从下手。
        # 顺序与 preflight.collect 的检查顺序一致：越靠前越是其他步骤的前提。
        for key in ("device", "pair", "lockdown", "developer_mode", "image"):
            if key in blocked:
                raise HTTPException(status_code=409, detail=blocked[key])
        raise HTTPException(status_code=409, detail="前置条件未满足，请查看体检结果")

    try:
        # 超时由 session.connect 内部处理。
        # **绝不能在这里用 asyncio.wait_for 包一层**：wait_for 超时是"取消任务"，
        # 而被取消的任务里任何 await 都会立刻再抛 CancelledError ——
        # 清理代码跑不完，隧道就残留在 PyTCP 的进程级全局栈里，
        # 之后每次连接都报 "userspace tunnel is already active"，只能重启程序。
        # 详见 device.py 里 connect() 的注释。
        await session.connect(report.selected_udid)
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except RuntimeError as exc:
        # 通道打通失败（服务不存在 / DTX 握手失败）。device.py 里已经把这些
        # 翻译成带服务名和下一步动作的中文，这里原样透传给用户。
        logger.warning("建立设备会话失败：%s", exc)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PyMobileDevice3Exception as exc:
        raise _fail(exc, "建立设备会话") from exc
    except OSError as exc:
        raise _fail(exc, "建立设备会话") from exc

    return _session_status()


@router.post("/device/mount-image", response_model=PreflightReport)
async def mount_image(payload: MountImageRequest | None = None) -> PreflightReport:
    """挂载开发者镜像。

    在服务进程内完成，不依赖任何外部命令行 —— 打包分发的产物里没有 pymobiledevice3
    的 CLI，让用户去敲那条命令等于让他无路可走。挂载完直接返回一份新的体检报告，
    前端不用再单独刷一次。
    """
    udid = payload.udid if payload else None

    report = await preflight.collect(udid)
    # 设备没插 / 没配对时挂载必然失败，先挡住，省得用户去看一个更底层的报错
    for key in ("device", "pair", "lockdown"):
        if key in report.problems:
            raise HTTPException(status_code=409, detail=report.problems[key])

    try:
        result = await preflight.mount_developer_image(report.selected_udid)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PyMobileDevice3Exception as exc:
        raise _fail(exc, "挂载开发者镜像") from exc

    logger.info("开发者镜像：%s", result.get("message"))

    fresh = await preflight.collect(udid)
    fresh.session_connected = session.connected
    return fresh


@router.get("/device/diagnose")
async def diagnose_device(udid: str | None = Query(default=None)) -> dict:
    """跨版本诊断：这台设备走哪条通道、关键服务在不在。

    诊断"某台手机连不上"时最贵的是定位不到卡在哪一步。这里把"按版本选了什么通道"
    和"设备的服务表里有没有那些服务"一起报出来，一次就能把范围缩小一半。
    """
    report = await preflight.collect(udid)
    report.session_connected = session.connected
    return {"preflight": report.model_dump(), "session": session.describe()}


@router.post("/device/disconnect", response_model=SessionStatus)
async def disconnect_device() -> SessionStatus:
    await session.disconnect()
    return _session_status()


@router.get("/session", response_model=SessionStatus)
async def get_session() -> SessionStatus:
    # 设备被拔掉时隧道不会主动报错，状态接口要主动核对一次 ——
    # 否则界面会一直显示"已连接"，而「连接设备」按钮此时恰恰是禁用的，
    # 用户就被卡在一个既连不上新设备、又看不出原因的状态里。
    # 核对只在已连接时做（每次轮询一次 usbmux 枚举，代价可接受）。
    await session.ensure_alive()
    return _session_status()


def _session_status() -> SessionStatus:
    location = session.last_location
    progress = engine.progress()
    return SessionStatus(
        connected=session.connected,
        udid=session.udid,
        product_version=session.product_version,
        mode=session.mode,  # type: ignore[arg-type]
        latitude=location[0] if location else None,
        longitude=location[1] if location else None,
        travelled=progress["travelled"],
        total=progress["total"],
        finished=progress["finished"],
        speed=progress["speed"],
        current_speed=progress["current_speed"],
        bearing=progress["bearing"],
    )


# ---------- 定位 ----------

def _require_connected() -> None:
    if not session.connected:
        raise HTTPException(status_code=409, detail="设备会话未建立，请先连接设备")


@router.post("/location", response_model=SessionStatus)
async def set_location(payload: LocationRequest) -> SessionStatus:
    """设定固定坐标。入参一律为 WGS-84。"""
    _require_connected()
    try:
        # 走引擎而不是直接推：引擎会先停掉正在跑的路线/摇杆循环，
        # 保证同一时刻只有一个推点来源。
        await engine.set_fixed(payload.latitude, payload.longitude)
    except PyMobileDevice3Exception as exc:
        raise _fail(exc, "设定定位") from exc
    return _session_status()


@router.delete("/location", response_model=SessionStatus)
async def clear_location() -> SessionStatus:
    """清除模拟定位，设备恢复真实 GPS。"""
    _require_connected()
    try:
        await engine.stop()
        await session.clear_location()
    except PyMobileDevice3Exception as exc:
        raise _fail(exc, "清除定位") from exc
    return _session_status()


# ---------- 坐标系换算 ----------

@router.get("/geo/to-wgs84")
async def convert_gcj02_to_wgs84(
    latitude: float = Query(ge=-90.0, le=90.0),
    longitude: float = Query(ge=-180.0, le=180.0),
) -> dict:
    """GCJ-02（高德/腾讯底图上选的点的坐标）→ WGS-84（发给设备）。

    前端在高德类底图上取到的是 GCJ-02，直接下发给设备会偏几百米，
    必须先过这个接口。
    """
    wgs_lat, wgs_lon = gcj02_to_wgs84(latitude, longitude)
    return {"wgs84": [wgs_lat, wgs_lon], "gcj02": [latitude, longitude]}


@router.get("/geo/to-gcj02")
async def convert_wgs84_to_gcj02(
    latitude: float = Query(ge=-90.0, le=90.0),
    longitude: float = Query(ge=-180.0, le=180.0),
) -> dict:
    """WGS-84 → GCJ-02。用于把设备当前坐标显示到高德类底图上。"""
    gcj_lat, gcj_lon = wgs84_to_gcj02(latitude, longitude)
    return {"wgs84": [latitude, longitude], "gcj02": [gcj_lat, gcj_lon]}


# ---------- 路线回放 ----------

@router.post("/route/play", response_model=SessionStatus)
async def play_route(payload: RoutePlayRequest) -> SessionStatus:
    """沿途经点回放。坐标为 WGS-84。"""
    _require_connected()
    try:
        track = RouteTrack(points=[tuple(p) for p in payload.points], name=payload.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"路线无效：{exc}") from exc

    try:
        await engine.play_route(track, payload.speed)
    except PyMobileDevice3Exception as exc:
        raise _fail(exc, "开始路线回放") from exc
    return _session_status()


@router.post("/route/import", response_model=RouteImportResponse)
async def import_route(request: Request) -> RouteImportResponse:
    """导入 GPX。请求体直接就是 GPX 文本。

    之所以不用 multipart 上传文件，是为了免掉 python-multipart 这个额外依赖 ——
    前端 fetch 直接传文本更省事。

    GPX 本身是 WGS-84 基准，与设备所需坐标系一致，所以无需任何坐标转换。
    """
    raw = await request.body()
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        raise HTTPException(status_code=400, detail="请求体为空，请把 GPX 文本作为请求体发送")

    try:
        track = RouteTrack.from_gpx(text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - gpxpy 会抛各种解析异常，统一转成 400
        raise HTTPException(status_code=400, detail=f"GPX 解析失败：{exc}") from exc

    return RouteImportResponse(name=track.name, points=track.points, total_length=track.total_length)


@router.get("/route/export", response_class=PlainTextResponse)
async def export_route() -> PlainTextResponse:
    """把本次走过的轨迹导出为 GPX 文件。"""
    if len(engine.history) < 2:
        raise HTTPException(status_code=409, detail="还没有可导出的轨迹")
    try:
        track = RouteTrack.from_track_log(list(engine.history))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return PlainTextResponse(
        content=track.to_gpx(),
        media_type="application/gpx+xml",
        headers={"Content-Disposition": 'attachment; filename="track.gpx"'},
    )


# ---------- 摇杆 ----------

@router.post("/joystick/start", response_model=SessionStatus)
async def start_joystick(payload: JoystickStartRequest) -> SessionStatus:
    """从指定点开始摇杆模式。之后方向与速度由 WebSocket 持续驱动。"""
    _require_connected()
    try:
        await engine.start_joystick(payload.latitude, payload.longitude, payload.speed)
    except PyMobileDevice3Exception as exc:
        raise _fail(exc, "启动摇杆") from exc
    return _session_status()


# ---------- 设置（会落盘） ----------

@router.get("/settings")
async def get_settings() -> dict:
    """当前会落盘的设置。"""
    data = settings.persistable()
    data["config_path"] = str(settings.config_path)
    return data


@router.post("/settings")
async def update_settings(payload: AppSettings) -> dict:
    """更新底图源与地理编码配置，并立即落盘。

    只改传进来的字段 —— 前端切个底图不该把已填好的 key 清掉。
    """
    if payload.tile_source is not None:
        if payload.tile_source not in TILE_SOURCES:
            raise HTTPException(status_code=400, detail=f"未知的底图源：{payload.tile_source}")
        settings.default_tile_source = payload.tile_source

    if payload.geocoder is not None:
        geo: GeocoderConfig = payload.geocoder
        if geo.provider is not None:
            settings.geocoder_provider = geo.provider
        if geo.amap_key is not None:
            settings.amap_key = geo.amap_key.strip()
        if geo.city is not None:
            settings.geocode_city = geo.city.strip()

    settings.save()
    logger.info("设置已保存到 %s", settings.config_path)
    return settings.persistable()


# ---------- 地址搜索 ----------

# geocoder 实例要复用，不能每次请求新建 —— Nominatim 的条款要求不超过 1 次/秒，
# 节流状态就存在实例上，每次新建等于没有节流。
_geocoder = None
_geocoder_signature: tuple | None = None


def _get_geocoder():
    global _geocoder, _geocoder_signature
    signature = (settings.geocoder_provider, settings.amap_key, settings.geocode_city)
    if _geocoder is None or _geocoder_signature != signature:
        _geocoder = build_geocoder(*signature)
        _geocoder_signature = signature
        logger.info("地理编码已切换为 %s", settings.geocoder_provider)
    return _geocoder


@router.get("/geocode")
async def geocode_search(
    q: str = Query(min_length=1, description="搜索词，支持模糊的中文或英文"),
    limit: int = Query(default=8, ge=1, le=20),
    suggest: bool = Query(default=False, description="true 时走输入提示接口（更适合打字过程中的模糊匹配）"),
) -> dict:
    """地址搜索。返回的坐标一律是 WGS-84，可直接下发设备。"""
    geocoder = _get_geocoder()
    try:
        results = await (geocoder.suggest(q, limit) if suggest else geocoder.search(q, limit))
    except GeocodeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return {
        "provider": settings.geocoder_provider,
        "crs": geocoder.crs,
        "query": q,
        "results": [item.to_dict() for item in results],
    }


@router.get("/geocode/status")
async def geocode_status() -> dict:
    """搜索能力的当前状态，用于界面提示该不该去配 key。"""
    return {
        "provider": settings.geocoder_provider,
        "amap_key_configured": bool(settings.amap_key),
        "city": settings.geocode_city,
        "providers": {
            "nominatim": {"label": "Nominatim（OSM）", "requires_key": False, "crs": "wgs84"},
            "amap": {"label": "高德", "requires_key": True, "crs": "gcj02"},
        },
    }


# ---------- 收藏地点 ----------

@router.get("/favorites")
async def list_favorites() -> list[dict]:
    return library.list_favorites()


@router.post("/favorites", status_code=201)
async def add_favorite(payload: FavoriteCreate) -> dict:
    return library.add_favorite(payload.name, payload.latitude, payload.longitude, payload.note)


@router.delete("/favorites/{favorite_id}")
async def remove_favorite(favorite_id: str) -> dict:
    if not library.remove_favorite(favorite_id):
        raise HTTPException(status_code=404, detail="收藏不存在")
    return {"removed": favorite_id}


# ---------- 场景预设 ----------

@router.get("/presets")
async def list_presets() -> list[dict]:
    return library.list_presets()


@router.post("/presets", status_code=201)
async def save_preset(payload: PresetSave) -> dict:
    if payload.mode == "route" and len(payload.points) < 2:
        raise HTTPException(status_code=400, detail="路线类场景至少要两个途经点")
    if payload.mode != "route" and (payload.latitude is None or payload.longitude is None):
        raise HTTPException(status_code=400, detail="该场景缺少坐标")
    return library.save_preset(payload.model_dump())


@router.delete("/presets/{preset_id}")
async def remove_preset(preset_id: str) -> dict:
    if not library.remove_preset(preset_id):
        raise HTTPException(status_code=404, detail="场景不存在")
    return {"removed": preset_id}


# ---------- 路线库 ----------

@router.get("/routes")
async def list_routes() -> list[dict]:
    return library.list_routes()


@router.post("/routes", status_code=201)
async def save_route(payload: RouteSave) -> dict:
    try:
        return library.save_route(payload.name, payload.points, payload.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"路线无效：{exc}") from exc


@router.get("/routes/{route_id}")
async def load_route(route_id: str) -> dict:
    try:
        track = library.load_route(route_id)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"id": route_id, "name": track.name, "points": track.points, "total_length": track.total_length}


@router.delete("/routes/{route_id}")
async def remove_route(route_id: str) -> dict:
    try:
        removed = library.remove_route(route_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail="路线不存在")
    return {"removed": route_id}


# ---------- WebSocket ----------

@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """摇杆指令上行、实时坐标下行。

    上行 {"type":"steer","bearing":..,"speed":..,"active":..}
    下行 {"type":"position","latitude":..,...} / {"type":"stopped"} / {"type":"error",...}
    """
    await websocket.accept()
    queue = engine.subscribe()

    async def pump_positions() -> None:
        while True:
            await websocket.send_json(await queue.get())

    async def pump_commands() -> None:
        while True:
            message = await websocket.receive_json()
            if message.get("type") == "steer":
                engine.steer(
                    bearing=message.get("bearing"),
                    speed=message.get("speed"),
                    active=message.get("active"),
                )

    try:
        # 收发必须并发：串行的话，等客户端发指令时就发不出坐标了
        await asyncio.gather(pump_positions(), pump_commands())
    except (WebSocketDisconnect, RuntimeError):
        # 客户端关页面属于正常情况，不必当作错误
        pass
    finally:
        engine.unsubscribe(queue)
