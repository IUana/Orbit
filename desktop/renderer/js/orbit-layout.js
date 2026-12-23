// 记忆轨道图的几何（D78）：纯函数，test/orbit.test.mjs 直接测。
// 四圈 = 四层记忆，越靠里越精炼；扇区 = 空间；同一扇区里顺时针由旧到新。坐标以圆心为原点，最外圈半径 1000。

export const RINGS = { core: [0, 150], reflection: [222, 372], fact: [446, 640], episode: [716, 960] };
export const ORDER = ['core', 'reflection', 'fact', 'episode'];
export const DOT = { core: 5.6, reflection: 5, fact: 4, episode: 3 };       // 屏幕像素：越精炼越大
const TOP = -Math.PI / 2;
const GAP = 0.16;                    // 扇区之间留的空（弧度）
const MIN_SHARE = 0.2;               // 记忆再少的空间也看得见

// 各空间占多大一块：按条数分，太少的抬到下限
export function sectors(counts, order = ['life', 'global', 'study']) {
  const live = order.filter((s) => counts[s] > 0);
  if (!live.length) return [];
  const total = live.reduce((a, s) => a + counts[s], 0);
  const floor = Math.min(MIN_SHARE, 1 / live.length);
  const small = live.filter((s) => counts[s] / total < floor);
  const rest = live.filter((s) => !small.includes(s)).reduce((a, s) => a + counts[s], 0);
  const free = Math.PI * 2 - GAP * live.length;
  let at = TOP + GAP / 2;
  return live.map((s) => {
    const share = small.includes(s) ? floor : (counts[s] / rest) * (1 - floor * small.length);
    const out = { space: s, from: at, to: at + share * free, count: counts[s] };
    at = out.to + GAP;
    return out;
  });
}

// 稳定的小抖动：同一条记忆每次都落在同一个地方
export function jitter(id, salt = 0) {
  let x = 2166136261 ^ salt;
  for (let i = 0; i < id.length; i++) x = Math.imul(x ^ id.charCodeAt(i), 16777619);
  x ^= x >>> 15; x = Math.imul(x, 2246822519); x ^= x >>> 13;
  return ((x >>> 0) / 4294967296) * 2 - 1;
}

// 在一段圆环里放 n 个点：排成几行，行距和点距差不多；返回按角度排好的 [{a, r, cell}]
function slots(n, from, to, r0, r1) {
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

// nodes: [{id, layer, space, ts}] → {pos: Map(id → {x, y}), sectors, gap}；gap 是最挤处的点距，画的时候点不能比它大
export function layoutOrbit(nodes) {
  const pos = new Map();
  const counts = {};
  for (const n of nodes) if (n.layer !== 'core') counts[n.space] = (counts[n.space] || 0) + 1;
  const secs = sectors(counts);
  let gap = Infinity;
  const core = nodes.filter((n) => n.layer === 'core');
  core.forEach((n, i) => {             // 圆心：向日葵排布
    const r = Math.sqrt((i + 0.5) / core.length) * (RINGS.core[1] - 26);
    pos.set(n.id, { x: Math.cos(i * 2.39996) * r, y: Math.sin(i * 2.39996) * r });
  });
  if (core.length) gap = Math.min(gap, (RINGS.core[1] * 1.7) / Math.sqrt(core.length));
  for (const layer of ORDER.slice(1)) {
    const [r0, r1] = RINGS[layer];
    for (const s of secs) {
      const mine = nodes.filter((n) => n.layer === layer && n.space === s.space).sort((a, b) => a.ts - b.ts || (a.id < b.id ? -1 : 1));
      if (!mine.length) continue;
      slots(mine.length, s.from, s.to, r0, r1).forEach((p, i) => {
        const id = mine[i].id;
        const a = p.a + jitter(id) * p.da * 0.22;
        const r = p.r + jitter(id, 7) * p.dr * 0.22;
        gap = Math.min(gap, p.da * p.r, p.dr);
        pos.set(id, { x: Math.cos(a) * r, y: Math.sin(a) * r });
      });
    }
  }
  return { pos, sectors: secs, gap: Number.isFinite(gap) ? gap : 100 };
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
