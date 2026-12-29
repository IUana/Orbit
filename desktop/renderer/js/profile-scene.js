// 画像页总览的图（D76）：今天的时间轴，太阳沿轨道落山，轨道就是时间。
// 几何计算是纯函数，test/profile.test.mjs 直接测；画图只用 createElementNS / textContent。

const NS = 'http://www.w3.org/2000/svg';

export function s(tag, attrs = {}, ...children) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'text') el.textContent = v;
    else el.setAttribute(k, v);
  }
  for (const c of children.flat(Infinity)) if (c) el.append(c);
  return el;
}

export const hhmm = (t) => {
  const m = Math.round(t * 60);
  return `${Math.floor(m / 60)}:${String(m % 60).padStart(2, '0')}`;
};

// ---------- 时间轴 ----------
const DAY_END = 24;

// 显示从“一小时前”到半夜；最早从 6 点画起，傍晚以后固定从 17 点画起，免得晚上只剩一小截
export function dayWindow(hour) {
  return [Math.min(17, Math.max(6, Math.floor(hour) - 1)), DAY_END];
}

// 太阳高度 0–1：6 点升起、15 点最高、24 点落到底
export const altitude = (t) => Math.max(0, Math.sin(((t - 6) / 18) * Math.PI));

// 标签排布：先放想要的那一侧，挤不下换另一侧，都挤不下就不写字（悬停仍能看到）。marks 按重要程度排好。
// 傍晚那段轨道很陡，前一个的下侧和后一个的上侧会落在同一高度，所以连高度一起比；y 是轨道上那个点
const labelY = (m, side) => (m.y || 0) + (side === 'up' ? -33 : 42);
export function placeMarks(marks, gap) {
  const taken = [];
  return marks.map((m) => {
    const order = m.side === 'up' ? ['up', 'down'] : ['down', 'up'];
    const side = order.find((k) => taken.every(([x, y]) => Math.abs(x - m.x) >= gap || Math.abs(y - labelY(m, k)) >= 40)) || null;
    if (side) taken.push([m.x, labelY(m, side)]);
    return { ...m, side };
  });
}

function ridge(w, H, base, amp, seed) {
  const pts = [];
  for (let x = 0; x <= w + 12; x += 12) {
    const u = x / 1080;
    pts.push(`${x},${(base - amp * (0.55 * Math.sin(u * 5.1 + seed) + 0.3 * Math.sin(u * 11.7 + seed * 2.3)
      + 0.15 * Math.sin(u * 27 + seed * 4.1))).toFixed(1)}`);
  }
  return `M0,${H} L${pts.join(' L')} L${w + 12},${H}Z`;
}

let played = false;

