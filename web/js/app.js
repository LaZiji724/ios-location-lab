// iOS 虚拟定位工具 —— 主逻辑
//
// 两条贯穿全文件的原则：
//
// 1. **WGS-84 是唯一真值来源**（下面的 truth）。输入框、地图标记、下发给设备的坐标
//    全部由它派生。底图基准可能不同（OSM 是 WGS-84，高德是 GCJ-02），若让"界面上的
//    坐标"直接当真值，换个底图就会整片偏几百米。
//
// 2. **选定点与设备实际位置是两个东西**，由 MapView 用两个标记分开画。
//    路线回放或摇杆时设备自己在走，早就不是你在地图上点的那个点了。

import {
  api, basemapToWgs, $, confirmAction, del, escapeHtml, formatCoord, formatDistance,
  getActiveCrs, haversine, log, post, toast,
} from './core.js';
import { MapView } from './mapview.js';
import { compassName, Joystick } from './joystick.js';

// ---------- 状态 ----------

let config = null;
let sessionConnected = false;
let busy = false;
// 引擎是否正在推点（路线回放或摇杆）。声明必须在 applyButtons 之前 ——
// 它是 let，在声明前被引用会直接抛 TDZ 错误。
let isRunning = false;

let mode = 'fixed'; // fixed | route | joystick
const truth = { lat: 39.907505, lon: 116.391276 }; // 选定的下发坐标（WGS-84）
let routePoints = []; // [[lat, lon], ...] WGS-84
let walkedTrail = []; // 设备实际走过的轨迹（WGS-84）
let devicePosition = null;
let activeRouteId = null; // 当前从路线库载入的路线 id，用于「覆盖保存」
// 用户选定的设备 UDID。两台手机同时插着时必须能指定连哪一台 ——
// API 一直都支持传 udid，只是前端原来没传，于是永远只能连到第一台且毫无提示。
let chosenUdid = null;

let socket = null;
let socketRetry = null;
let lastSteerSent = 0;

const mapView = new MapView();
const joystick = new Joystick(document.getElementById('joystick'), {
  onChange: () => {
    renderJoyInfo();
    sendSteer();
  },
});

// ---------- 按钮状态 ----------

function applyButtons() {
  const on = sessionConnected;

  $('btn-connect').disabled = busy || on;
  $('btn-disconnect').disabled = busy || !on;
  $('btn-set').disabled = busy || !on;
  $('btn-clear').disabled = busy || !on;
  $('btn-recheck').disabled = busy;
  $('btn-mount-image').disabled = busy;
  $('btn-connect-force').disabled = busy || on;

  $('btn-route-play').disabled = busy || !on || isRunning || routePoints.length < 2;
  $('btn-route-stop').disabled = busy || !on || !isRunning;
  $('btn-route-export').disabled = busy || walkedTrail.length < 2;
  $('btn-route-save').disabled = routePoints.length < 2;
  $('btn-joy-start').disabled = busy || !on || isRunning;
  $('btn-joy-stop').disabled = busy || !on || !isRunning;

  const pill = $('session-pill');
  pill.dataset.state = busy ? 'busy' : on ? 'on' : 'off';

  // 摇杆读数里"未启用/停止/速度"取决于 isRunning，状态一变就要跟着刷新
  joystick.setEnabled(isRunning && mode === 'joystick');
  renderJoyInfo();
}

function setBusy(value) {
  busy = value;
  applyButtons();
}

/** 包一层 busy 状态，保证异常路径也会复位 —— 漏复位会把按钮永久锁死。 */
async function withBusy(fn) {
  setBusy(true);
  try {
    return await fn();
  } finally {
    setBusy(false);
  }
}

// ---------- 选定点 ----------

async function applyTruth(lat, lon, { moveMap = false, fromInput = false } = {}) {
  truth.lat = lat;
  truth.lon = lon;

  if (!fromInput) {
    $('input-lat').value = lat.toFixed(6);
    $('input-lon').value = lon.toFixed(6);
  }

  await mapView.setPickPosition(lat, lon, { moveMap });
  await updateCompare();
  updateReadout();
}

function updateReadout() {
  const parts = [`选定 ${formatCoord(truth.lat, truth.lon)} (WGS-84)`];
  if (devicePosition) parts.push(`设备 ${formatCoord(devicePosition[0], devicePosition[1])}`);
  $('map-readout').textContent = parts.join('　|　');
}

async function updateCompare() {
  try {
    const r = await api(`/api/geo/to-gcj02?latitude=${truth.lat}&longitude=${truth.lon}`);
    const [gLat, gLon] = r.gcj02;
    const toRad = (d) => (d * Math.PI) / 180;
    const dLat = (gLat - truth.lat) * 111320;
    const dLon = (gLon - truth.lon) * 111320 * Math.cos(toRad(truth.lat));
    const delta = Math.hypot(dLat, dLon);

    $('coord-compare').innerHTML =
      row('下发 WGS-84', formatCoord(truth.lat, truth.lon)) +
      row('国内地图显示', `${formatCoord(gLat, gLon)}　(GCJ-02)`) +
      row('两者相差', `<span class="delta">${Math.round(delta)} 米</span>`);
  } catch (err) {
    $('coord-compare').textContent = `坐标换算失败：${err.message}`;
  }
}

