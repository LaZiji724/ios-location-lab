/*
 * 前端运行期验证：用本机 Chrome 无头加载页面，抓所有 console / pageerror，
 * 并模拟一次地图点击，确认坐标真的跟着变。
 *
 *     node ui-check.mjs [页面地址]
 *
 * 为什么需要它：`node --check` 只能证明语法没错，证明不了跑起来不出错 ——
 * 变量名写错、await 漏写、Leaflet API 用错，都要真跑一遍才暴露。
 * 服务得先在 http://127.0.0.1:8765 起着。
 */

import puppeteer from 'puppeteer-core';

const CHROME = process.env.CHROME_PATH ?? '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const URL = process.argv[2] ?? 'http://127.0.0.1:8765';

const results = [];
const record = (ok, name, detail = '') => results.push({ ok, name, detail });

const browser = await puppeteer.launch({
  executablePath: CHROME,
  headless: 'new',
  args: ['--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage'],
});

const page = await browser.newPage();
await page.setViewport({ width: 1280, height: 1000 });

const consoleErrors = [];
const pageErrors = [];
const failedRequests = [];
const badResponses = [];

page.on('console', (msg) => {
  if (msg.type() === 'error') consoleErrors.push(msg.text());
});
page.on('pageerror', (err) => pageErrors.push(err.message));
page.on('requestfailed', (req) => failedRequests.push(`${req.url()} :: ${req.failure()?.errorText}`));
// 4xx/5xx 是"请求成功但响应是错误"，不会进 requestfailed，得单独收，
// 否则只能看到一句没头没尾的 "Failed to load resource: 404"
page.on('response', (res) => {
  if (res.status() >= 400) badResponses.push(`${res.status()} ${res.url()}`);
});

