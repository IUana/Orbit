// DOM 小工具：h() 建元素、icon() 建线条图标、时间格式化。
// 全部用 createElement / textContent，不拼 HTML：网关来的文本可能带外部内容。

export const $ = (sel, root = document) => root.querySelector(sel);

export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);   // CSSOM，不受 CSP 限制
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'dataset') Object.assign(el.dataset, v);
    else if (v === true) el.setAttribute(k, '');
    else el.setAttribute(k, v);
  }
  append(el, children);
  return el;
}

function append(el, children) {
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
}

// 24×24 线条图标（自己画的几何路径，1.7 线宽、圆角端点）
const PATHS = {
  chat: 'M4.5 5.5h15a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H10l-4.5 3.5v-3.5h-1a1 1 0 0 1-1-1v-9a1 1 0 0 1 1-1z',
  tasks: 'M10 6.5h10M10 12h10M10 17.5h10M4 6.5l1.3 1.3L7.8 5.3M4 12l1.3 1.3 2.5-2.5M4 17.5l1.3 1.3 2.5-2.5',
  book: 'M5 4.5h11.5a2 2 0 0 1 2 2V20H7a2 2 0 0 1-2-2zM5 18a2 2 0 0 1 2-2h11.5M9 8.5h6',
  study: 'M2.5 9.5 12 5l9.5 4.5L12 14zM6.5 11.5v4.5c3 2.2 8 2.2 11 0v-4.5M21.5 9.5v5',
  life: 'M4 11 12 4.5l8 6.5M6 9.5V20h12V9.5M10 20v-5h4v5',
  travel: 'M12 21s-6.5-5.6-6.5-11.2a6.5 6.5 0 0 1 13 0C18.5 15.4 12 21 12 21zM12 7.3a2.5 2.5 0 1 0 0 5 2.5 2.5 0 1 0 0-5z',
  gear: 'M12 8.8a3.2 3.2 0 1 0 0 6.4 3.2 3.2 0 1 0 0-6.4zM12 2.8v2.4M12 18.8v2.4M2.8 12h2.4M18.8 12h2.4M5.5 5.5l1.7 1.7M16.8 16.8l1.7 1.7M5.5 18.5l1.7-1.7M16.8 7.2l1.7-1.7',
  plus: 'M12 5v14M5 12h14',
  minus: 'M5 12h14',
  eye: 'M2.8 12S6.2 5.8 12 5.8 21.2 12 21.2 12 17.8 18.2 12 18.2 2.8 12 2.8 12zM12 9.2a2.8 2.8 0 1 0 0 5.6 2.8 2.8 0 1 0 0-5.6z',
  eyeoff: 'M4 4l16 16M9.6 6.2A9 9 0 0 1 12 5.8c5.8 0 9.2 6.2 9.2 6.2a15 15 0 0 1-2.7 3.4M6.3 7.6A15 15 0 0 0 2.8 12s3.4 6.2 9.2 6.2c1.5 0 2.9-.4 4.1-1',
  send: 'M12 19V5.5M5.5 11.5 12 5l6.5 6.5',
  stop: 'M7.5 7.5h9v9h-9z',
  clip: 'M20 11.5 12.2 19.3a4.6 4.6 0 0 1-6.5-6.5L13.9 4.6a3.1 3.1 0 0 1 4.4 4.4l-8.2 8.2a1.6 1.6 0 0 1-2.3-2.3l7.5-7.5',
  slash: 'M4.5 4.5h15v15h-15zM14 8l-4 8',
  shield: 'M12 3.2 19.5 6v5.6c0 4.6-3.2 7.8-7.5 9.2-4.3-1.4-7.5-4.6-7.5-9.2V6z',
  clock: 'M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 1 0 0-17zM12 7.5V12l3 2',
  chevron: 'M6.5 9.5 12 15l5.5-5.5',
  right: 'M9.5 6.5 15 12l-5.5 5.5',
  check: 'M5 12.5l4.5 4.5L19 7.5',
  x: 'M6.5 6.5l11 11M17.5 6.5l-11 11',
  undo: 'M9 14.5 4.5 10 9 5.5M4.5 10H15a5 5 0 0 1 0 10h-3',
  down: 'M12 5v14M5.5 12.5 12 19l6.5-6.5',
  refresh: 'M19.5 12a7.5 7.5 0 1 1-2.2-5.3M19.5 4.5v4.5H15',
  tool: 'M14.5 6.5a3.5 3.5 0 0 0 4.4 4.4l-7.6 7.6a2 2 0 0 1-2.8-2.8l7.6-7.6a3.5 3.5 0 0 0-1.6-1.6zM5 5l3 3',
  bell: 'M6.5 16.5V11a5.5 5.5 0 0 1 11 0v5.5l1.5 1.5H5zM10 20.5h4',
  sun: 'M12 8a4 4 0 1 0 0 8 4 4 0 1 0 0-8zM12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4',
  phone: 'M8 3.5h8a1 1 0 0 1 1 1v15a1 1 0 0 1-1 1H8a1 1 0 0 1-1-1v-15a1 1 0 0 1 1-1zM11 17.5h2',
  target: 'M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 1 0 0-17zM12 8a4 4 0 1 0 0 8 4 4 0 1 0 0-8zM12 11.3a.7.7 0 1 0 0 1.4.7.7 0 1 0 0-1.4z',
  play: 'M8 5.5v13l10-6.5z',
  pause: 'M9 6v12M15 6v12',
  memory: 'M12 4.5a5.5 5.5 0 0 0-3.3 9.9c.6.5.8 1.1.8 1.8v.8h5v-.8c0-.7.3-1.3.8-1.8A5.5 5.5 0 0 0 12 4.5zM9.5 19.5h5M10.5 21.5h3',
  scale: 'M12 4v16M8 20h8M5 7h14M5 7l-2.8 6.5a2.9 2.9 0 0 0 5.6 0zM19 7l-2.8 6.5a2.9 2.9 0 0 0 5.6 0z',
  person: 'M12 12a4.2 4.2 0 1 0 0-8.4 4.2 4.2 0 1 0 0 8.4zM4.5 20.5c0-3.6 3.3-5.8 7.5-5.8s7.5 2.2 7.5 5.8',
  trace: 'M4 6h9M8 12h7M13 18h7',
  news: 'M5 4.5h11a1.5 1.5 0 0 1 1.5 1.5v13.5H6.5A2.5 2.5 0 0 1 4 17V5.5a1 1 0 0 1 1-1zM17.5 9H19a1.5 1.5 0 0 1 1.5 1.5v7a2 2 0 0 1-2 2h-1M7.5 8.5h6.5M7.5 12h6.5M7.5 15.5h4',
  heart: 'M12 20S4 15.2 4 9.3A4.3 4.3 0 0 1 12 7a4.3 4.3 0 0 1 8 2.3C20 15.2 12 20 12 20z',
  more: 'M5.5 12h.01M12 12h.01M18.5 12h.01',
  sliders: 'M4 8h9M17.5 8H20M4 16h2.5M11 16h9M15.2 5.8a2.2 2.2 0 1 0 0 4.4 2.2 2.2 0 1 0 0-4.4zM8.8 13.8a2.2 2.2 0 1 0 0 4.4 2.2 2.2 0 1 0 0-4.4z',
  star: 'M12 3.6l2.6 5.2 5.8.9-4.2 4.1 1 5.7-5.2-2.7-5.2 2.7 1-5.7-4.2-4.1 5.8-.9z',
  flame: 'M12 3c.6 3.2-1 4.7-2.5 6.3C8 11 6.5 12.6 6.5 15a5.5 5.5 0 0 0 11 0c0-2.6-1.3-4.3-2.5-5.5-.3 1.3-.9 2-1.9 2.5C13.5 9 13.3 5.5 12 3z',
  external: 'M13.5 4.5h6v6M19.5 4.5l-8.5 8.5M18 14v4.5a1 1 0 0 1-1 1H5.5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1H10',
  chip: 'M7 7h10v10H7zM10 10h4v4h-4zM9.5 7V4M14.5 7V4M9.5 20v-3M14.5 20v-3M7 9.5H4M7 14.5H4M20 9.5h-3M20 14.5h-3',
  box: 'M12 3.5l8 4.3v8.4l-8 4.3-8-4.3V7.8zM4 7.8l8 4.4 8-4.4M12 12.2v8.3',
  building: 'M5 20V5a1 1 0 0 1 1-1h7a1 1 0 0 1 1 1v15M14 10h4a1 1 0 0 1 1 1v9M3 20h18M8 8h3M8 12h3M8 16h3M16.5 14h.01M16.5 17h.01',
  quote: 'M10 7H6a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h3.5c0 2-1 3.2-3 4M19 7h-4a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h3.5c0 2-1 3.2-3 4',
  mic: 'M12 3.5a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0v-5a3 3 0 0 0-3-3zM6 11.5a6 6 0 0 0 12 0M12 17.5v3M9 20.5h6',
  doc: 'M7 3.5h7l4 4V20a.5.5 0 0 1-.5.5h-10.5A.5.5 0 0 1 6.5 20V4a.5.5 0 0 1 .5-.5zM14 3.5v4h4M9.5 12h5M9.5 15.5h5',
  rss: 'M5 11.5a7.5 7.5 0 0 1 7.5 7.5M5 5.5A13.5 13.5 0 0 1 18.5 19M6 17a1.2 1.2 0 1 0 0 2.4 1.2 1.2 0 1 0 0-2.4z',
  tag: 'M3.5 12.2V4.5a1 1 0 0 1 1-1h7.7l8.3 8.3a1.4 1.4 0 0 1 0 2l-6.2 6.2a1.4 1.4 0 0 1-2 0zM8 7.2a1 1 0 1 0 0 2 1 1 0 1 0 0-2z',
};