const row = (tag, value) => `<div class="row"><span class="tag">${tag}</span><span>${value}</span></div>`;

// ---------- 模式切换 ----------

const MODE_HINTS = {
  fixed: '在地图上点一下即可取点，然后点「设定此坐标」。',
  route: '在地图上依次点选途经点，铺好后点「开始回放」。',
  joystick: '先在地图上点选起点，进入摇杆模式后拖动摇杆控制方向。',
};

function setMode(next) {
  mode = next;
  for (const button of $('mode-tabs').querySelectorAll('button')) {
    button.classList.toggle('active', button.dataset.mode === next);
  }
  for (const panel of document.querySelectorAll('.panel')) {
    panel.hidden = panel.dataset.panel !== next;
  }
  // 摇杆面板之前是 hidden、尺寸为 0，画布没法初始化。等下一帧布局出来再量。
  if (next === 'joystick') requestAnimationFrame(() => joystick.resize());
  applyButtons();
}

// ---------- 会话与前置条件 ----------

function renderSession(status) {
  const on = status.connected;
  sessionConnected = on;
  // 让设备选择器跟着实际连上的那台走，别出现"选的是 A、连的是 B"
  if (on && status.udid) chosenUdid = status.udid;
  isRunning = on && (status.mode === 'route' || status.mode === 'joystick');

  const pill = $('session-pill');
  pill.textContent = on
    ? `已连接${status.product_version ? ` · iOS ${status.product_version}` : ''}`
    : '未连接';

  const modeLabels = { idle: '未设定', fixed: '固定坐标', route: '路线回放', joystick: '摇杆' };
  const speedText =
    status.current_speed > 0
      ? `${status.current_speed.toFixed(2)} m/s${status.speed ? `　(目标 ${status.speed})` : ''}`
      : '静止';

  $('session-kv').innerHTML = [
    ['状态', on ? '已连接' : '未连接'],
    ['UDID', status.udid ?? '—'],
    ['iOS 版本', status.product_version ?? '—'],
    ['当前模式', modeLabels[status.mode] ?? status.mode],
    ['设备当前坐标', status.latitude != null ? formatCoord(status.latitude, status.longitude) : '—'],
    ['当前速度', speedText],
    ['已行进', status.travelled ? formatDistance(status.travelled) : '—'],
  ]
    .map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`)
    .join('');

  updateProgress(status.total != null ? status : null);

  if (on) connectSocket();
  else closeSocket();

  applyButtons();
}

/** 检测到多台手机时让用户选一台。
 *
 * 只有一台时也把它的 udid 记下来并随请求带上 —— 让"要连哪台"由界面明确表达，
 * 而不是让服务端去猜第一台是谁（换手机后那个猜法会连到错误的设备）。
 */
function renderDevices(report) {
  const devices = report.devices ?? [];
  const row = $('device-select-row');
  const select = $('device-select');

  if (devices.length < 2) {
    row.hidden = true;
    chosenUdid = devices[0]?.udid ?? null;
    return;
  }

  row.hidden = false;

  // 保持用户已经选过的那台；它不在了才回退到服务端选定的
  const keep = devices.some((d) => d.udid === chosenUdid)
    ? chosenUdid
    : (report.selected_udid ?? devices[0].udid);

  select.innerHTML = devices
    .map((d) => {
      const label = [d.name, d.product_type, d.product_version ? `iOS ${d.product_version}` : null, d.udid]
        .filter(Boolean)
        .join(' · ');
      return `<option value="${escapeHtml(d.udid)}">${escapeHtml(label)}</option>`;
    })
    .join('');
  select.value = keep;
  chosenUdid = keep;
}

function preflightUrl() {
  return chosenUdid ? `/api/preflight?udid=${encodeURIComponent(chosenUdid)}` : '/api/preflight';
}

async function refreshPreflight() {
  await withBusy(async () => {
    try {
      const report = await api(preflightUrl());
      const ready = renderChecklist(report);
      $('preflight-summary').textContent = ready
        ? '全部通过'
        : `${Object.keys(report.problems).length} 项未通过，展开查看`;
      log(ready ? '前置条件全部通过，可以连接。' : '前置条件未满足，展开「前置条件」查看。', ready ? 'ok' : 'err');
    } catch (err) {
      $('preflight-summary').textContent = '体检失败';
      log(`体检失败：${err.message}`, 'err');
    }
  });
}

function renderChecklist(report) {
  const states = {
    device: report.problems.device ? 'bad' : 'ok',
    pair: report.paired ? 'ok' : report.problems.pair ? 'bad' : 'unknown',
    developer_mode:
      report.developer_mode === true ? 'ok' : report.developer_mode === false ? 'bad' : 'unknown',
    image:
      report.image_mounted === true ? 'ok' : report.image_mounted === false ? 'bad' : 'unknown',
  };

  for (const li of $('checklist').querySelectorAll('li')) {
    const key = li.dataset.key;
    li.dataset.state = states[key] ?? 'unknown';
    li.querySelector('.detail').textContent = report.problems[key] ?? '';
  }

  const device = report.devices.find((d) => d.udid === report.selected_udid) ?? report.devices[0];
  $('device-line').textContent = device
    ? [device.name, device.product_type, `iOS ${device.product_version}`, `(${device.build_version})`, device.connection_type]
        .filter(Boolean)
        .join(' · ') + `　UDID ${device.udid}`
    : '未检测到设备。请用数据线连接 iPhone 并在手机上点「信任」。';

  renderDevices(report);

  // 走哪条通道完全由 iOS 版本决定。跨版本出问题时，这一行和下面那行镜像判定依据
  // 是最快的线索，所以直接摊在界面上，而不是只写进日志。
  $('channel-line').textContent = report.channel_label ? `通道方案：${report.channel_label}` : '';

  const imageState =
    report.image_mounted === true ? '已挂载' : report.image_mounted === false ? '未挂载' : '状态未知（将放行连接）';
  $('image-detail').textContent =
    `开发者镜像：${imageState}` +
    (report.image_version ? `（${report.image_version}）` : '') +
    (report.image_detail ? `　${report.image_detail}` : '');

  return report.ready;
}

async function connect(force = false) {
  await withBusy(async () => {
    log(force ? '正在按「跳过镜像检查」的方式连接…' : '正在建立隧道与定位通道…', 'info');
    try {
      const payload = { force };
      if (chosenUdid) payload.udid = chosenUdid;
      renderSession(await post('/api/device/connect', payload));
      log('已连接。会话由本服务持续持有，关闭服务才会释放。', 'ok');
      toast('设备已连接', 'ok');
    } catch (err) {
      log(`连接失败：${err.message}`, 'err');
      toast(`连接失败：${err.message}`, 'error');
    }
  });
}

async function mountDeveloperImage() {
  await withBusy(async () => {
    log('正在准备并挂载开发者镜像；已有缓存会直接使用，请保持手机解锁…', 'info');
    toast('正在与手机通信，请保持手机解锁…');
    try {
      const report = await post('/api/device/mount-image');
      const ready = renderChecklist(report);
      $('preflight-summary').textContent = ready
        ? '全部通过'
        : `${Object.keys(report.problems).length} 项未通过，展开查看`;
      log('开发者镜像已挂载。', 'ok');
      toast('开发者镜像已挂载', 'ok');
    } catch (err) {
      log(`挂载开发者镜像失败：${err.message}`, 'err');
      toast(`挂载失败：${err.message}`, 'error');
    }
  });
}

async function disconnect() {
  await withBusy(async () => {
    try {
      renderSession(await post('/api/device/disconnect'));
      walkedTrail = [];
      mapView.clearWalkedTrail();
      mapView.clearDevicePosition();
      devicePosition = null;
      log('已断开，手机应恢复真实 GPS。');
    } catch (err) {
      log(`断开失败：${err.message}`, 'err');
    }
  });
}

// ---------- 固定点 ----------

async function setLocation() {
  await withBusy(async () => {
    try {
      renderSession(await post('/api/location', { latitude: truth.lat, longitude: truth.lon }));
      log(`已设定 ${formatCoord(truth.lat, truth.lon)}（WGS-84）`, 'ok');
    } catch (err) {
      log(`设定失败：${err.message}`, 'err');
      toast(`设定失败：${err.message}`, 'error');
    }
  });
}

async function stopAll() {
  await withBusy(async () => {
    try {
      renderSession(await del('/api/location'));
      log('已停止，手机恢复真实 GPS。');
    } catch (err) {
      log(`停止失败：${err.message}`, 'err');
    }
  });
}

// ---------- 路线 ----------

function updateRouteSummary() {
  $('route-count').textContent = `${routePoints.length} 个`;
  let length = 0;
  for (let i = 1; i < routePoints.length; i += 1) length += haversine(routePoints[i - 1], routePoints[i]);
  $('route-length').textContent = formatDistance(length);
  applyButtons();
}

async function setRoutePoints(points, { fit = false } = {}) {
  routePoints = points;
  updateRouteSummary();
  await mapView.setRoutePoints(routePoints);
  if (fit) mapView.fitPoints(routePoints);
}

async function playRoute() {
  await withBusy(async () => {
    try {
      const status = await post('/api/route/play', {
        points: routePoints,
        speed: parseFloat($('route-speed').value),
        name: '地图选点路线',
      });
      renderSession(status);
      walkedTrail = [];
      mapView.clearWalkedTrail();
      log(`开始回放：${routePoints.length} 个途经点，速度 ${$('route-speed').value} m/s`, 'ok');
    } catch (err) {
      log(`回放失败：${err.message}`, 'err');
      toast(`回放失败：${err.message}`, 'error');
    }
  });
}

async function importGpx(file) {
  await withBusy(async () => {
    try {
      const text = await file.text();
      const result = await api('/api/route/import', { method: 'POST', body: text });
      activeRouteId = null;
      await setRoutePoints(result.points, { fit: true });
      log(`已导入「${result.name}」：${result.points.length} 个点，全长 ${formatDistance(result.total_length)}`, 'ok');
    } catch (err) {
      log(`GPX 导入失败：${err.message}`, 'err');
      toast(`GPX 导入失败：${err.message}`, 'error');
    }
  });
}

function exportGpx() {
  window.location.href = '/api/route/export';
  log('正在下载轨迹 GPX…');
}

// ---------- 摇杆 ----------

function currentJoySpeed() {
  return parseFloat($('joy-speed').value) * joystick.speedFactor;
}

function renderJoyInfo() {
  let speedText;
  if (!isRunning) speedText = '未启用（先点「进入摇杆模式」）';
  else if (joystick.active) speedText = `${currentJoySpeed().toFixed(2)} m/s`;
  else speedText = '停止';

  $('joy-kv').innerHTML = [
    ['方向', `${joystick.bearing.toFixed(0)}°　${compassName(joystick.bearing)}`],
    ['力度', joystick.active ? `${Math.round(joystick.magnitude * 100)}%` : '—'],
    ['速度', speedText],
  ]
    .map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`)
    .join('');
}

