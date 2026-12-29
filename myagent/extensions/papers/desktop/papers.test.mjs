import assert from 'node:assert/strict';
import test from 'node:test';
import { missing, checked, fold, https, sections, source, sources, status } from './view.js';

test('待读的一行写清楚现在是什么情况', () => {
  const s = (r) => status({ state: 'queued', error: '', ...r })?.text;
  assert.equal(s({}), undefined);
  assert.equal(s({ reading: true, waiting: true }), '正在读…');
  assert.equal(s({ waiting: true }), '排着，马上读');
  assert.equal(s({ error: '没连上' }), '上次没读成');
  assert.equal(s({ state: 'failed', error: '没找到' }), '读不了');
});

test('一组平时只列 3 篇，点开才全列；不到 3 篇的没有展开标志', () => {
  const rows = [1, 2, 3, 4, 5];
  assert.deepEqual(fold(rows, false), { more: true, open: false, rows: [1, 2, 3] });
  assert.deepEqual(fold(rows, true), { more: true, open: true, rows });
  assert.deepEqual(fold([1, 2, 3], true), { more: false, open: false, rows: [1, 2, 3] });
});

test('空的节不出现；作者承认的和 Orbit 看出来的分开', () => {
  const p = [{ text: 'x' }];
  const got = sections({ sections: { brief: p, how: p, idea: p, limits: [], doubts: p } }, { how: '具体怎么做', idea: '关键想法' });
  assert.deepEqual(got.map((s) => s.title), ['关键想法', '具体怎么做', '哪里不成立']);
  assert.deepEqual(got[2].groups.map((g) => g.label), ['Orbit 看出来的，不一定对']);
  assert.equal(sections({ sections: {} }, {}).length, 0);
});

test('出处、核对说明和地址', () => {
  assert.equal(source({ where: '§3.1', kind: 'text' }), '§3.1');
  assert.equal(source({ where: '§3.1', kind: 'table' }), '§3.1 的表');
  assert.deepEqual(sources({ where: '§3', kind: 'text', more: { where: '§4', kind: 'table' } }).map((s) => s.label), ['§3', '数字：§4 的表']);
  assert.equal(checked({ dropped: 0, cut: false }), '每条的依据都在原文里逐字找到了，转述仍可能有偏差。附录没读。');
  assert.ok(checked({ dropped: 3, cut: true }).includes('删了 3 条对不上的，正文太长'));
  assert.equal(https('http://arxiv.org/abs/2611.00001'), 'https://arxiv.org/abs/2611.00001');
  assert.equal(https('http://other.example/a'), 'http://other.example/a');
});

test('what a follow-up did not find is said plainly', () => {
  const a = { points: [], unsaid: '', dropped: 0, all: true };
  assert.equal(missing(a), '论文没讲。');
  assert.equal(missing({ ...a, all: false, unsaid: '没测过长邮件的情况' }), '看过的部分没讲（附录没有全看）：没测过长邮件的情况');
  assert.equal(missing({ ...a, dropped: 2 }), '删了 2 条和原文对不上的。');
  assert.equal(missing({ ...a, points: [{}] }), '');
});