try {
  await page.goto(URL, { waitUntil: 'networkidle2', timeout: 45000 });
  await page.waitForSelector('.leaflet-container', { timeout: 15000 });
  await new Promise((r) => setTimeout(r, 2500)); // 让异步的 config/preflight 落定

  // --- 页面结构 ---
  const structure = await page.evaluate(() => {
    const checklist = [...document.querySelectorAll('#checklist li')].map((li) => ({
      key: li.dataset.key,
      state: li.dataset.state,
      detail: li.querySelector('.detail')?.textContent ?? '',
    }));
    return {
      title: document.title,
      hasLeaflet: typeof window.L !== 'undefined',
      leafletVersion: window.L?.version ?? null,
      tilePaneCount: document.querySelectorAll('.leaflet-tile-pane img').length,
      checklist,
      sessionPill: document.getElementById('session-pill')?.textContent ?? '',
      tileOptions: [...document.querySelectorAll('#tile-select option')].map((o) => o.value),
      readout: document.getElementById('map-readout')?.textContent ?? '',
    };
  });

  record(structure.hasLeaflet, 'Leaflet 已加载', `版本 ${structure.leafletVersion}`);
  record(structure.tilePaneCount > 0, '地图瓦片已渲染', `${structure.tilePaneCount} 张瓦片`);
  record(
    structure.checklist.length === 4 && structure.checklist.every((c) => c.state),
    '前置条件四项均已渲染',
    structure.checklist.map((c) => `${c.key}=${c.state}`).join(' '),
  );
  record(structure.tileOptions.length >= 2, '底图下拉已填充', structure.tileOptions.join(','));

  // --- 交互：点地图取点 ---
  const box = await page.$eval('#map', (el) => {
    const r = el.getBoundingClientRect();
    return { x: r.x, y: r.y, width: r.width, height: r.height };
  });
  const before = await page.$eval('#input-lat', (el) => el.value);

  // 点在地图中心偏右下，确保落在容器内且与当前标记不重合
  await page.mouse.click(box.x + box.width * 0.62, box.y + box.height * 0.62);
  await new Promise((r) => setTimeout(r, 1800));

  const after = await page.evaluate(() => ({
    lat: document.getElementById('input-lat').value,
    lon: document.getElementById('input-lon').value,
    markerCount: document.querySelectorAll('.map-pin').length,
    readout: document.getElementById('map-readout').textContent,
    compare: document.getElementById('coord-compare').textContent.replace(/\s+/g, ' ').trim(),
  }));

  record(after.lat !== before, '地图点击更新了坐标输入框', `${before} → ${after.lat}, ${after.lon}`);
  record(after.markerCount === 1, '地图上恰好一个标记', `找到 ${after.markerCount} 个`);
  record(/WGS-84/.test(after.readout), '读数显示了坐标基准', after.readout);
  record(/WGS-84/.test(after.compare) && /GCJ-02/.test(after.compare), '两种坐标对照均已显示', after.compare.slice(0, 120));

  // --- 切底图：坐标系不同，标记必须重算位置；瓦片也必须真能加载出来 ---
  await page.select('#tile-select', 'gaode');
  await new Promise((r) => setTimeout(r, 3000));
  const afterSwitch = await page.evaluate(() => {
    const tiles = [...document.querySelectorAll('.leaflet-tile-pane img')];
    const gaodeTiles = tiles.filter((img) => img.src.includes('autonavi'));
    return {
      markerCount: document.querySelectorAll('.map-pin').length,
      readout: document.getElementById('map-readout').textContent,
      gaodeTileCount: gaodeTiles.length,
      // naturalWidth > 0 才能证明图片真的解码成功了 ——
      // 只数 <img> 标签的话，加载失败的占位图也会被算进去
      gaodeLoaded: gaodeTiles.filter((img) => img.naturalWidth > 0).length,
    };
  });
  record(afterSwitch.markerCount === 1, '切换到底图后标记仍在且唯一', `找到 ${afterSwitch.markerCount} 个`);
  record(
    afterSwitch.gaodeLoaded > 0,
    '高德底图瓦片真的加载出来了',
    `请求 ${afterSwitch.gaodeTileCount} 张，成功解码 ${afterSwitch.gaodeLoaded} 张`,
  );

  await page.select('#tile-select', 'osm');
  await new Promise((r) => setTimeout(r, 1500));

  // --- 路线模式：地图点选途经点 ---
  await page.click('#mode-tabs button[data-mode="route"]');
  await new Promise((r) => setTimeout(r, 400));
  // 避开正中心（那儿有标记），也避开卡片边缘
  await page.mouse.click(box.x + box.width * 0.32, box.y + box.height * 0.38);
  await new Promise((r) => setTimeout(r, 600));
  await page.mouse.click(box.x + box.width * 0.58, box.y + box.height * 0.62);
  await new Promise((r) => setTimeout(r, 900));

  const routeInfo = await page.evaluate(() => ({
    count: document.getElementById('route-count').textContent.trim(),
    length: document.getElementById('route-length').textContent.trim(),
    lineCount: document.querySelectorAll('.route-line').length,
    playDisabled: document.getElementById('btn-route-play').disabled,
  }));

  record(routeInfo.count.startsWith('2'), '路线模式：两次点击记为两个途经点', routeInfo.count);
  record(/[1-9]/.test(routeInfo.length), '路线全长已算出', routeInfo.length);
  record(routeInfo.lineCount === 1, '地图上画出了路线虚线', `${routeInfo.lineCount} 条`);
  record(routeInfo.playDisabled, '未连接设备时「开始回放」保持禁用');

  // --- 摇杆模式：方向换算的符号约定最容易写反，两个正交方向都验 ---
  await page.click('#mode-tabs button[data-mode="joystick"]');
  await new Promise((r) => setTimeout(r, 600));

  const joySize = await page.evaluate(() => {
    const c = document.getElementById('joystick');
    return { w: c.width, h: c.height };
  });
  record(joySize.w > 0 && joySize.h > 0, '摇杆面板显示后画布尺寸已正确初始化', `${joySize.w}x${joySize.h}`);

  const jbox = await page.$eval('#joystick', (c) => {
    const r = c.getBoundingClientRect();
    return { x: r.x, y: r.y, width: r.width, height: r.height };
  });
  const cx = jbox.x + jbox.width / 2;
  const cy = jbox.y + jbox.height / 2;

  const dragTo = async (dx, dy) => {
    await page.mouse.move(cx, cy);
    await page.mouse.down();
    await page.mouse.move(cx + dx, cy + dy, { steps: 6 });
    await new Promise((r) => setTimeout(r, 350));
    const text = await page.evaluate(() =>
      document.getElementById('joy-kv').textContent.replace(/\s+/g, ' ').trim(),
    );
    await page.mouse.up();
    await new Promise((r) => setTimeout(r, 200));
    return text;
  };

  // 注意：textContent 会把 <dt> 和 <dd> 直接连起来（"方向0° 北速度…"），
  // 中间没有空格，所以正则里别假设有分隔符
  const dirOf = (text) => {
    const m = text.match(/方向\s*(\d+)°\s*(\S)/);
    return m ? { deg: Number(m[1]), name: m[2] } : null;
  };

  // 向上 = 正北（0°）
  const north = await dragTo(0, -jbox.height * 0.32);
  const northDir = dirOf(north);
  record(northDir?.deg === 0 && northDir?.name === '北', '摇杆向上拖 → 正北 0°', north);

  // 向右 = 正东（90°）。这条专门盯 atan2(dx, -dy) 的符号约定
  const east = await dragTo(jbox.width * 0.32, 0);
  const eastDir = dirOf(east);
  record(eastDir?.deg === 90 && eastDir?.name === '东', '摇杆向右拖 → 正东 90°', east);

  // 向下 = 正南（180°）
  const south = await dragTo(0, jbox.height * 0.32);
  const southDir = dirOf(south);
  record(southDir?.deg === 180 && southDir?.name === '南', '摇杆向下拖 → 正南 180°', south);

  // 未进入摇杆模式时，读数必须明确说"未启用"，不能假装在走
  record(/未启用/.test(north), '未连接时速度显示为未启用', north);

  // --- 移动手感面板：参数必须能即时改并下发到服务端 ---
  const motionInit = await page.evaluate(() => ({
    tick: document.getElementById('m-tick').value,
    accel: document.getElementById('m-accel').value,
    summary: document.getElementById('motion-summary').textContent,
  }));
  record(
    Number(motionInit.tick) > 0 && Number(motionInit.accel) > 0,
    '手感滑块已按配置初始化',
    `tick=${motionInit.tick} accel=${motionInit.accel}`,
  );
  record(/Hz/.test(motionInit.summary), '手感摘要已渲染', motionInit.summary);

  await page.evaluate(() => {
    document.getElementById('settings-details').open = true;
    const slider = document.getElementById('m-accel');
    slider.value = '4.5';
    // 必须派发 input 事件，直接改 value 不会触发监听器
    slider.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await new Promise((r) => setTimeout(r, 900));

  const afterSlider = await page.evaluate(() => ({
    label: document.getElementById('v-accel').textContent,
    summary: document.getElementById('motion-summary').textContent,
  }));
  record(afterSlider.label === '4.5', '拖动滑块后读数立刻更新', afterSlider.label);
  record(/加减速 4.5/.test(afterSlider.summary), '摘要同步更新', afterSlider.summary);

  // 防抖 250ms + 一次往返，等够再确认服务端真的收到了
  const serverAccel = await page.evaluate(async () => {
    const cfg = await (await fetch('/api/config')).json();
    return cfg.motion.acceleration;
  });
  record(serverAccel === 4.5, '参数已实际下发到服务端', `服务端 acceleration=${serverAccel}`);

  await page.click('#btn-motion-reset');
  await new Promise((r) => setTimeout(r, 1000));
  const afterReset = await page.evaluate(async () => ({
    slider: document.getElementById('m-accel').value,
    server: (await (await fetch('/api/config')).json()).motion.acceleration,
  }));
  record(
    Number(afterReset.slider) !== 4.5 && afterReset.server !== 4.5,
    '「恢复默认」把参数改回去了',
    `滑块=${afterReset.slider} 服务端=${afterReset.server}`,
  );

  // --- 地址搜索：搜索 → 结果 → 点选定位 ---
  const providerBadge = await page.$eval('#search-provider', (el) => el.textContent.trim());
  record(providerBadge.length > 1, '搜索服务商徽章已显示', providerBadge);

  await page.type('#search-input', '天安门');
  await page.click('#btn-search');
  // 走真实网络（Nominatim），留足超时；等"搜索中…"消失
  await page
    .waitForFunction(
      () => {
        const list = document.getElementById('search-results');
        return list && list.querySelector('li') && !list.textContent.includes('搜索中');
      },
      { timeout: 30000 },
    )
    .catch(() => {});

  const firstResult = await page.evaluate(() => {
    const li = document.querySelector('#search-results li');
    if (!li) return null;
    return { text: li.textContent.replace(/\s+/g, ' ').trim().slice(0, 110) };
  });
  record(!!firstResult, '搜索返回了结果', firstResult?.text ?? '（无结果，可能是网络问题）');
  record(!!firstResult && /WGS-84/.test(firstResult.text), '结果里显示了 WGS-84 坐标');

  if (firstResult) {
    await page.click('#search-results li');
    await new Promise((r) => setTimeout(r, 1500));
    const picked = await page.evaluate(() => document.getElementById('input-lat').value);
    // 天安门在 39.9 附近；只要不是默认值且落在北京纬度带就算命中
    record(
      Math.abs(Number(picked) - 39.9) < 0.5,
      '点击搜索结果后坐标已更新到该地址',
      `latitude=${picked}`,
    );
  }

  // --- 拖动标记微调（用户明确要求：定位后还能手动改） ---
  const pinBox = await page.$eval('.map-pin', (el) => {
    const r = el.getBoundingClientRect();
    return { x: r.x + r.width / 2, y: r.y + r.height / 2 };
  });
  const latBeforeDrag = await page.$eval('#input-lat', (el) => el.value);
  await page.mouse.move(pinBox.x, pinBox.y);
  await page.mouse.down();
  await page.mouse.move(pinBox.x + 55, pinBox.y + 45, { steps: 10 });
  await page.mouse.up();
  await new Promise((r) => setTimeout(r, 1500));
  const latAfterDrag = await page.$eval('#input-lat', (el) => el.value);
  record(
    latAfterDrag !== latBeforeDrag,
    '拖动地图标记可以手动微调坐标',
    `${latBeforeDrag} → ${latAfterDrag}`,
  );

  // --- 场景库三个页签 ---
  const libTabs = await page.evaluate(() =>
    [...document.querySelectorAll('#library-tabs button')].map((b) => b.dataset.lib),
  );
  record(libTabs.length === 3, '场景库有三个页签', libTabs.join(','));

  await page.click('#library-tabs button[data-lib="routes"]');
  await new Promise((r) => setTimeout(r, 1200));
  const routesPanel = await page.evaluate(() => ({
    visible: !document.querySelector('[data-lib-panel="routes"]').hidden,
    text: document.getElementById('routes-list').textContent.replace(/\s+/g, ' ').trim().slice(0, 100),
  }));
  record(routesPanel.visible, '切到路线库页签后对应面板显示');
  record(!!routesPanel.text, '路线库列表已渲染', routesPanel.text);

  await page.click('#library-tabs button[data-lib="favorites"]');
  await new Promise((r) => setTimeout(r, 800));
  const favPanel = await page.evaluate(() => ({
    visible: !document.querySelector('[data-lib-panel="favorites"]').hidden,
    text: document.getElementById('favorites-list').textContent.replace(/\s+/g, ' ').trim().slice(0, 80),
  }));
  record(favPanel.visible && !!favPanel.text, '收藏页签已渲染', favPanel.text);

  // --- 错误汇总 ---
  const dedupe = (list) => [...new Set(list)];
  const isTileUrl = (u) => /tile\.openstreetmap|basemaps|autonavi|\.png/.test(u);

  // 瓦片类失败单独归类：国内网络访问境外瓦片源可能超时，这不算代码缺陷
  const tileFailures = dedupe([...failedRequests, ...badResponses].filter(isTileUrl));
  const otherFailures = dedupe([...failedRequests, ...badResponses].filter((u) => !isTileUrl(u)));
  const uniqueConsoleErrors = dedupe(consoleErrors);

  record(pageErrors.length === 0, '无未捕获的 JS 异常', dedupe(pageErrors).join(' | '));
  record(uniqueConsoleErrors.length === 0, '无 console 错误', uniqueConsoleErrors.join(' | '));
  record(otherFailures.length === 0, '无非瓦片的请求失败', otherFailures.slice(0, 5).join(' | '));

  if (tileFailures.length) {
    console.log(`\n注意：有 ${tileFailures.length} 类瓦片请求异常（多为网络原因，不计入缺陷）：`);
    for (const f of tileFailures.slice(0, 5)) console.log(`  ${f}`);
  }
} catch (err) {
  record(false, '执行过程未抛异常', err.message);
} finally {
  await browser.close();
}

// --- 报告 ---
let failed = 0;
console.log('\n前端运行期检查');
console.log('='.repeat(60));
for (const { ok, name, detail } of results) {
  if (!ok) failed += 1;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`);
  if (detail) console.log(`      ${detail}`);
}
console.log('='.repeat(60));
console.log(failed === 0 ? `全部通过（${results.length} 项）` : `${failed}/${results.length} 项失败`);

process.exit(failed === 0 ? 0 : 1);