function sendSteer(force = false) {
  if (!isRunning || !socket || socket.readyState !== WebSocket.OPEN) return;
  // 拖动时事件比 20 Hz 密得多，节流一下别把上行打满
  const now = performance.now();
  if (!force && now - lastSteerSent < 50) return;
  lastSteerSent = now;

  socket.send(
    JSON.stringify({
      type: 'steer',
      bearing: joystick.bearing,
      speed: currentJoySpeed(),
      active: joystick.active,
    }),
  );
}

async function startJoystick() {
  await withBusy(async () => {
    try {
      const status = await post('/api/joystick/start', {
        latitude: truth.lat,
        longitude: truth.lon,
        speed: parseFloat($('joy-speed').value),
      });
      renderSession(status);
      walkedTrail = [];
      mapView.clearWalkedTrail();
      log('已进入摇杆模式，拖动摇杆开始移动。', 'ok');
    } catch (err) {
      log(`进入摇杆模式失败：${err.message}`, 'err');
      toast(`进入摇杆模式失败：${err.message}`, 'error');
    }
  });
}

// ---------- WebSocket ----------

function connectSocket() {
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return;

  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  socket = new WebSocket(`${proto}://${location.host}/api/ws`);

  socket.addEventListener('open', () => {
    log('实时通道已连接。', 'info');
    if (socketRetry) {
      clearTimeout(socketRetry);
      socketRetry = null;
    }
  });

  socket.addEventListener('message', (event) => {
    let message = null;
    try {
      message = JSON.parse(event.data);
    } catch {
      return;
    }
    if (message.type === 'position') void onPosition(message);
    else if (message.type === 'stopped') {
      isRunning = false;
      updateProgress(null);
      applyButtons();
    } else if (message.type === 'error') {
      log(`引擎出错：${message.detail}`, 'err');
      toast(`引擎出错：${message.detail}`, 'error');
    }
  });

  socket.addEventListener('close', () => {
    // 会话还在就自动重连（服务重启、页面休眠都会断）
    if (sessionConnected && !socketRetry) {
      socketRetry = setTimeout(() => {
        socketRetry = null;
        connectSocket();
      }, 1500);
    }
  });
}

