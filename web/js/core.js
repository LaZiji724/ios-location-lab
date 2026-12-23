// 基础设施：DOM 取值、HTTP、日志、提示、坐标换算缓存。
//
// 拆成模块是为了可维护性 —— 全部塞在 app.js 里已经快 800 行了，
// 再加五个面板就没法看。原生 ES module 浏览器直接支持，仍然不需要构建步骤。

export const $ = (id) => document.getElementById(id);

// ---------- HTTP ----------

export async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });

  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }

  if (!res.ok) {
    const detail = data?.detail;
    // FastAPI 的校验错误是数组，直接丢给用户看不懂
    const message = Array.isArray(detail)
      ? detail.map((item) => item.msg ?? JSON.stringify(item)).join('；')
      : detail || `HTTP ${res.status}`;
    throw new Error(message);
  }
  return data;
}

export const post = (path, body) => api(path, { method: 'POST', body: JSON.stringify(body ?? {}) });
export const del = (path) => api(path, { method: 'DELETE' });

// ---------- 运行日志 ----------

export function log(message, kind = '') {
  const box = $('log');
  if (!box) return;
  const time = new Date().toLocaleTimeString('zh-CN', { hour12: false });
  const line = document.createElement('div');
  if (kind) line.className = `t-${kind}`;
  line.textContent = `[${time}] ${message}`;
  box.appendChild(line);
  box.scrollTop = box.scrollHeight;
}

// ---------- 浮动提示 ----------
//
// 日志是流水，重要的成功/失败还需要一个显眼的即时反馈。

let toastTimer = null;

export function toast(message, kind = 'info') {
  let box = $('toast');
  if (!box) {
    box = document.createElement('div');
    box.id = 'toast';
    document.body.appendChild(box);
  }

  box.className = `toast toast-${kind} show`;
  box.textContent = message;

  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    box.classList.remove('show');
  }, kind === 'error' ? 6000 : 2800);
}

// ---------- 坐标换算缓存 ----------
//
// 轨迹线有几千个点、每秒还要新增十个。若每次都发 HTTP 去换算，
// 用高德底图时会把页面压垮（每帧数千请求）。
// 键按 6 位小数取整 —— 那已是约 0.1 米精度，远超显示需要。

const toBasemapCache = new Map();
const toWgsCache = new Map();
const CACHE_LIMIT = 30000;

// 当前底图的坐标基准。由 mapview 在切换底图时更新。
let activeCrs = 'wgs84';

export function setActiveCrs(crs) {
  if (crs === activeCrs) return;
  activeCrs = crs;
  // 基准变了，缓存整个失效
  toBasemapCache.clear();
  toWgsCache.clear();
}

export const getActiveCrs = () => activeCrs;

function cached(cache, key, produce) {
  const hit = cache.get(key);
  if (hit) return Promise.resolve(hit);
  return produce().then((value) => {
    if (cache.size >= CACHE_LIMIT) cache.clear();
    cache.set(key, value);
    return value;
  });
}

/** 底图上取到的坐标 → WGS-84（下发设备前必须做） */
export function basemapToWgs(lat, lon) {
  if (activeCrs !== 'gcj02') return Promise.resolve([lat, lon]);
  const key = `${lat.toFixed(6)},${lon.toFixed(6)}`;
  return cached(toWgsCache, key, async () => {
    const r = await api(`/api/geo/to-wgs84?latitude=${lat}&longitude=${lon}`);
    return r.wgs84;
  });
}

/** WGS-84 → 底图坐标（把标记放到正确位置时必须做） */
export function wgsToBasemap(lat, lon) {
  if (activeCrs !== 'gcj02') return Promise.resolve([lat, lon]);
  const key = `${lat.toFixed(6)},${lon.toFixed(6)}`;
  return cached(toBasemapCache, key, async () => {
    const r = await api(`/api/geo/to-gcj02?latitude=${lat}&longitude=${lon}`);
    return r.gcj02;
  });
}

// ---------- 格式化 ----------

const EARTH_RADIUS_M = 6371008.8;

/** 两点间球面距离，米。用于前端自己算里程，不必往返服务端。 */
export function haversine(a, b) {
  const toRad = (d) => (d * Math.PI) / 180;
  const dPhi = toRad(b[0] - a[0]);
  const dLambda = toRad(b[1] - a[1]);
  const h =
    Math.sin(dPhi / 2) ** 2 +
    Math.cos(toRad(a[0])) * Math.cos(toRad(b[0])) * Math.sin(dLambda / 2) ** 2;
  return 2 * EARTH_RADIUS_M * Math.asin(Math.min(1, Math.sqrt(h)));
}

export function formatDistance(meters) {
  if (meters == null) return '—';
  if (meters >= 1000) return `${(meters / 1000).toFixed(2)} 公里`;
  return `${Math.round(meters)} 米`;
}

export function formatCoord(lat, lon) {
  if (lat == null || lon == null) return '—';
  return `${lat.toFixed(6)}, ${lon.toFixed(6)}`;
}

/** 转义后再拼进 innerHTML —— 用户起的名字会进 HTML，不转义就是个注入点。 */
export function escapeHtml(text) {
  return String(text ?? '').replace(
    /[&<>"']/g,
    (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch],
  );
}

/** 带确认的删除。误删收藏/场景/路线都是不可撤销的。 */
export function confirmAction(label) {
  return window.confirm(`确定要删除${label}吗？此操作不可撤销。`);
}
