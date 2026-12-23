// 画像页两张图的几何计算（D76）：纯函数，不需要 DOM。
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { altitude, curveSpan, curveTicks, dayWindow, daysUntil, hhmm, placeMarks, retentionAt } from '../renderer/js/profile-scene.js';

test('时间轴窗口：早上从 6 点起，傍晚固定从 17 点起，总画到半夜', () => {
  assert.deepEqual(dayWindow(3), [6, 24]);
  assert.deepEqual(dayWindow(13.3), [12, 24]);
  assert.deepEqual(dayWindow(18.2), [17, 24]);
  assert.deepEqual(dayWindow(23.9), [17, 24]);
});

test('太阳：6 点升起，15 点最高，24 点落下，之前之后不出现负数', () => {
  assert.equal(altitude(3), 0);
  assert.ok(Math.abs(altitude(15) - 1) < 1e-9);
  assert.ok(altitude(24) < 1e-9);
  assert.ok(altitude(18) > altitude(21));
});

test('标签排布：挤不下换另一侧，再挤就只留悬停', () => {
  const marks = [100, 120, 130, 300].map((x) => ({ x, side: 'up' }));
  assert.deepEqual(placeMarks(marks, 78).map((m) => m.side), ['up', 'down', null, 'up']);
});

test('时间显示四舍五入到分钟，不出现 60 分', () => {
  assert.equal(hhmm(20.5), '20:30');
  assert.equal(hhmm(18.999), '19:00');
  assert.equal(hhmm(24), '24:00');
});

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