function closeSocket() {
  if (socketRetry) {
    clearTimeout(socketRetry);
    socketRetry = null;
  }
  if (socket) {
    socket.close();
    socket = null;
  }
}

async function onPosition(message) {
  if (message.latitude == null) return;

  isRunning = message.mode === 'route' || message.mode === 'joystick';
  devicePosition = [message.latitude, message.longitude];

  if (message.mode !== 'fixed') {
    const last = walkedTrail[walkedTrail.length - 1];
    // 位移小于 0.5 米就不记点，否则站着不动也会堆出一大串重复坐标
    if (!last || haversine(last, devicePosition) > 0.5) {
      walkedTrail.push(devicePosition);
      if (walkedTrail.length > 4000) {
        walkedTrail.shift();
        // 轨迹线是增量画的，缓存满了要整条重建一次，否则会和数组对不上
        await mapView.rebuildWalkedTrail(walkedTrail);
      } else {
        await mapView.appendWalkedPoint(devicePosition[0], devicePosition[1]);
      }
    }
  }

  await mapView.setDevicePosition(devicePosition[0], devicePosition[1]);
  updateReadout();
  updateProgress(message);
  applyButtons();
}

function updateProgress(message) {
  const wrap = $('progress-wrap');
  if (!message || message.total == null) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  const ratio = message.total > 0 ? Math.min(1, message.travelled / message.total) : 0;
  $('progress-fill').style.width = `${(ratio * 100).toFixed(1)}%`;
  const speed = message.current_speed > 0 ? `　${message.current_speed.toFixed(1)} m/s` : '';
  $('progress-text').textContent =
    `${Math.round(message.travelled)} / ${Math.round(message.total)} 米${speed}` +
    (message.finished ? '　已完成' : '');
}

// ---------- 地址搜索 ----------

let searchTimer = null;

async function runSearch(query, { suggest = false } = {}) {
  const text = query.trim();
  if (text.length < 1) return;

  const list = $('search-results');
  list.innerHTML = '<li class="lib-empty">搜索中…</li>';

  try {
    const data = await api(`/api/geocode?q=${encodeURIComponent(text)}&limit=8&suggest=${suggest}`);
    renderSearchResults(data);
  } catch (err) {
    list.innerHTML = `<li class="lib-empty">${escapeHtml(err.message)}</li>`;
  }
}

