// 画像页时间轴的几何计算（D76）：纯函数，不需要 DOM。
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { altitude, dayWindow, hhmm, placeMarks, whenText } from '../renderer/js/profile-scene.js';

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

test('标签排布：轨道很陡的地方，前一个的下侧和后一个的上侧不叠在一起', () => {
  const side = (marks) => placeMarks(marks, 78).map((m) => m.side);
  assert.deepEqual(side([{ x: 160, y: 240, side: 'up' }, { x: 100, y: 165, side: 'down' }]), ['up', 'up']);
  assert.deepEqual(side([{ x: 160, y: 170, side: 'up' }, { x: 100, y: 165, side: 'down' }]), ['up', 'down']);
});

test('时间显示四舍五入到分钟，不出现 60 分', () => {
  assert.equal(hhmm(20.5), '20:30');
  assert.equal(hhmm(18.999), '19:00');
  assert.equal(hhmm(24), '24:00');
});

test('重点清单的日期：跨年算得对，过了的说过了，先放着的写哪天放下的', () => {
  const x = { level: 'main', since: '2026-12-20', until: '2027-01-10' };
  assert.equal(whenText(x, '2026-12-30'), '到 1 月 10 日，还有 11 天');
  assert.equal(whenText(x, '2027-01-10'), '到 1 月 10 日，今天是最后一天');
  assert.equal(whenText(x, '2027-01-11'), '到 1 月 10 日，已经过了');
  assert.equal(whenText({ ...x, until: null }, '2027-01-11'), '没定做到哪天');
  assert.equal(whenText({ ...x, until: null, level: 'parked' }, '2027-01-11'), '12 月 20 日 放下的');
});
