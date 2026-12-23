// 记忆轨道图的几何（D78）：不依赖 DOM
import assert from 'node:assert/strict';
import test from 'node:test';
import { ORDER, RINGS, layoutOrbit, nearest, related, sectors } from '../renderer/js/orbit-layout.js';

const many = (layer, space, n) => Array.from({ length: n }, (_, i) => ({ id: `${layer}:${space}:${i}`, layer, space, ts: i }));

test('扇区：按条数分，太少的空间抬到看得见，总和不超过一圈', () => {
  const s = sectors({ study: 367, life: 26 });
  assert.deepEqual(s.map((x) => x.space), ['life', 'study']);
  const total = s.reduce((a, x) => a + x.to - x.from, 0);
  assert.ok(total < Math.PI * 2);
  assert.ok((s[0].to - s[0].from) / total > 0.19);
  assert.ok(s[0].to < s[1].from);
  assert.deepEqual(sectors({}), []);
  assert.equal(sectors({ study: 3 }).length, 1);
});

test('排布：每层落在自己的圈里，同一空间在自己的扇区里顺时针由旧到新，结果稳定', () => {
  const nodes = [...many('core', 'global', 9), ...many('reflection', 'study', 60), ...many('fact', 'study', 111), ...many('fact', 'life', 9), ...many('episode', 'study', 200)];
  const a = layoutOrbit(nodes);
  const b = layoutOrbit([...nodes].reverse());
  assert.equal(a.pos.size, nodes.length);
  for (const n of nodes) {
    const p = a.pos.get(n.id);
    const r = Math.hypot(p.x, p.y);
    assert.ok(r >= RINGS[n.layer][0] - 1 && r <= RINGS[n.layer][1] + 1, `${n.id} ${r}`);
    if (n.layer !== 'core') assert.deepEqual(b.pos.get(n.id), p);
  }
  const life = a.sectors.find((s) => s.space === 'life');
  const ang = (id) => { const p = a.pos.get(id); let t = Math.atan2(p.y, p.x); while (t < life.from - 0.1) t += Math.PI * 2; return t; };
  assert.ok(ang('fact:life:0') < ang('fact:life:8') && ang('fact:life:8') <= life.to + 0.05);
  assert.ok(a.gap > 5 && a.gap < 200);
  assert.deepEqual(ORDER, Object.keys(RINGS));
});

test('相关：往来源和结论两个方向各走到底，不拐弯；有环也能停', () => {
  const links = [['core', 'r1'], ['r1', 'f1'], ['r1', 'e1'], ['r2', 'f1'], ['r2', 'f2']];
  assert.deepEqual([...related('f1', links)].sort(), ['core', 'f1', 'r1', 'r2']);
  assert.deepEqual([...related('core', links)].sort(), ['core', 'e1', 'f1', 'r1']);
  assert.equal(related('a', [['a', 'b'], ['b', 'a']]).size, 2);
});

test('指到谁：最近的一个，太远不算', () => {
  const list = [{ id: 1, sx: 0, sy: 0 }, { id: 2, sx: 10, sy: 0 }];
  assert.equal(nearest(list, 7, 0, 12).id, 2);
  assert.equal(nearest(list, 50, 50, 12), null);
});