function renderSearchResults(data) {
  const list = $('search-results');
  if (!data.results.length) {
    list.innerHTML = '<li class="lib-empty">没有找到匹配的地点，换个说法试试</li>';
    return;
  }

  list.innerHTML = '';
  for (const item of data.results) {
    const li = document.createElement('li');

    // 保留两份坐标：WGS-84 是下发给设备的，原始坐标（高德是 GCJ-02）用来和手机上对照
    const rawNote =
      item.raw_crs === 'gcj02'
        ? `<span class="crs">原始 GCJ-02 ${item.raw_latitude.toFixed(6)}, ${item.raw_longitude.toFixed(6)}</span>`
        : '';

    li.innerHTML =
      `<div class="r-name">${escapeHtml(item.name)}</div>` +
      `<div class="r-addr">${escapeHtml(item.address)}</div>` +
      `<div class="r-coord"><span>WGS-84 ${formatCoord(item.latitude, item.longitude)}</span>${rawNote}</div>`;

    li.addEventListener('click', async () => {
      await applyTruth(item.latitude, item.longitude, { moveMap: true });
      log(`已定位到「${item.name}」：${formatCoord(item.latitude, item.longitude)}`, 'ok');
      toast(`已定位到 ${item.name}`, 'ok');
      list.innerHTML = '';
      $('search-input').value = item.name;
    });

    list.appendChild(li);
  }
}

// ---------- 场景库 ----------

async function loadFavorites() {
  try {
    const items = await api('/api/favorites');
    const list = $('favorites-list');
    if (!items.length) {
      list.innerHTML = '<li class="lib-empty">还没有收藏。选好点后点「收藏此点」。</li>';
      return;
    }
    list.innerHTML = items
      .map(
        (item) => `<li>
          <div class="lib-main" data-goto="${item.id}">
            <div class="lib-name">${escapeHtml(item.name)}</div>
            <div class="lib-meta">${formatCoord(item.latitude, item.longitude)}${item.note ? `　${escapeHtml(item.note)}` : ''}</div>
          </div>
          <div class="lib-actions"><button class="btn-ghost btn-xs" data-drop="${item.id}">删除</button></div>
        </li>`,
      )
      .join('');

    for (const node of list.querySelectorAll('[data-goto]')) {
      node.addEventListener('click', async () => {
        const item = items.find((x) => x.id === node.dataset.goto);
        await applyTruth(item.latitude, item.longitude, { moveMap: true });
        log(`已切换到收藏点「${item.name}」`, 'ok');
      });
    }
    for (const node of list.querySelectorAll('[data-drop]')) {
      node.addEventListener('click', async () => {
        const item = items.find((x) => x.id === node.dataset.drop);
        if (!confirmAction(`收藏「${item.name}」`)) return;
        await del(`/api/favorites/${item.id}`);
        log(`已删除收藏「${item.name}」`);
        void loadFavorites();
      });
    }
  } catch (err) {
    $('favorites-list').innerHTML = `<li class="lib-empty">载入失败：${escapeHtml(err.message)}</li>`;
  }
}

async function addFavorite() {
  const name = window.prompt('给这个点起个名字：', `${truth.lat.toFixed(5)}, ${truth.lon.toFixed(5)}`);
  if (name === null) return;
  try {
    await post('/api/favorites', { name, latitude: truth.lat, longitude: truth.lon });
    toast('已加入收藏', 'ok');
    void loadFavorites();
  } catch (err) {
    toast(`收藏失败：${err.message}`, 'error');
  }
}

async function loadPresets() {
  try {
    const items = await api('/api/presets');
    const list = $('presets-list');
    if (!items.length) {
      list.innerHTML = '<li class="lib-empty">还没有场景预设。</li>';
      return;
    }
    list.innerHTML = items
      .map((item) => {
        const modeLabel = { fixed: '固定点', route: '路线', joystick: '摇杆' }[item.mode] ?? item.mode;
        const where =
          item.mode === 'route'
            ? `${item.points.length} 个途经点`
            : formatCoord(item.latitude, item.longitude);
        return `<li>
          <div class="lib-main" data-apply="${item.id}">
            <div class="lib-name">${escapeHtml(item.name)}</div>
            <div class="lib-meta">${modeLabel}　${where}${item.speed ? `　${item.speed} m/s` : ''}</div>
          </div>
          <div class="lib-actions"><button class="btn-ghost btn-xs" data-drop="${item.id}">删除</button></div>
        </li>`;
      })
      .join('');

    for (const node of list.querySelectorAll('[data-apply]')) {
      node.addEventListener('click', () => applyPreset(items.find((x) => x.id === node.dataset.apply)));
    }
    for (const node of list.querySelectorAll('[data-drop]')) {
      node.addEventListener('click', async () => {
        const item = items.find((x) => x.id === node.dataset.drop);
        if (!confirmAction(`场景「${item.name}」`)) return;
        await del(`/api/presets/${item.id}`);
        log(`已删除场景「${item.name}」`);
        void loadPresets();
      });
    }
  } catch (err) {
    $('presets-list').innerHTML = `<li class="lib-empty">载入失败：${escapeHtml(err.message)}</li>`;
  }
}

