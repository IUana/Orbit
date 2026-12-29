import assert from 'node:assert/strict';
import test from 'node:test';
import { Recall, wants } from '../renderer/js/recall.js';

test('往上翻是更早的，往下翻回到正在打的那句', () => {
  const r = new Recall();
  ['一', '二', '二', '三'].forEach((t) => r.add(t));
  assert.deepEqual([r.up('草稿'), r.up('三'), r.up('二'), r.up('一')], ['三', '二', '一', null]);
  assert.deepEqual([r.down(), r.down(), r.down(), r.down()], ['二', '三', '草稿', null]);
});

test('翻到头再接上更早的，位置不乱；一样的挨着只留一条', () => {
  const r = new Recall();
  r.add('今天');
  assert.equal(r.up(''), '今天');
  assert.ok(r.end);
  r.older(['前天', '昨天', '今天']);
  assert.deepEqual(r.items, ['前天', '昨天', '今天']);
  assert.equal(r.up('今天'), '昨天');
});

test('翻出来以后改了几个字，就当新写的', () => {
  const r = new Recall();
  ['一', '二'].forEach((t) => r.add(t));
  r.up(''); r.up('');
  r.leave();
  assert.equal(r.down(), null);
  assert.equal(r.up('改过的'), '二');
  assert.equal(r.down(), '改过的');
});

test('多行里上下键先移动光标，没处可去才翻', () => {
  const at = (key, o) => wants(key, { at: 5, end: 9, selected: false, oneLine: false, browsing: false, ...o });
  assert.equal(at('ArrowUp', {}), false);
  assert.equal(at('ArrowUp', { at: 0 }), true);
  assert.equal(at('ArrowUp', { oneLine: true }), true);
  assert.equal(at('ArrowUp', { at: 9 }), false);
  assert.equal(at('ArrowUp', { at: 9, browsing: true }), true);
  assert.equal(at('ArrowDown', { oneLine: true }), false);        // 没在翻，往下没有东西
  assert.equal(at('ArrowDown', { at: 9, browsing: true }), true);
  assert.equal(at('ArrowUp', { at: 0, selected: true }), false);
  assert.equal(at('ArrowLeft', { oneLine: true, browsing: true }), false);
});