export function icon(name, size = 18) {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', size);
  svg.setAttribute('height', size);
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.7');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  svg.classList.add('icon');
  const p = document.createElementNS(ns, 'path');
  p.setAttribute('d', PATHS[name] || PATHS.tool);
  svg.append(p);
  return svg;
}

// ---------- 时间：一律按用户时区（网关在状态里给出，D50：本机时区和用户生活的时区不同）----------
let zone;
export function setZone(tz) { zone = tz || undefined; }

function parts(ts) {
  const f = new Intl.DateTimeFormat('zh-CN', { timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const o = Object.fromEntries(f.formatToParts(new Date(ts * 1000)).map((p) => [p.type, p.value]));
  return o;
}

export function dayKey(ts) { const p = parts(ts); return `${p.year}-${p.month}-${p.day}`; }

export function when(ts) {
  const p = parts(ts);
  const now = Date.now() / 1000;
  const time = `${p.hour}:${p.minute}`;
  if (dayKey(ts) === dayKey(now)) return `今天 ${time}`;
  if (dayKey(ts) === dayKey(now - 86400)) return `昨天 ${time}`;
  if (p.year === parts(now).year) return `${+p.month}月${+p.day}日 ${time}`;
  return `${p.year}-${p.month}-${p.day} ${time}`;
}

export function shortTime(ts) { const p = parts(ts); return `${p.hour}:${p.minute}`; }