/** 恢复一整套测试场景：底图、坐标/路线、速度、手感全部还原。 */
async function applyPreset(preset) {
  if (!preset) return;
  await withBusy(async () => {
    try {
      setMode(preset.mode);

      if (preset.mode === 'route') {
        await setRoutePoints(preset.points ?? [], { fit: true });
      } else {
        await applyTruth(preset.latitude, preset.longitude, { moveMap: true });
      }

      if (preset.speed) {
        const select = preset.mode === 'joystick' ? $('joy-speed') : $('route-speed');
        select.value = String(preset.speed);
      }

      if (preset.tile_source && preset.tile_source !== mapView.tileKey) {
        $('tile-select').value = preset.tile_source;
        mapView.setTileSource(preset.tile_source, { recenter: true });
      }

      if (preset.motion && Object.keys(preset.motion).length) {
        renderMotion(preset.motion);
        await post('/api/motion', collectMotion());
      }

      log(`已套用场景「${preset.name}」`, 'ok');
      toast(`已套用场景：${preset.name}`, 'ok');
    } catch (err) {
      toast(`套用场景失败：${err.message}`, 'error');
    }
  });
}

async function loadRoutes() {
  try {
    const items = await api('/api/routes');
    const list = $('routes-list');
    if (!items.length) {
      list.innerHTML = '<li class="lib-empty">路线库还是空的。铺好路线后点「存进路线库」。</li>';
      return;
    }
    list.innerHTML = items
      .map(
        (item) => `<li>
          <div class="lib-main" data-load="${item.id}">
            <div class="lib-name">${escapeHtml(item.name)}</div>
            <div class="lib-meta">${item.points} 个点　${formatDistance(item.total_length)}　${item.created.slice(0, 10)}</div>
          </div>
          <div class="lib-actions">
            <button class="btn-ghost btn-xs" data-play="${item.id}">载入</button>
            <button class="btn-ghost btn-xs" data-drop="${item.id}">删除</button>
          </div>
        </li>`,
      )
      .join('');

    for (const node of list.querySelectorAll('[data-load]')) {
      node.addEventListener('click', () => loadRouteFromLibrary(node.dataset.load));
    }
    for (const node of list.querySelectorAll('[data-play]')) {
      node.addEventListener('click', () => loadRouteFromLibrary(node.dataset.play));
    }
    for (const node of list.querySelectorAll('[data-drop]')) {
      node.addEventListener('click', async () => {
        const item = items.find((x) => x.id === node.dataset.drop);
        if (!confirmAction(`路线「${item.name}」`)) return;
        await del(`/api/routes/${item.id}`);
        log(`已删除路线「${item.name}」`);
        void loadRoutes();
      });
    }
  } catch (err) {
    $('routes-list').innerHTML = `<li class="lib-empty">载入失败：${escapeHtml(err.message)}</li>`;
  }
}

async function loadRouteFromLibrary(routeId) {
  await withBusy(async () => {
    try {
      const data = await api(`/api/routes/${routeId}`);
      activeRouteId = data.id;
      setMode('route');
      await setRoutePoints(data.points, { fit: true });
      log(`已从路线库载入「${data.name}」：${data.points.length} 个点`, 'ok');
      toast(`已载入路线：${data.name}`, 'ok');
    } catch (err) {
      toast(`载入路线失败：${err.message}`, 'error');
    }
  });
}

async function saveRouteToLibrary() {
  if (routePoints.length < 2) {
    toast('至少要两个途经点才能存成路线', 'error');
    return;
  }
  const name = window.prompt('给这条路线起个名字：', activeRouteId ? undefined : '新路线');
  if (name === null) return;

  await withBusy(async () => {
    try {
      const saved = await post('/api/routes', { id: activeRouteId, name, points: routePoints });
      activeRouteId = saved.id;
      toast(`已存入路线库：${saved.name}`, 'ok');
      log(`路线已保存为「${saved.name}」（${saved.points} 个点，${formatDistance(saved.total_length)}）`, 'ok');
      void loadRoutes();
    } catch (err) {
      toast(`保存路线失败：${err.message}`, 'error');
    }
  });
}

async function savePreset() {
  const name = window.prompt('给这个场景起个名字：', '新场景');
  if (name === null) return;

  await withBusy(async () => {
    try {
      await post('/api/presets', {
        name,
        mode,
        latitude: truth.lat,
        longitude: truth.lon,
        points: mode === 'route' ? routePoints : [],
        speed: parseFloat(mode === 'joystick' ? $('joy-speed').value : $('route-speed').value),
        motion: collectMotion(),
        tile_source: mapView.tileKey,
      });
      toast(`已保存场景：${name}`, 'ok');
      void loadPresets();
    } catch (err) {
      toast(`保存场景失败：${err.message}`, 'error');
    }
  });
}

// ---------- 设置 ----------

async function loadSettings() {
  try {
    const data = await api('/api/settings');
    $('geocoder-provider').value = data.geocoder.provider;
    $('geocode-city').value = data.geocoder.city ?? '';
    // key 回填会让任何打开页面的人直接看到，所以只显示"已配置"状态
    $('amap-key').placeholder = data.geocoder.amap_key
      ? '已配置（留空则保持不变）'
      : '到 console.amap.com 申请「Web 服务」类型的 key';
    updateSettingsStatus(data.geocoder);
  } catch (err) {
    log(`载入设置失败：${err.message}`, 'err');
  }
}

