// 地图视图：底图、两个标记、两条线。
//
// 一个必须守住的原则：**选定点与设备实际位置是两个东西**，用两个标记分开画。
// 路线回放或摇杆时设备自己在走，早就不是你在地图上点的那个点了，
// 混用一个标记会让人完全看不懂地图。
//
// 所有对外接口收发的坐标一律是 **WGS-84**，与底图基准的换算在本模块内部完成。

import { basemapToWgs, getActiveCrs, setActiveCrs, wgsToBasemap } from './core.js';

const PICK_ICON = () =>
  L.divIcon({
    className: '',
    html: '<div class="map-pin"><div class="ring"></div><div class="core"></div></div>',
    iconSize: [34, 34],
    iconAnchor: [17, 17],
  });

const DEVICE_ICON = () =>
  L.divIcon({
    className: '',
    html: '<div class="device-dot"></div>',
    iconSize: [14, 14],
    iconAnchor: [7, 7],
  });

export class MapView {
  constructor() {
    this.map = null;
    this.tileLayer = null;
    this.tileKey = null;
    this.pickMarker = null;
    this.deviceMarker = null;
    this.routeLine = null;
    this.walkedLine = null;
    this.config = null;
    this._clickHandlers = [];
    this._dragHandlers = [];
  }

  init(config, { lat, lon }) {
    this.config = config;

    this.map = L.map('map', {
      center: [lat, lon],
      zoom: 14,
      worldCopyJump: true,
      zoomControl: true,
    });

    this.map.on('click', async (event) => {
      const [wgsLat, wgsLon] = await basemapToWgs(event.latlng.lat, event.latlng.lng);
      for (const handler of this._clickHandlers) handler(wgsLat, wgsLon);
    });

    this.setTileSource(config.default_tile_source, { recenter: false });
  }

  setTileSource(key, { recenter = false } = {}) {
    const source = this.config?.tile_sources?.[key];
    if (!source) return;

    if (this.tileLayer) this.map.removeLayer(this.tileLayer);
    this.tileLayer = L.tileLayer(source.url, {
      attribution: source.attribution,
      maxZoom: source.max_zoom,
      // {s} 占位符由 Leaflet 从 subdomains 里挑，别指望它认 {1-4} 那种写法
      subdomains: source.subdomains ?? 'abc',
    }).addTo(this.map);

    this.tileKey = key;
    // 通知 core 切换坐标基准 —— 它要顺带清掉换算缓存
    setActiveCrs(source.crs ?? 'wgs84');

    // 换底图等于换基准：同一个经纬度数字在两种底图上并不指向同一地点。
    // 所有标记和线都要按新基准重摆，否则看起来像地图自己跳走了。
    void this.refreshAll().then(() => {
      if (recenter && this.pickMarker) this.map.setView(this.pickMarker.getLatLng(), this.map.getZoom());
    });
  }

  get crs() {
    return getActiveCrs();
  }

  onClick(handler) {
    this._clickHandlers.push(handler);
  }

  onPickDrag(handler) {
    this._dragHandlers.push(handler);
  }

  // ---------- 选定点 ----------

  async setPickPosition(lat, lon, { moveMap = false } = {}) {
    this._lastPick = [lat, lon];
    const base = await wgsToBasemap(lat, lon);

    if (!this.pickMarker) {
      // 可拖动：搜索到地址后想微调，直接拖标记比改数字直观得多
      this.pickMarker = L.marker(base, {
        icon: PICK_ICON(),
        draggable: true,
        keyboard: false,
        autoPan: true,
      }).addTo(this.map);

      this.pickMarker.on('dragend', async () => {
        const { lat: dragLat, lng: dragLon } = this.pickMarker.getLatLng();
        const [wgsLat, wgsLon] = await basemapToWgs(dragLat, dragLon);
        for (const handler of this._dragHandlers) handler(wgsLat, wgsLon);
      });
    } else {
      this.pickMarker.setLatLng(base);
    }

    if (moveMap) this.map.setView(base, Math.max(this.map.getZoom(), 15));
  }

  panToPick() {
    if (this.pickMarker) this.map.setView(this.pickMarker.getLatLng(), Math.max(this.map.getZoom(), 15));
  }

  // ---------- 设备实际位置 ----------

  async setDevicePosition(lat, lon) {
    if (lat == null) return;
    this._lastDevice = [lat, lon];
    const base = await wgsToBasemap(lat, lon);

    if (!this.deviceMarker) {
      this.deviceMarker = L.marker(base, { icon: DEVICE_ICON(), keyboard: false }).addTo(this.map);
    } else {
      this.deviceMarker.setLatLng(base);
    }
  }

  clearDevicePosition() {
    this._lastDevice = null;
    if (this.deviceMarker) {
      this.map.removeLayer(this.deviceMarker);
      this.deviceMarker = null;
    }
  }

  // ---------- 线 ----------

  async setRoutePoints(points) {
    this._lastRoute = points;
    if (points.length >= 2) {
      const base = await Promise.all(points.map(([lat, lon]) => wgsToBasemap(lat, lon)));
      if (!this.routeLine) {
        this.routeLine = L.polyline(base, { className: 'route-line' }).addTo(this.map);
      } else {
        this.routeLine.setLatLngs(base);
      }
    } else if (this.routeLine) {
      this.map.removeLayer(this.routeLine);
      this.routeLine = null;
    }
  }

  clearWalkedTrail() {
    this._lastTrail = [];
    if (this.walkedLine) {
      this.map.removeLayer(this.walkedLine);
      this.walkedLine = null;
    }
  }

  /** 只换算并追加最新一个点。整条重画在高德底图下会每帧发几千个请求。 */
  async appendWalkedPoint(lat, lon) {
    if (!this._lastTrail) this._lastTrail = [];
    this._lastTrail.push([lat, lon]);

    const base = await wgsToBasemap(lat, lon);
    if (!this.walkedLine) {
      this.walkedLine = L.polyline([base], { className: 'walked-line' }).addTo(this.map);
    } else {
      this.walkedLine.addLatLng(base);
    }
  }

  async rebuildWalkedTrail(points) {
    this._lastTrail = points;
    if (this.walkedLine) {
      this.map.removeLayer(this.walkedLine);
      this.walkedLine = null;
    }
    if (points.length < 2) return;
    const base = await Promise.all(points.map(([lat, lon]) => wgsToBasemap(lat, lon)));
    this.walkedLine = L.polyline(base, { className: 'walked-line' }).addTo(this.map);
  }

  /**
   * 底图基准变了以后重摆一切。
   *
   * 各 setter 自己维护 _last* 字段，所以这里不会因为"忘了调 remember"
   * 而静默地少摆一个标记。
   */
  async refreshAll() {
    if (this._lastPick) await this.setPickPosition(this._lastPick[0], this._lastPick[1]);
    if (this._lastDevice) await this.setDevicePosition(this._lastDevice[0], this._lastDevice[1]);
    if (this._lastRoute) await this.setRoutePoints(this._lastRoute);
    if (this._lastTrail) await this.rebuildWalkedTrail(this._lastTrail);
  }

  fitRoute() {
    if (this.routeLine) this.map.fitBounds(this.routeLine.getBounds(), { padding: [50, 50] });
  }

  fitPoints(points) {
    if (points.length === 0) return;
    if (points.length === 1) {
      void this.setPickPosition(points[0][0], points[0][1], { moveMap: true });
      return;
    }
    const bounds = L.latLngBounds(points.map(([lat, lon]) => [lat, lon]));
    this.map.fitBounds(bounds, { padding: [50, 50] });
  }
}