// day: {hour, quietFrom, slot, slotName, busy: [[a,b]], reminders: [{t, name}]}
export function drawScene(box, day) {
  const w = Math.max(300, box.clientWidth);
  const narrow = w < 800;
  const H = narrow ? 392 : 330;
  box.classList.toggle('narrow', narrow);          // 版式跟场景自己的宽度走，不看窗口宽度
  const [from, to] = dayWindow(day.hour);
  const now = Math.min(to, Math.max(from, day.hour));
  const x0 = narrow ? 26 : w * 0.47;
  const x1 = w - (narrow ? 14 : 26);
  const yTop = narrow ? 236 : 62;
  const yEnd = narrow ? 336 : 272;
  const X = (t) => x0 + ((t - from) / (to - from)) * (x1 - x0);
  const Y = (t) => yEnd - altitude(t) * (yEnd - yTop);
  const arc = (a, b) => {
    const p = [];
    for (let i = 0; i <= 48; i++) { const t = a + ((b - a) * i) / 48; p.push(`${X(t).toFixed(1)},${Y(t).toFixed(1)}`); }
    return `M${p.join(' L')}`;
  };
  const seg = (range, cls, title) => {
    const a = Math.max(from, range[0]);
    const b = Math.min(to, range[1]);
    return b > a ? s('path', { d: arc(a, b), class: `pf-seg ${cls}` }, s('title', { text: `${hhmm(range[0])} 到 ${hhmm(range[1])}，${title}` })) : null;
  };

  const marks = [];
  const add = (t, name, side, cls) => { if (t >= now - 0.01 && t <= to) marks.push({ t, x: X(t), y: Y(t), name, side, cls }); };
  if (day.slot) add(Math.max(day.slot[0], now), day.slotName, 'up', 'study');
  if (day.quietFrom !== null) add(day.quietFrom, '不主动打扰', 'up', 'quiet');
  for (const r of day.reminders) add(r.t, r.name.length > 7 ? `${r.name.slice(0, 7)}…` : r.name, 'down', 'life');
  const placed = placeMarks(marks, 78);

  const sun = s('g', { class: 'pf-sun' }, s('circle', { r: 58, fill: 'url(#pf-glow)' }), s('circle', { r: 21, class: 'pf-disc' }));
  const put = (t) => sun.setAttribute('transform', `translate(${X(t).toFixed(1)} ${Y(t).toFixed(1)})`);
  put(now);
  const stars = Array.from({ length: 60 }, (_, i) => [(i * 197.3) % w, (i * 61.7) % (H * 0.5), i])
    .filter(([x, y]) => (narrow ? y < 20 : x > w * 0.46 || y < 28) && placed.every((m) => Math.abs(x - m.x) > 46 || Math.abs(y - Y(m.t)) > 66));

  const svg = s('svg', { width: w, height: H, viewBox: `0 0 ${w} ${H}`, role: 'img',
    'aria-label': `今天的时间轴，现在 ${hhmm(day.hour)}。${marks.map((m) => `${hhmm(m.t)} ${m.name}`).join('，')}` },
  s('defs', {},
    s('linearGradient', { id: 'pf-sky', x2: 0, y2: 1 }, ...['a', 'b', 'c'].map((k, i) => s('stop', { offset: [0, 0.62, 1][i], class: `pf-sky-${k}` }))),
    s('radialGradient', { id: 'pf-glow' }, s('stop', { offset: 0, class: 'pf-glow-a' }), s('stop', { offset: 1, class: 'pf-glow-b' }))),
  s('rect', { width: w, height: H, fill: 'url(#pf-sky)' }),
  s('g', { class: 'pf-stars' }, stars.map(([x, y, i]) => s('circle', { cx: x, cy: y, r: i % 7 === 0 ? 1.3 : 0.7 }))),
  s('path', { d: ridge(w, H, H - 58, 18, 1.2), class: 'pf-hill1' }),
  s('path', { d: arc(from, now), class: 'pf-arc gone' }),
  s('path', { d: arc(now, to), class: 'pf-arc' }),
  day.busy.map((b) => seg(b, 'busy', '日程')),
  day.slot ? seg(day.slot, 'study', '空着') : null,
  day.quietFrom !== null ? seg([day.quietFrom, to], 'quiet', '不主动打扰') : null,
  sun,
  s('path', { d: ridge(w, H, H - 36, 15, 3.4), class: 'pf-hill2' }),
  s('path', { d: ridge(w, H, H - 16, 11, 5.6), class: 'pf-hill3' }),
  placed.map((m) => {
    const up = m.side === 'up';
    const y = Y(m.t);
    return s('g', { class: `pf-mark ${m.cls}` },
      s('title', { text: `${hhmm(m.t)} ${m.name}` }),
      m.cls === 'life' ? s('circle', { cx: m.x, cy: y, r: 5 }) : null,
      m.side ? [s('line', { x1: m.x, x2: m.x, y1: y + (up ? -9 : 9), y2: y + (up ? -20 : 20) }),
        s('text', { x: m.x, y: y + (up ? -41 : 34), 'text-anchor': 'middle', class: 't', text: hhmm(m.t) }),
        s('text', { x: m.x, y: y + (up ? -25 : 51), 'text-anchor': 'middle', text: m.name })] : null);
  }));

  box.querySelector('.pf-art')?.remove();
  const art = document.createElement('div');
  art.className = 'pf-art';
  art.append(svg);
  box.prepend(art);

  // 每次启动只播一遍：太阳从轨道起点走到现在
  if (!played && now > from && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    const t0 = performance.now();
    put(from);
    const step = (ts) => {
      const k = Math.min(1, Math.max(0, (ts - t0) / 1100));
      put(from + (now - from) * (1 - (1 - k) ** 3));
      if (k < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
    setTimeout(() => put(now), 1300);              // 窗口在后台时 rAF 不跑，保证最后停对位置
  }
  played = true;
}

// 重点清单（D100）的日期写法。“2027-01-10”离今天几天；负数是过了
export const daysTo = (day, today) => Math.round((Date.parse(day) - Date.parse(today)) / 86400000);
export const short = (day) => `${+day.slice(5, 7)} 月 ${+day.slice(8, 10)} 日`;
export function whenText(x, today) {
  if (!x.until) return x.level === 'parked' ? `${short(x.since)} 放下的` : '没定做到哪天';
  const n = daysTo(x.until, today);
  return `到 ${short(x.until)}，${n < 0 ? '已经过了' : n === 0 ? '今天是最后一天' : `还有 ${n} 天`}`;
}