function updateSettingsStatus(geocoder) {
  const provider = geocoder?.provider ?? $('geocoder-provider').value;
  const hasKey = geocoder?.amap_key_configured ?? geocoder?.amap_key;
  const label = provider === 'amap' ? '高德' : 'Nominatim';
  $('search-provider').textContent = label;
  $('settings-summary').textContent = `${label}${provider === 'amap' && !hasKey ? '（缺 key）' : ''} · 移动手感`;
}

async function saveSettings() {
  await withBusy(async () => {
    const status = $('settings-status');
    try {
      const typedKey = $('amap-key').value.trim();
      const data = await post('/api/settings', {
        geocoder: {
          provider: $('geocoder-provider').value,
          city: $('geocode-city').value,
          // 留空表示不改动已有 key，避免用户只想改城市却把 key 清掉了
          ...(typedKey ? { amap_key: typedKey } : {}),
        },
      });

      $('amap-key').value = '';
      $('amap-key').placeholder = data.geocoder.amap_key
        ? '已配置（留空则保持不变）'
        : '到 console.amap.com 申请「Web 服务」类型的 key';
      updateSettingsStatus({ ...data.geocoder, amap_key_configured: Boolean(data.geocoder.amap_key) });

      status.textContent = '已保存';
      status.className = 'inline-status ok';
      setTimeout(() => { status.textContent = ''; status.className = 'inline-status'; }, 2500);
      log('设置已保存到 data/config.json', 'ok');
    } catch (err) {
      status.textContent = err.message;
      status.className = 'inline-status err';
    }
  });
}

// ---------- 移动手感 ----------

const MOTION_FIELDS = [
  { key: 'tick_hz', slider: 'm-tick', label: 'v-tick', digits: 1 },
  { key: 'acceleration', slider: 'm-accel', label: 'v-accel', digits: 1 },
  { key: 'turn_slowdown_angle', slider: 'm-angle', label: 'v-angle', digits: 0 },
  { key: 'turn_slowdown_factor', slider: 'm-factor', label: 'v-factor', digits: 2 },
  { key: 'joystick_deceleration', slider: 'm-jdecel', label: 'v-jdecel', digits: 1 },
  { key: 'noise_sigma_m', slider: 'm-noise', label: 'v-noise', digits: 1 },
];

let motionPushTimer = null;

function renderMotion(motion) {
  for (const field of MOTION_FIELDS) {
    const slider = $(field.slider);
    const value = motion?.[field.key];
    if (value != null) slider.value = value;
    $(field.label).textContent = Number(slider.value).toFixed(field.digits);
  }
  updateMotionSummary();
}

function collectMotion() {
  const values = {};
  for (const field of MOTION_FIELDS) values[field.key] = parseFloat($(field.slider).value);
  return values;
}

function updateMotionSummary() {
  const m = collectMotion();
  $('motion-summary').textContent =
    `${m.tick_hz} Hz · 加减速 ${m.acceleration} · 转弯 >${m.turn_slowdown_angle}° 减速 · 噪声 ${m.noise_sigma_m} 米`;
}

async function pushMotion() {
  try {
    renderMotion(await post('/api/motion', collectMotion()));
  } catch (err) {
    toast(`手感参数下发失败：${err.message}`, 'error');
  }
}

function bindMotion() {
  for (const field of MOTION_FIELDS) {
    const slider = $(field.slider);
    slider.addEventListener('input', () => {
      $(field.label).textContent = Number(slider.value).toFixed(field.digits);
      updateMotionSummary();
      // 拖动时事件比下发频率密得多，节流一下
      if (motionPushTimer) clearTimeout(motionPushTimer);
      motionPushTimer = setTimeout(pushMotion, 250);
    });
  }

  $('btn-motion-reset').addEventListener('click', () => {
    renderMotion(config.motion_defaults);
    void pushMotion();
  });
}

// ---------- 轮询 ----------

async function pollSession() {
  try {
    renderSession(await api('/api/session'));
  } catch {
    // 轮询失败静默处理，不刷屏
  }
}

// ---------- 启动 ----------

function fillSpeedSelect(select, presets, defaultKey) {
  select.innerHTML = Object.entries(presets)
    .map(
      ([name, value]) =>
        `<option value="${value}" ${name === defaultKey ? 'selected' : ''}>${name}（${value} m/s）</option>`,
    )
    .join('');
}

