import assert from 'node:assert/strict';
import test from 'node:test';
import { blocks, footnote, status } from './fit-view.js';

const fit = { relation: 'method', borrow: [{}], baseline: null, overlap: [], dropped: 0 };
const topic = (more) => ({ filled: true, error: '', stale: false, gaps: [], fit: null, ...more });

test('空卡片先去填，不拿去对照', () => {
  assert.equal(status(topic({ filled: false }), false).act, 'talk');
  assert.equal(status(topic({ filled: false }), true).act, 'talk');
});

test('正在跑、没跑成、没跑过、卡片改过，各说各的', () => {
  assert.equal(status(topic(), true).act, undefined);
  assert.equal(status(topic({ error: '没对照成' }), false).label, '再试一次');
  assert.ok(status(topic({ error: '没对照成', fit }), false).text.includes('下面是上次的'));
  assert.equal(status(topic(), false).label, '对照我的课题');
  assert.equal(status(topic({ fit, stale: true }), false).label, '重新对照');
  assert.equal(status(topic({ fit }), false), null);
});

test('空的块不出现，关系不大的一块也没有', () => {
  assert.deepEqual(blocks(fit).map((b) => b.key), ['borrow']);
  assert.deepEqual(blocks({ ...fit, relation: 'unrelated', baseline: {} }), []);
  assert.deepEqual(blocks(null), []);
});

test('依据不够要说出来', () => {
  assert.equal(footnote(topic({ fit })), '');
  const text = footnote(topic({ gaps: ['假设', '实验设计'], fit: { ...fit, dropped: 2 } }));
  assert.ok(text.includes('还没写假设、实验设计') && text.includes('删了 2 条'));
});
