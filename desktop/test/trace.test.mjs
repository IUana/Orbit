import assert from 'node:assert/strict';
import test from 'node:test';
import { bar, dur } from '../renderer/js/trace-scale.js';

test('耗时写成人话，进位处不出现 60 秒', () => {
  assert.deepEqual([0.2, 320, 8540, 59949, 59960, 125000, 3599800, 5400000].map(dur),
    ['不到 1 毫秒', '320 毫秒', '8.5 秒', '59.9 秒', '1 分', '2 分 5 秒', '1 小时', '1 小时 30 分']);
});

test('时间条不画出界，再短也看得见', () => {
  assert.deepEqual(bar(500, 250, 1000), { left: 50, width: 25 });
  for (const [o, d] of [[0, 0], [1000, 0], [999, 1], [0, 1000], [400, 9999]]) {
    const { left, width } = bar(o, d, 1000);
    assert.ok(left >= 0 && width >= 0.6 && left + width <= 100.0001, `${o} ${d}`);
  }
  assert.deepEqual(bar(0, 0, 0), { left: 0, width: 100 });
});
