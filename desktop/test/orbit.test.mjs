// 记忆轨道图的几何（D78）：不依赖 DOM
import assert from 'node:assert/strict';
import test from 'node:test';
import { HUB, ORDER, RINGS, layoutOrbit, nearest, related, sectors, trim } from '../renderer/js/orbit-layout.js';

const many = (layer, space, n) => Array.from({ length: n }, (_, i) => ({ id: `${layer}:${space}:${i}`, layer, space, ts: i }));

test('扇区：按条数分，太少的空间抬到看得见，加起来正好一圈', () => {
  const s = sectors({ study: 367, life: 26 });
  assert.deepEqual(s.map((x) => x.space), ['life', 'study']);
  const total = s.reduce((a, x) => a + x.to - x.from, 0);
  assert.ok(Math.abs(total - Math.PI * 2) < 1e-9);
  assert.ok((s[0].to - s[0].from) / total > 0.19);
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
  const life = a.sides.find((s) => s.space === 'life');
  const ang = (id) => { const p = a.pos.get(id); let t = Math.atan2(p.y, p.x); while (t < life.from - 0.1) t += Math.PI * 2; return t; };
  assert.ok(ang('fact:life:0') < ang('fact:life:8') && ang('fact:life:8') <= life.to + 0.05);
  for (const l of ORDER) assert.ok(a.gaps[l] > 5 && a.gaps[l] < 200, l);
  assert.ok(a.gaps.core > a.gaps.episode);                      // 每层各算各的：外圈挤不影响里圈点的大小
  assert.deepEqual(ORDER, Object.keys(RINGS));
});

test('留空：环带之间一样宽，相邻扇区之间里外一样宽，点不会落进空隙', () => {
  const spans = [[0, HUB], ...ORDER.map((l) => RINGS[l])];
  spans.slice(1).forEach(([r0], i) => assert.ok(r0 - spans[i][1] >= 40, ORDER[i]));
  const between = ORDER.slice(1).map((l, i) => RINGS[l][0] - RINGS[ORDER[i]][1]);
  assert.equal(new Set(between).size, 1);
  const { sides } = layoutOrbit([...many('fact', 'study', 80), ...many('fact', 'life', 20), ...many('fact', 'global', 9)]);
  for (const r of [500, 692]) assert.ok(Math.abs((trim(sides[1], 'fact', r)[0] - trim(sides[0], 'fact', r)[1]) * r - 48) < 1e-6);
  assert.deepEqual(trim(sectors({ study: 3 })[0], 'fact', 500), [-Math.PI / 2, Math.PI * 1.5]);     // 只有一块就是整圈，不留缝
  const nodes = [...many('episode', 'study', 160), ...many('episode', 'life', 30)];
  const a = layoutOrbit(nodes);
  for (const n of nodes) {
    const p = a.pos.get(n.id); const r = Math.hypot(p.x, p.y);
    const [from, to] = trim(a.sides.find((x) => x.space === n.space), 'episode', r);
    let t = Math.atan2(p.y, p.x); while (t < -Math.PI / 2) t += Math.PI * 2;
    assert.ok(t > from - 0.01 && t < to + 0.01, n.id);
  }
});

test('最里一环按画像的各部分分块，不按学习 / 生活', () => {
  const core = [...many('core', 'global', 4), ...many('core', 'study', 2)].map((n, i) => ({ ...n, group: i < 3 ? '画像' : i < 4 ? '当前关注' : '学习画像' }));
  const { blocks } = layoutOrbit([...core, ...many('fact', 'study', 5)]);
  assert.deepEqual(blocks.filter((b) => b.layer === 'core').map((b) => [b.key, b.count]), [['画像', 3], ['当前关注', 1], ['学习画像', 2]]);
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
