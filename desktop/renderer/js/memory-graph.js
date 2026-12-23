// 记忆轨道图（D78，参考 DeepTutor 的 Memory graph，画法自己写）：把四层记忆画成四条环带，环带之间、扇区之间都留空。
// 悬停看内容，点一下锁住、在另一侧列出它的依据和由它得来的结论。连线都是库里真实记着的依据。
// 只读：要改写、停用、忘掉，点“在列表里处理”去原来的列表。记忆文本一律 textContent 或画布 fillText。
import { h, icon, when } from './dom.js';
import { DOT, HUB, ORDER, RINGS, layoutOrbit, nearest, related, trim } from './orbit-layout.js';

const ABOUT = { core: '每次都带，学习和生活画像看情况', reflection: '它从事实和经历里推断出来的', fact: '从你的原话里记下的', episode: '一段对话里发生了什么' };
const FLY = 760;
// 两个 #rrggbb 按比例混：share 是前一个占多少
const mix = (a, b, share) => `#${[1, 3, 5].map((i) => Math.round(parseInt(a.slice(i, i + 2), 16) * share + parseInt(b.slice(i, i + 2), 16) * (1 - share)).toString(16).padStart(2, '0')).join('')}`;
let off = null;                       // 上一张图的收尾（换标签页、重画时调用）

export function closeGraph() { off?.(); off = null; }