function bindEvents() {
  // 注意：这里必须用箭头函数包一层。直接写 `addEventListener('click', connect)`
  // 会把 MouseEvent 当成 connect 的第一个参数（force）传进去，于是每次点击
  // 都变成"跳过镜像检查"，而且完全不报错 —— 静默地把安全阀一直开着。
  $('btn-connect').addEventListener('click', () => connect());
  $('btn-connect-force').addEventListener('click', () => connect(true));
  $('btn-mount-image').addEventListener('click', mountDeveloperImage);
  $('btn-disconnect').addEventListener('click', disconnect);
  $('btn-recheck').addEventListener('click', refreshPreflight);

  // 换一台手机连的时候，体检结果和后续的连接都要跟着切过去
  $('device-select').addEventListener('change', () => {
    chosenUdid = $('device-select').value || null;
    void refreshPreflight();
  });
  $('btn-set').addEventListener('click', setLocation);
  $('btn-clear').addEventListener('click', stopAll);
  $('btn-fav-add').addEventListener('click', addFavorite);
  $('btn-locate').addEventListener('click', () => mapView.panToPick());

  $('btn-route-play').addEventListener('click', playRoute);
  $('btn-route-stop').addEventListener('click', stopAll);
  $('btn-route-clear').addEventListener('click', async () => {
    activeRouteId = null;
    await setRoutePoints([]);
    log('已清空途经点。');
  });
  $('btn-route-import').addEventListener('click', () => $('file-gpx').click());
  $('file-gpx').addEventListener('change', () => {
    if ($('file-gpx').files[0]) void importGpx($('file-gpx').files[0]);
    $('file-gpx').value = '';
  });
  $('btn-route-export').addEventListener('click', exportGpx);
  $('btn-route-save').addEventListener('click', saveRouteToLibrary);

  $('btn-joy-start').addEventListener('click', startJoystick);
  $('btn-joy-stop').addEventListener('click', stopAll);

  $('btn-save-settings').addEventListener('click', saveSettings);

  // GPX 拖到导入按钮上也能导入
  const importButton = $('btn-route-import');
  importButton.addEventListener('dragover', (event) => event.preventDefault());
  importButton.addEventListener('drop', (event) => {
    event.preventDefault();
    const file = event.dataTransfer?.files?.[0];
    if (file) void importGpx(file);
  });

  $('mode-tabs').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-mode]');
    if (button) setMode(button.dataset.mode);
  });

  $('library-tabs').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-lib]');
    if (!button) return;
    for (const node of $('library-tabs').querySelectorAll('button')) {
      node.classList.toggle('active', node === button);
    }
    for (const panel of document.querySelectorAll('.lib-panel')) {
      panel.hidden = panel.dataset.libPanel !== button.dataset.lib;
    }
  });

  $('tile-select').addEventListener('change', () => {
    mapView.setTileSource($('tile-select').value, { recenter: true });
    void post('/api/settings', { tile_source: $('tile-select').value });
  });

  $('btn-clear-log').addEventListener('click', () => {
    $('log').innerHTML = '';
  });

  // 搜索：打字时给模糊候选，回车/点按钮给完整结果
  $('search-input').addEventListener('input', (event) => {
    const value = event.target.value;
    if (searchTimer) clearTimeout(searchTimer);
    if (value.trim().length < 2) return;
    searchTimer = setTimeout(() => runSearch(value, { suggest: true }), 450);
  });
  $('search-input').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      if (searchTimer) clearTimeout(searchTimer);
      void runSearch(event.target.value);
    }
  });
  $('btn-search').addEventListener('click', () => {
    if (searchTimer) clearTimeout(searchTimer);
    void runSearch($('search-input').value);
  });

  for (const id of ['input-lat', 'input-lon']) {
    $(id).addEventListener('change', () => {
      const lat = parseFloat($('input-lat').value);
      const lon = parseFloat($('input-lon').value);
      if (Number.isNaN(lat) || Number.isNaN(lon)) return;
      void applyTruth(lat, lon, { fromInput: true });
    });
  }

  // 拖动地图标记微调 —— 搜索到地址后想挪一点，拖比改数字直观
  mapView.onPickDrag(async (lat, lon) => {
    await applyTruth(lat, lon, { moveMap: false });
    log(`标记已拖动到 ${formatCoord(lat, lon)}`, 'info');
  });

  mapView.onClick(async (lat, lon) => {
    if (mode === 'route') {
      routePoints = [...routePoints, [lat, lon]];
      updateRouteSummary();
      await mapView.setRoutePoints(routePoints);
      log(`增加途经点 #${routePoints.length}：${formatCoord(lat, lon)}`, 'info');
      return;
    }
    await applyTruth(lat, lon, { moveMap: false });
    log(`选定 ${formatCoord(lat, lon)} (WGS-84)`, 'info');
  });

  window.addEventListener('resize', () => joystick.resize());
}

async function init() {
  bindEvents();

  try {
    config = await api('/api/config');
    log(`配置已载入：推点频率 ${config.tick_hz} Hz，底图 ${getActiveCrs()}`, 'info');
  } catch (err) {
    log(`载入配置失败：${err.message}`, 'err');
    toast('载入配置失败，请确认服务在运行', 'error');
    return;
  }

  $('tile-select').innerHTML = Object.entries(config.tile_sources)
    .map(([key, src]) => `<option value="${key}">${src.attribution.replace(/&copy;\s*/, '')}</option>`)
    .join('');

  fillSpeedSelect($('route-speed'), config.speed_presets, '驾车');
  fillSpeedSelect($('joy-speed'), config.speed_presets, config.default_speed);
  renderMotion(config.motion);
  bindMotion();

  mapView.init(config, { lat: truth.lat, lon: truth.lon });
  joystick.resize();
  setMode('fixed');
  updateRouteSummary();

  await refreshPreflight();
  await pollSession();
  await applyTruth(truth.lat, truth.lon, { moveMap: false });

  void loadSettings();
  void loadFavorites();
  void loadPresets();
  void loadRoutes();

  setInterval(pollSession, 3000);
}

init();
