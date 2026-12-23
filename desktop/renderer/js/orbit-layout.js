// 记忆轨道图的几何（D78）：纯函数，test/orbit.test.mjs 直接测。
// 四条环带 = 四层记忆，越靠里越精炼，环带之间留一样宽的空（里面写这一块有多少条）；扇区 = 学习 / 生活 / 通用，
// 最里面一环按画像的各部分分。同一扇区里顺时针由旧到新。坐标以圆心为原点，最外圈半径不到 1000。

export const HUB = 82;                                                      // 圆心写字的小圆
export const RINGS = { core: [122, 236], reflection: [292, 444], fact: [500, 692], episode: [748, 984] };
export const ORDER = ['core', 'reflection', 'fact', 'episode'];
export const DOT = { core: 6.4, reflection: 5, fact: 4, episode: 3 };       // 屏幕像素：越精炼越大
const TOP = -Math.PI / 2;
const SEAM = { core: 13 };             // 扇区边上让出的宽度（两边各一份）；按距离算，里外一样宽
const INSET = 14;                    // 点离环带边缘的距离
const MIN_SHARE = 0.2;               // 记忆再少的一边也看得见

// 各边占多大一块：按条数分，太少的抬到下限
export function sectors(counts, order = ['life', 'global', 'study'], least = MIN_SHARE) {
  const live = order.filter((s) => counts[s] > 0);
  if (!live.length) return [];
  const total = live.reduce((a, s) => a + counts[s], 0);
  const floor = Math.min(least, 1 / live.length);
  const small = live.filter((s) => counts[s] / total < floor);
  const rest = live.filter((s) => !small.includes(s)).reduce((a, s) => a + counts[s], 0);
  let at = TOP;
  return live.map((s) => {
    const share = small.includes(s) ? floor : (counts[s] / rest) * (1 - floor * small.length);
    const out = { space: s, from: at, to: at + share * Math.PI * 2, count: counts[s] };
    at = out.to;
    return out;
  });
}

// 半径 r 处，扇区实际占的角度（扣掉两边的空）；整圈只有一个扇区就不留缝
export function trim(sec, layer, r) {
  if (sec.to - sec.from > Math.PI * 2 - 1e-6) return [sec.from, sec.to];
  const pad = Math.min((SEAM[layer] || 24) / r, (sec.to - sec.from) / 3);
  return [sec.from + pad, sec.to - pad];
}

// 稳定的小抖动：同一条记忆每次都落在同一个地方
export function jitter(id, salt = 0) {
  let x = 2166136261 ^ salt;
  for (let i = 0; i < id.length; i++) x = Math.imul(x ^ id.charCodeAt(i), 16777619);
  x ^= x >>> 15; x = Math.imul(x, 2246822519); x ^= x >>> 13;
  return ((x >>> 0) / 4294967296) * 2 - 1;
}

// 在一段圆环里放 n 个点：排成几行，行距和点距差不多；返回按角度排好的 [{a, r, da, dr}]
function slots(n, sec, layer) {
  const r0 = RINGS[layer][0] + INSET; const r1 = RINGS[layer][1] - INSET;
  const [from, to] = trim(sec, layer, r0);
  const span = to - from;
  const mid = (r0 + r1) / 2;
  const rows = Math.max(1, Math.round(Math.sqrt((n * (r1 - r0)) / (span * mid))));
  const radii = Array.from({ length: rows }, (_, i) => r0 + ((i + 0.5) / rows) * (r1 - r0));
  const sum = radii.reduce((a, r) => a + r, 0);
  const per = radii.map((r) => Math.floor((n * r) / sum));
  for (let left = n - per.reduce((a, b) => a + b, 0), i = rows - 1; left > 0; left--, i = (i - 1 + rows) % rows) per[i]++;
  const out = [];
  per.forEach((k, row) => {
    for (let j = 0; j < k; j++) {
      out.push({ a: from + ((j + 0.5) / k) * span, r: radii[row], da: span / k, dr: (r1 - r0) / rows });
    }
  });
  return out.sort((p, q) => p.a - q.a || p.r - q.r);
}

// nodes: [{id, layer, space, ts, group}] → {pos: Map(id → {x, y}), blocks, sides, gaps}
// blocks：每条环带里的每一块 {layer, key, from, to, count}；sides：外圈的扇区；gaps：每一层最挤处的点距，画的时候点不能比它大
export function layoutOrbit(nodes) {
  const pos = new Map(); const gaps = {}; const blocks = [];
  const tally = (list, key) => list.reduce((o, n) => { o[key(n)] = (o[key(n)] || 0) + 1; return o; }, {});
  const side = (n) => n.space;
  const part = (n) => n.group || n.space;
  const core = nodes.filter((n) => n.layer === 'core');
  const sides = sectors(tally(nodes.filter((n) => n.layer !== 'core'), side));
  const parts = sectors(tally(core, part), [...new Set(core.map(part))], 0.12);
  for (const layer of ORDER) {
    const key = layer === 'core' ? part : side;
    for (const sec of layer === 'core' ? parts : sides) {
      const mine = nodes.filter((n) => n.layer === layer && key(n) === sec.space)
        .sort((a, b) => a.ts - b.ts || a.id.localeCompare(b.id, 'en', { numeric: true }));
      blocks.push({ layer, key: sec.space, from: sec.from, to: sec.to, count: mine.length });
      if (!mine.length) continue;
      slots(mine.length, sec, layer).forEach((p, i) => {
        const id = mine[i].id;
        const a = p.a + jitter(id) * p.da * 0.22;
        const r = p.r + jitter(id, 7) * p.dr * 0.22;
        gaps[layer] = Math.min(gaps[layer] ?? Infinity, p.da * p.r, p.dr);
        pos.set(id, { x: Math.cos(a) * r, y: Math.sin(a) * r });
      });
    }
  }
  return { pos, blocks, sides, gaps };
}

// 和一条记忆有关的全部条目：沿依据往里、往外各走到底（由它得来的、它的来源），不拐弯。
// 归纳也会引用更早的归纳，拐弯的话一条就能点亮半张图
export function related(id, links) {
  const near = new Set([id]);
  for (const [from, to] of [[0, 1], [1, 0]]) {
    let edge = [id];
    while (edge.length) {
      const next = [];
      for (const l of links) if (edge.includes(l[from]) && !near.has(l[to])) { near.add(l[to]); next.push(l[to]); }
      edge = next;
    }
  }
  return near;
}

// 离指针最近的点；太远就算没指到
export function nearest(list, x, y, reach) {
  let best = null; let d2 = reach * reach;
  for (const n of list) {
    const d = (n.sx - x) ** 2 + (n.sy - y) ** 2;
    if (d < d2) { d2 = d; best = n; }
  }
  return best;
}