export function renderGraph(root, data, { query = '', onOpen }) {
  closeGraph();
  const nodes = data.nodes.map((n) => ({ ...n }));
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const names = Object.fromEntries(data.layers.map((l) => [l.id, l.name]));
  const { pos, blocks, sides, gaps } = layoutOrbit(nodes);
  for (const n of nodes) Object.assign(n, pos.get(n.id));
  const shown = new Set(ORDER);
  const q = query.trim().toLowerCase();
  const hit = (n) => n.text.toLowerCase().includes(q);
  const view = { k: 1, x: 0, y: 0 };
  let hover = null; let locked = null; let near = null; let frame = 0; let from = 0; let pen = {};
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;

  const canvas = h('canvas', { tabindex: 0, role: 'img',
    'aria-label': `记忆轨道图：${data.layers.map((l) => `${l.name} ${l.count} 条`).join('，')}。方向键逐条查看，回车锁定；完整文字在旁边的列表标签里。` });
  const g = canvas.getContext('2d');
  const tip = h('div', { class: 'orbit-tip', hidden: true });
  const panel = h('aside', { class: 'orbit-panel', hidden: true });
  const layers = h('ul', { class: 'orbit-layers' });
  const scale = h('span', { class: 'scale' });
  const zoom = h('div', { class: 'orbit-zoom' },
    h('button', { class: 'icon-btn', title: '放大', onclick: () => zoomAt(1.3) }, icon('plus', 16)),
    h('button', { class: 'icon-btn', title: '缩小', onclick: () => zoomAt(1 / 1.3) }, icon('minus', 16)),
    h('button', { class: 'icon-btn', title: '回到全貌', onclick: () => { Object.assign(view, { k: 1, x: 0, y: 0 }); paint(); } }, icon('target', 16)), scale);
  const note = h('div', { class: 'orbit-note' },
    h('div', { class: 'key' }, sides.map((x) => h('span', {}, h('i', { class: x.space }), data.spaces[x.space], h('b', { text: x.count })))),
    h('p', { text: '指着一个点看内容；点一下锁定，顺着连线往里看结论、往外看依据。' }));
  const box = h('div', { class: 'orbit' }, canvas, note, h('div', { class: 'orbit-side' }, zoom, layers), panel, tip);
  root.replaceChildren(box);

  function drawLayers() {
    layers.replaceChildren(...data.layers.map((l) => {
      const on = shown.has(l.id);
      const b = h('button', { type: 'button', class: on ? '' : 'off', 'aria-pressed': String(on), title: `${ABOUT[l.id]}。点一下${on ? '隐藏' : '显示'}这一层`,
        onclick: () => { if (on) shown.delete(l.id); else shown.add(l.id); drawLayers(); paint(); } },
      h('i', { class: 'ring' }), h('span', { class: 'name', text: l.name }), h('span', { class: 'n', text: l.count }), icon(on ? 'eye' : 'eyeoff', 15));
      b.firstChild.style.setProperty('--d', 4 - ORDER.indexOf(l.id));
      return h('li', {}, b);
    }));
  }

  // ---------- 画 ----------
  function colors() {
    const cs = getComputedStyle(document.body);
    const v = (name) => cs.getPropertyValue(name).trim();
    pen = { study: v('--study'), life: v('--life'), global: v('--text'), text: v('--text'), muted: v('--muted'), bg: v('--bg'), font: cs.fontFamily,
      band: { study: mix(v('--study-soft'), v('--bg'), 0.62), life: mix(v('--life-soft'), v('--bg'), 0.62), global: mix(v('--side'), v('--bg'), 0.85) } };
  }

  const W = () => box.clientWidth;
  const H = () => box.clientHeight;
  // 图层表平时在右上角；窗口窄了会压住图，就横排到最底下，圆往上收
  const narrow = () => W() < H() + 320;
  const foot = () => (narrow() ? 42 : 0);
  const base = () => Math.max(0.1, Math.min(H() - 76 - foot(), W() - 150) / 2 / RINGS.episode[1]);
  const centre = () => [W() / 2 + view.x, (H() - foot()) / 2 + view.y];

  function paint() { if (!frame) frame = requestAnimationFrame(draw); }

  function draw(now) {
    frame = 0;
    if (!from) from = now;
    const t = still ? 1 : Math.min(1, (now - from) / FLY);
    const dpr = Math.min(devicePixelRatio || 1, 2);
    const w = W(); const ht = H();
    if (!w || !ht) return;
    box.classList.toggle('narrow', narrow());
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(ht * dpr)) {
      canvas.width = Math.round(w * dpr); canvas.height = Math.round(ht * dpr);
    }
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, ht);
    const s = base() * view.k;
    const [cx, cy] = centre();

    // 环带：每块一片很淡的底色，圆角。底色先和背景调好、不用透明度：填充和描边叠在一起才不会出深边
    scale.textContent = `${Math.round(view.k * 100)}%`;
    g.globalAlpha = t;
    for (const b of blocks) {
      if (!shown.has(b.layer)) continue;
      g.fillStyle = g.strokeStyle = b.layer === 'core' ? pen.band.study : pen.band[b.key];
      band(b, cx, cy, s);
    }
    if (shown.has('core')) { g.fillStyle = pen.band.study; g.beginPath(); g.arc(cx, cy, HUB * s, 0, Math.PI * 2); g.fill(); }

    // 点从圆心飞到各自的轨道上，里圈先到
    for (const n of nodes) {
      const lag = ORDER.indexOf(n.layer) * 0.12;
      const u = Math.min(1, Math.max(0, (t - lag) / (1 - 0.36)));
      const e = 1 - (1 - u) ** 3;
      const turn = (1 - e) * -0.9;
      const c = Math.cos(turn) * e; const d = Math.sin(turn) * e;
      n.sx = cx + (n.x * c - n.y * d) * s; n.sy = cy + (n.x * d + n.y * c) * s;
      n.in = e;
    }
    const lit = (n) => (near ? near.has(n.id) : !q || hit(n));
    const active = locked || hover;

    for (const strong of [false, true]) {
      g.beginPath();
      for (const [a, b] of data.links) {
        const p = byId.get(a); const r = byId.get(b);
        if (!p || !r || !shown.has(p.layer) || !shown.has(r.layer)) continue;
        if (Boolean(near && near.has(a) && near.has(b)) !== strong) continue;
        // 控制点往圆心拉：线顺着往里收，不会糊成一团网
        const mx = (p.sx + r.sx) / 2; const my = (p.sy + r.sy) / 2;
        g.moveTo(p.sx, p.sy);
        g.quadraticCurveTo(mx + (cx - mx) * 0.28, my + (cy - my) * 0.28, r.sx, r.sy);
      }
      g.globalAlpha = (strong ? 0.75 : near ? 0.05 : 0.13) * t;
      g.lineWidth = strong ? 1.4 : 0.8;
      g.strokeStyle = strong && active ? pen[active.space] : pen.muted;
      g.stroke();
    }

    for (const n of nodes) {
      if (!shown.has(n.layer)) continue;
      const on = lit(n);
      n.rad = Math.min(DOT[n.layer] * Math.min(2, Math.max(1, view.k ** 0.6)), Math.max(1.6, gaps[n.layer] * s * 0.36)) * (n === active ? 1.5 : 1);
      const kin = near && !on && active && n.talk !== null && n.talk !== undefined && n.talk === active.talk;   // 同一次对话里的
      g.globalAlpha = (on ? 1 : kin ? 0.6 : 0.16) * n.in;
      g.fillStyle = pen[n.space] || pen.global;
      g.beginPath(); g.arc(n.sx, n.sy, n.rad, 0, Math.PI * 2); g.fill();
      if (n === active) {
        g.globalAlpha = 1; g.strokeStyle = pen[n.space]; g.lineWidth = 1.5;
        g.beginPath(); g.arc(n.sx, n.sy, n.rad + 4, 0, Math.PI * 2); g.stroke();
      }
    }

    // 每块外沿的空隙里顺着弧线写“归纳 85”，不压点；最外圈写学习 / 生活 / 通用。放不下就不写
    g.globalAlpha = t;
    const inner = Math.min(12.5, (RINGS.reflection[0] - RINGS.core[1]) * s * 0.66);
    for (const b of blocks) {
      if (!shown.has(b.layer) || !b.count || b.layer === 'episode' || inner < 8) continue;
      arcText(`${b.layer === 'core' ? b.key : names[b.layer]} ${b.count}`, b, cx, cy, s, inner);
    }
    if (shown.has('core') && HUB * s > 22) {
      word(names.core, cx, cy - 7, pen.text, `600 ${Math.min(13, HUB * s * 0.42)}px`);
      word(`${blocks.reduce((a, b) => a + (b.layer === 'core' ? b.count : 0), 0)} 条`, cx, cy + 9, pen.muted, '400 11.5px');
    }
    for (const b of blocks.filter((x) => x.layer === 'episode')) {
      const mid = (b.from + b.to) / 2;
      const c = Math.cos(mid); const e = Math.sin(mid);
      const x = cx + c * (RINGS.episode[1] * s + 12); const y = cy + e * (RINGS.episode[1] * s + 22);
      const align = c > 0.25 ? 'left' : c < -0.25 ? 'right' : 'center';
      word(data.spaces[b.key], x, y - 8, pen.text, '600 14px', align);
      if (shown.has('episode')) word(`${names.episode} ${b.count}`, x, y + 9, pen.muted, '400 12px', align);
    }
    g.globalAlpha = 1;
    if (t < 1) paint();
  }

  function word(text, x, y, color, font, align = 'center') {
    g.font = `${font} ${pen.font}`; g.textAlign = align; g.textBaseline = 'middle';
    g.fillStyle = color; g.fillText(text, x, y);
  }

  // 一块环带：四个角收进去 round，再用同色圆头描边补回来，就是圆角
  function band(b, cx, cy, s) {
    const round = Math.min(9, 24 * s);
    const [r0, r1] = RINGS[b.layer].map((x) => x * s);
    const whole = b.to - b.from > Math.PI * 2 - 1e-6;
    const edge = (r) => { const [p, q] = trim(b, b.layer, r / s); return whole ? [p, q] : [p + round / r, q - round / r]; };
    const [o0, o1] = edge(r1 - round); const [i0, i1] = edge(r0 + round);
    g.beginPath();
    g.arc(cx, cy, r1 - round, o0, o1);
    if (whole) g.moveTo(cx + Math.cos(i1) * (r0 + round), cy + Math.sin(i1) * (r0 + round));
    g.arc(cx, cy, r0 + round, i1, i0, true);
    g.closePath();
    g.fill();
    g.lineWidth = round * 2; g.lineJoin = 'round'; g.stroke();
  }

  // 沿弧线写字，落在这条环带和外面一条之间的空隙正中；下半圈反过来写，字头不朝下
  function arcText(text, b, cx, cy, s, size) {
    const next = RINGS[ORDER[ORDER.indexOf(b.layer) + 1]][0];
    const r = ((RINGS[b.layer][1] + next) / 2) * s;
    const mid = (b.from + b.to) / 2;
    const dir = Math.sin(mid) > 0.05 ? -1 : 1;
    g.font = `400 ${size}px ${pen.font}`; g.textAlign = 'center'; g.textBaseline = 'middle'; g.fillStyle = pen.muted;
    g.lineWidth = 4; g.lineJoin = 'round'; g.strokeStyle = pen.bg;
    const wide = [...text].map((ch) => g.measureText(ch).width + 0.4);
    const total = wide.reduce((a, x) => a + x, 0);
    if (total > (b.to - b.from) * r - 12) return;
    const put = (paintChar) => {
      let a = mid - (dir * total) / 2 / r;
      [...text].forEach((ch, i) => {
        a += (dir * wide[i]) / 2 / r;
        g.save(); g.translate(cx + Math.cos(a) * r, cy + Math.sin(a) * r); g.rotate(a + (dir * Math.PI) / 2); paintChar(ch); g.restore();
        a += (dir * wide[i]) / 2 / r;
      });
    };
    put((ch) => g.strokeText(ch, 0, 0));          // 先整串描底再写字，免得后一个字的描边盖住前一个
    put((ch) => g.fillText(ch, 0, 0));
  }

  // ---------- 交互 ----------
  const focusOn = () => { const n = locked || hover; near = n ? related(n.id, data.links) : null; paint(); };

  function showTip(n) {
    tip.hidden = !n || Boolean(locked && n === locked);
    if (tip.hidden) return;
    tip.replaceChildren(n.text.length > 90 ? `${n.text.slice(0, 90)}…` : n.text, h('small', { text: `${names[n.layer]}，${data.spaces[n.space]}` }));
    const left = n.sx + 14 + tip.offsetWidth > W() ? n.sx - 14 - tip.offsetWidth : n.sx + 14;
    tip.style.left = `${Math.max(4, left)}px`;
    tip.style.top = `${Math.max(4, Math.min(H() - tip.offsetHeight - 4, n.sy - tip.offsetHeight / 2))}px`;
  }

  function lock(n) {
    locked = n; hover = null;
    showTip(null);
    panel.hidden = !n; note.hidden = Boolean(n);
    if (n) {
      panel.replaceChildren(...detail(n));
      // 卡片放在相关记忆少的那一侧，别盖住刚点亮的那几条
      const kin = [...related(n.id, data.links)].map((i) => byId.get(i)).filter(Boolean);
      panel.classList.toggle('right', kin.reduce((a, m) => a + m.x, 0) < 0);
    }
    panel.scrollTop = 0;
    focusOn();
  }

  function detail(n) {
    const list = (title, ids) => {
      const items = [...new Set(ids)].map((i) => byId.get(i)).filter(Boolean);
      return items.length ? [h('h4', { text: `${title} ${items.length} 条` }), h('ul', {}, items.map((m) => h('li', {},
        h('button', { type: 'button', title: names[m.layer], onclick: () => lock(m) }, h('i', { class: m.space }), h('span', { text: m.text })))))] : [];
    };
    const made = list('依据', data.links.filter((l) => l[0] === n.id).map((l) => l[1]));
    const used = list('由它得出', data.links.filter((l) => l[1] === n.id).map((l) => l[0]));
    const why = n.layer === 'core' && !made.length ? '这一条是对话里或你亲手写进画像的，没有单独记依据。' : null;
    return [
      h('header', {}, h('span', { text: `${n.group || names[n.layer]}，${data.spaces[n.space]}` }), h('span', { text: when(n.ts) }),
        h('button', { class: 'icon-btn small', title: '关闭', onclick: () => lock(null) }, icon('x', 14))),
      h('p', { class: 'full', text: n.text }),
      n.used ? h('p', { class: 'muted small', text: `被参考过 ${n.used} 次` }) : null,
      why ? h('p', { class: 'muted small', text: why }) : null,
      ...made, ...used,
      h('div', { class: 'btn-row', style: { marginTop: '12px' } },
        h('button', { class: 'btn small', text: n.layer === 'core' ? '看完整画像' : '在列表里处理', onclick: () => onOpen(n) })),
    ].filter(Boolean);
  }

  function zoomAt(f, x = W() / 2, y = H() / 2) {
    const k = Math.min(6, Math.max(0.6, view.k * f));
    const [cx, cy] = centre();
    const r = k / view.k;
    view.x += (x - cx) * (1 - r); view.y += (y - cy) * (1 - r); view.k = k;
    showTip(null); paint();
  }

  const at = (e) => { const r = canvas.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
  const pick = (e) => nearest(nodes.filter((n) => shown.has(n.layer)), ...at(e), 13);
  let drag = null;
  canvas.addEventListener('pointerdown', (e) => { drag = { x: e.clientX, y: e.clientY, vx: view.x, vy: view.y, moved: false }; canvas.setPointerCapture(e.pointerId); });
  canvas.addEventListener('pointermove', (e) => {
    if (drag) {
      const dx = e.clientX - drag.x; const dy = e.clientY - drag.y;
      if (!drag.moved && Math.hypot(dx, dy) < 4) return;
      drag.moved = true; canvas.classList.add('dragging'); showTip(null);
      view.x = drag.vx + dx; view.y = drag.vy + dy; paint();
      return;
    }
    const n = pick(e);
    canvas.classList.toggle('on-node', Boolean(n));
    if (n !== hover) { hover = n; if (!locked) focusOn(); }
    showTip(n);
  });
  canvas.addEventListener('pointerup', (e) => {
    const click = drag && !drag.moved;
    drag = null; canvas.classList.remove('dragging');
    if (!click) return;
    const n = pick(e);
    lock(n === locked ? null : n);
  });
  canvas.addEventListener('pointercancel', () => { drag = null; canvas.classList.remove('dragging'); });
  canvas.addEventListener('pointerleave', () => { if (drag) return; hover = null; showTip(null); if (!locked) focusOn(); });
  canvas.addEventListener('wheel', (e) => { e.preventDefault(); zoomAt(Math.exp(-e.deltaY * 0.0012), ...at(e)); }, { passive: false });
  canvas.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { lock(null); return; }
    if (e.key === 'Enter' && hover) { lock(hover); return; }
    const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
    const ring = { ArrowUp: 1, ArrowDown: -1 }[e.key];
    if (!step && !ring) return;
    e.preventDefault();
    const on = ORDER.filter((l) => shown.has(l) && nodes.some((n) => n.layer === l));
    if (!on.length) return;
    const now = hover || locked;
    let layer = now?.layer || on[0];
    if (ring) layer = on[Math.min(on.length - 1, Math.max(0, on.indexOf(layer) + ring))];
    const mine = nodes.filter((n) => n.layer === layer);
    const i = ring || !now ? 0 : (mine.indexOf(now) + step + mine.length) % mine.length;
    if (locked) lock(null);
    hover = mine[i]; focusOn(); showTip(hover);
  });

  const recolor = () => { colors(); paint(); };
  const resize = new ResizeObserver(() => { showTip(null); paint(); });
  resize.observe(box);
  const dark = matchMedia('(prefers-color-scheme: dark)');
  dark.addEventListener('change', recolor);
  off = () => { resize.disconnect(); dark.removeEventListener('change', recolor); if (frame) cancelAnimationFrame(frame); };

  colors(); drawLayers(); paint();
}
