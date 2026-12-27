import assert from 'node:assert/strict';
import test from 'node:test';
import { ago, fromLine, kindOf, seenLine, trial } from './view.js';

test('一天之内写多久以前，再早写日期', () => {
  const when = (ts) => `日期${ts}`;
  assert.equal(ago(1000, 1030, when), '刚刚');
  assert.equal(ago(1000, 1000 + 59 * 60, when), '59 分钟前');
  assert.equal(ago(1000, 1000 + 3 * 3600 + 5, when), '3 小时前');
  assert.equal(ago(1000, 1000 + 86400, when), '日期1000');
});

test('分隔线只画在新旧交界处', () => {
  const p = (...f) => f.map((fresh) => ({ fresh }));
  assert.equal(seenLine(p(true, true, false, false)), 2);
  assert.equal(seenLine(p(true, true)), -1);
  assert.equal(seenLine(p(false, false)), -1);
  assert.equal(seenLine([]), -1);
  assert.equal(seenLine(p(true, false, true)), 1);
});

test('来源那一行：GitHub 项目写项目名和哪天看到的，不说成那天发布', () => {
  const when = () => '12月27日';
  assert.equal(fromLine({ kind: 'model', author: '某站', url: 'https://a.example/x', published: 1 }, when), '某站，12月27日 发布');
  assert.equal(fromLine({ kind: 'repo', author: 'GitHub', url: 'https://github.com/some_one/a.b', published: 1 }, when), 'some_one/a.b，12月27日 在 GitHub 周榜上看到');
});

test('没见过的类别也有图标', () => {
  assert.deepEqual(kindOf('model'), ['chip', '模型']);
  assert.deepEqual(kindOf('以后新加的'), ['doc', '文章']);
});

test('试用成绩：看过太少不下结论，两条都够才算达标', () => {
  assert.match(trial({ days: 14, seen: 0, used: 0, less: 0 }), /还没有看过/);
  assert.match(trial({ days: 14, seen: 9, used: 9, less: 0 }), /看过 10 条以后/);
  assert.match(trial({ days: 14, seen: 20, used: 6, less: 3 }), /（30%），少看 3 条（15%）。达标/);
  assert.match(trial({ days: 14, seen: 20, used: 5, less: 0 }), /还没达标/);
  assert.match(trial({ days: 14, seen: 20, used: 10, less: 4 }), /还没达标/);
});
