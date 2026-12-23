// 摇杆控件。自己用 Canvas 画，比引第三方库更可控。
//
// 方位角约定：**屏幕正上方是正北 0°，顺时针增大**（东 90°、南 180°、西 270°）。
// 换算用 atan2(dx, -dy) —— y 取负是因为屏幕坐标 y 向下。

export class Joystick {
  constructor(canvas, { onChange } = {}) {
    this.canvas = canvas;
    this.ctx = null;
    this.size = { w: 220, h: 220 };

    this.bearing = 0;
    this.magnitude = 0;
    this.active = false;

    // 是否处于"会真正下发指令"的状态。未进入摇杆模式时拖动只是预览方向手感，
    // 读数会明确显示"未启用"，不假装在走。
    this.enabled = false;
    this.onChange = onChange ?? (() => {});

    this._bind();
  }

  get speedFactor() {
    return this.magnitude;
  }

  setEnabled(enabled) {
    if (this.enabled === enabled) return;
    this.enabled = enabled;
    if (!enabled) this.reset();
    else this.render();
  }

  reset() {
    this.active = false;
    this.magnitude = 0;
    this.render();
    this._emit();
  }

  resize() {
    const rect = this.canvas.getBoundingClientRect();
    // 面板隐藏时尺寸是 0，据此刻算的半径为负，Canvas 的 arc() 会抛
    // IndexSizeError。而调用方在很靠前的位置，一抛会把后续初始化全带掉，
    // 所以这里必须安静地跳过。面板显示出来时调用方会再调一次。
    if (rect.width < 4 || rect.height < 4) return false;

    const dpr = window.devicePixelRatio || 1;
    this.size = { w: rect.width, h: rect.height };
    this.canvas.width = rect.width * dpr;
    this.canvas.height = rect.height * dpr;
    this.ctx = this.canvas.getContext('2d');
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.render();
    return true;
  }

  get radius() {
    return Math.max(1, Math.min(this.size.w, this.size.h) / 2 - 22);
  }

  // ---------- 绘制 ----------

  render() {
    const ctx = this.ctx;
    if (!ctx) return;

    const { w, h } = this.size;
    const cx = w / 2;
    const cy = h / 2;
    const radius = this.radius;

    ctx.clearRect(0, 0, w, h);

    // 外圈
    ctx.beginPath();
    ctx.arc(cx, cy, radius, 0, Math.PI * 2);
    ctx.strokeStyle = this.enabled ? '#39415a' : '#2a2f3d';
    ctx.lineWidth = 2;
    ctx.stroke();

    // 十字准线
    ctx.beginPath();
    ctx.moveTo(cx, cy - radius);
    ctx.lineTo(cx, cy + radius);
    ctx.moveTo(cx - radius, cy);
    ctx.lineTo(cx + radius, cy);
    ctx.strokeStyle = '#242835';
    ctx.lineWidth = 1;
    ctx.stroke();

    // 方位刻度
    ctx.fillStyle = this.enabled ? '#8e94a6' : '#5a6072';
    ctx.font = '11px system-ui, sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('N', cx, cy - radius + 12);
    ctx.fillText('S', cx, cy + radius - 12);
    ctx.fillText('E', cx + radius - 12, cy);
    ctx.fillText('W', cx - radius + 12, cy);

    const rad = (this.bearing * Math.PI) / 180;
    const knobX = cx + Math.sin(rad) * radius * this.magnitude;
    const knobY = cy - Math.cos(rad) * radius * this.magnitude;

    if (this.magnitude > 0) {
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(knobX, knobY);
      ctx.strokeStyle = this.enabled ? 'rgba(76,141,255,.55)' : 'rgba(120,128,150,.35)';
      ctx.lineWidth = 3;
      ctx.stroke();
    }

    ctx.beginPath();
    ctx.arc(knobX, knobY, this.active ? 20 : 17, 0, Math.PI * 2);
    ctx.fillStyle = !this.enabled ? '#2b3040' : this.active ? '#4c8dff' : '#3a4159';
    ctx.fill();
    ctx.strokeStyle = this.enabled ? '#4a5470' : '#343a4a';
    ctx.lineWidth = 2;
    ctx.stroke();
  }

  // ---------- 交互 ----------

  _pointerToJoy(clientX, clientY) {
    const rect = this.canvas.getBoundingClientRect();
    const cx = rect.width / 2;
    const cy = rect.height / 2;
    const radius = this.radius;

    const dx = clientX - rect.left - cx;
    const dy = clientY - rect.top - cy;
    const distance = Math.hypot(dx, dy);

    this.magnitude = Math.min(1, distance / radius);
    if (distance > 3) {
      const degrees = (Math.atan2(dx, -dy) * 180) / Math.PI;
      this.bearing = (degrees + 360) % 360;
    }
  }

  _emit() {
    this.onChange({
      bearing: this.bearing,
      magnitude: this.magnitude,
      active: this.active,
      enabled: this.enabled,
    });
  }

  _bind() {
    const canvas = this.canvas;

    canvas.addEventListener('pointerdown', (event) => {
      // 未进入摇杆模式时也允许拖 —— 纯预览方向手感，不会下发任何指令
      canvas.setPointerCapture(event.pointerId);
      this.active = true;
      this._pointerToJoy(event.clientX, event.clientY);
      this.render();
      this._emit();
    });

    canvas.addEventListener('pointermove', (event) => {
      if (!this.active) return;
      this._pointerToJoy(event.clientX, event.clientY);
      this.render();
      this._emit();
    });

    const release = (event) => {
      if (!this.active) return;
      this.active = false;
      this.magnitude = 0;
      canvas.releasePointerCapture?.(event.pointerId);
      this.render();
      this._emit();
    };

    canvas.addEventListener('pointerup', release);
    canvas.addEventListener('pointercancel', release);
    canvas.addEventListener('pointerleave', release);
  }
}

const COMPASS = ['北', '东北', '东', '东南', '南', '西南', '西', '西北'];

export function compassName(bearing) {
  return COMPASS[Math.round(bearing / 45) % 8];
}
