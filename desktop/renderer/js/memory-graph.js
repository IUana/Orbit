// 记忆轨道图（D78，参考 DeepTutor 的 Memory graph，画法自己写）：把四层记忆画成围着你转的四圈。
// 悬停看内容，点一下锁住、右下角列出它的依据和由它得来的结论。连线都是库里真实记着的依据。
// 只读：要改写、停用、忘掉，点“在列表里处理”去原来的列表。记忆文本一律 textContent 或画布 fillText。
import { h, icon, when } from './dom.js';
import { DOT, ORDER, RINGS, layoutOrbit, nearest, related } from './orbit-layout.js';

const ABOUT = { core: '每次对话都带着', reflection: '它从事实和经历里推断出来的', fact: '从你的原话里记下的', episode: '一段对话里发生了什么' };
const FLY = 760;
let off = null;                       // 上一张图的收尾（换标签页、重画时调用）

export function closeGraph() { off?.(); off = null; }

export function renderGraph(root, data, { query = '', onOpen }) {
  closeGraph();
  const nodes = data.nodes.map((n) => ({ ...n }));
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const names = Object.fromEntries(data.layers.map((l) => [l.id, l.name]));
  const { pos, sectors, gap } = layoutOrbit(nodes);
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
  const zoom = h('div', { class: 'orbit-zoom' },
    h('button', { class: 'icon-btn', title: '放大', onclick: () => zoomAt(1.3) }, icon('plus', 16)),
    h('button', { class: 'icon-btn', title: '缩小', onclick: () => zoomAt(1 / 1.3) }, icon('minus', 16)),
    h('button', { class: 'icon-btn', title: '回到全貌', onclick: () => { Object.assign(view, { k: 1, x: 0, y: 0 }); paint(); } }, icon('target', 16)));
  const box = h('div', { class: 'orbit' }, canvas, layers, zoom, panel, tip);
  root.replaceChildren(box);

  function drawLayers() {
    layers.replaceChildren(...data.layers.map((l) => {
      const on = shown.has(l.id);
      const b = h('button', { type: 'button', class: on ? '' : 'off', 'aria-pressed': String(on), title: on ? '点一下隐藏这一层' : '点一下显示这一层',
        onclick: () => { if (on) shown.delete(l.id); else shown.add(l.id); drawLayers(); paint(); } },
      h('i', { class: 'ring' }), h('span', { class: 'name', text: l.name }), h('span', { class: 'n', text: l.count }), icon(on ? 'eye' : 'eyeoff', 15),
      h('small', { text: ABOUT[l.id] }));
      b.firstChild.style.setProperty('--d', 4 - ORDER.indexOf(l.id));
      return h('li', {}, b);
    }));
  }

  // ---------- 画 ----------
  function colors() {
    const cs = getComputedStyle(document.body);
    const v = (name) => cs.getPropertyValue(name).trim();
    pen = { study: v('--study'), life: v('--life'), global: v('--text'), text: v('--text'), muted: v('--muted'), hair: v('--hair'),
      bg: v('--bg'), glow: v('--accent-soft'), font: cs.fontFamily };
  }

  const W = () => box.clientWidth;
  const H = () => box.clientHeight;
  // 图层表平时在左下角（圆心往右让一点）；窗口窄了会压住图，就横排到最底下，圆往上收
  const narrow = () => W() < H() + 320;
  const foot = () => (narrow() ? 42 : 0);
  const base = () => Math.max(0.1, Math.min(H() - 58 - foot(), W() - 60) / 2 / 1010);
  const centre = () => [W() / 2 + (narrow() ? 0 : 40) + view.x, (H() - foot()) / 2 + 8 + view.y];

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

    // 轨道：每圈中线一条细线，圆心一片淡光
    const glow = g.createRadialGradient(cx, cy, 0, cx, cy, RINGS.fact[0] * s);
    glow.addColorStop(0, pen.glow); glow.addColorStop(1, `${pen.glow}00`);       // 不能写 transparent：那是透明的黑，中间会发灰
    g.fillStyle = glow;
    g.fillRect(cx - 460 * s, cy - 460 * s, 920 * s, 920 * s);
    g.lineWidth = 1; g.strokeStyle = pen.hair;
    for (const layer of ORDER) {
      if (!shown.has(layer)) continue;
      g.globalAlpha = 0.6;
      g.beginPath(); g.arc(cx, cy, RINGS[layer][1] * s + 8, 0, Math.PI * 2); g.stroke();
    }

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
      g.globalAlpha = (strong ? 0.75 : near ? 0.05 : 0.16) * t;
      g.lineWidth = strong ? 1.4 : 0.8;
      g.strokeStyle = strong && active ? pen[active.space] : pen.muted;
      g.stroke();
    }

    const most = Math.max(1.6, gap * s * 0.36);
    for (const n of nodes) {
      if (!shown.has(n.layer)) continue;
      const on = lit(n);
      n.rad = Math.min(DOT[n.layer] * Math.min(2, Math.max(1, view.k ** 0.6)), most) * (n === active ? 1.5 : 1);
      const kin = near && !on && active && n.talk !== null && n.talk !== undefined && n.talk === active.talk;   // 同一次对话里的
      g.globalAlpha = (on ? 1 : kin ? 0.6 : 0.16) * n.in;
      g.fillStyle = pen[n.space] || pen.global;
      g.beginPath(); g.arc(n.sx, n.sy, n.rad, 0, Math.PI * 2); g.fill();
      if (n === active) {
        g.globalAlpha = 1; g.strokeStyle = pen[n.space]; g.lineWidth = 1.5;
        g.beginPath(); g.arc(n.sx, n.sy, n.rad + 4, 0, Math.PI * 2); g.stroke();
      }
    }

    // 圈名写在每圈外沿的正上方（扇区之间的空当里），空间名写在最外面
    const word = (text, x, y, color, font, align = 'center') => {
      g.font = `${font} ${pen.font}`; g.textAlign = align; g.textBaseline = 'middle';
      g.lineWidth = 5; g.lineJoin = 'round'; g.strokeStyle = pen.bg; g.strokeText(text, x, y);
      g.fillStyle = color; g.fillText(text, x, y);
    };
    g.globalAlpha = t;
    for (const l of data.layers) if (shown.has(l.id)) word(l.name, cx, cy - RINGS[l.id][1] * s - 9, pen.text, '600 12px');
    for (const sec of sectors) {
      const mid = (sec.from + sec.to) / 2;
      const c = Math.cos(mid);
      const x = cx + c * (1010 * s + 8); const y = cy + Math.sin(mid) * (1010 * s + 8);
      const align = c > 0.25 ? 'left' : c < -0.25 ? 'right' : 'center';
      word(`${data.spaces[sec.space]} ${sec.count}`, x, y, pen.text, '600 14px', align);
    }
    g.globalAlpha = 1;
    if (t < 1) paint();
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
    panel.hidden = !n;
    if (n) panel.replaceChildren(...detail(n));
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
    const note = n.layer === 'core' && !made.length ? '这一条是对话里或你亲手写进画像的，没有单独记依据。' : null;
    return [
      h('header', {}, h('span', { text: `${n.group || names[n.layer]}，${data.spaces[n.space]}` }), h('span', { text: when(n.ts) }),
        h('button', { class: 'icon-btn small', title: '关闭', onclick: () => lock(null) }, icon('x', 14))),
      h('p', { class: 'full', text: n.text }),
      n.used ? h('p', { class: 'muted small', text: `被参考过 ${n.used} 次` }) : null,
      note ? h('p', { class: 'muted small', text: note }) : null,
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
  const themed = new MutationObserver(recolor);        // 换空间时光晕跟着换色
  themed.observe(document.body, { attributes: true, attributeFilter: ['data-space'] });
  off = () => { resize.disconnect(); themed.disconnect(); dark.removeEventListener('change', recolor); if (frame) cancelAnimationFrame(frame); };

  colors(); drawLayers(); paint();
}
