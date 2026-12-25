// 遗忘曲线的几何计算（D76）。在 desktop/ 下跑 npm test 会一起跑。
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { curveSpan, curveTicks, daysUntil, retentionAt } from './curve-scale.js';

test('遗忘曲线：到期点正好 70%，横轴一定装得下今天和到期点', () => {
  assert.ok(Math.abs(retentionAt(4, daysUntil(4, 0.7)) - 0.7) < 1e-9);
  assert.equal(retentionAt(0.2, 1), 0.5);                  // 半衰期下限 1 天，和 mastery.py 一致
  for (const [half, ago] of [[1, 0], [3, 2], [30, 1], [1, 60]]) {
    const span = curveSpan(half, ago, 0.7);
    assert.ok(span > ago && span > daysUntil(half, 0.7) && span >= 7);
    assert.ok(curveTicks(span, ago).includes(ago));
  }
  assert.deepEqual(curveTicks(8, 0), [0, 8]);              // 今天刚复习：起点就是今天，不重复
});
