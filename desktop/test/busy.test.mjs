// 任务运行中又发一条：选排队还是打断（D86）。规则要和 TUI 一致。
import test from 'node:test';
import assert from 'node:assert/strict';
import { Busy } from '../renderer/js/busy.js';

test('还没选又写了一条，并到一起选', () => {
  const b = new Busy();
  b.ask('改成周三');
  b.ask('地点不变');
  assert.equal(b.take(), '改成周三\n地点不变');
  assert.equal(b.choice, '');
});

test('选完发出去的带上选法和编号，轮到时才拿出来显示', () => {
  const b = new Busy();
  const now = b.message('现在就发的', 'queue');
  const later = b.message('先处理这条', 'interrupt', true);
  assert.deepEqual(later, { type: 'input', text: '先处理这条', if_busy: 'interrupt', id: 'd2' });
  assert.equal(b.started(now.id), undefined);        // 发的时候已经显示过，不能再显示一遍
  assert.equal(b.started(later.id), '先处理这条');
  assert.equal(b.started(later.id), undefined);
});

test('按停止退回输入框的，不会再轮到', () => {
  const b = new Busy();
  const a = b.message('甲', 'queue', true);
  const c = b.message('乙', 'queue', true);
  b.returned(['甲']);
  assert.equal(b.started(a.id), undefined);
  assert.equal(b.started(c.id), '乙');
});

test('和网关断开：排着的和没选的都拿回来，只拿一次', () => {
  const b = new Busy();
  b.queued = ['甲', '乙'];
  b.ask('丙');
  assert.deepEqual(b.lost(), { back: ['甲', '乙', '丙'], kept: 0 });
  assert.deepEqual(b.lost(), { back: [], kept: 0 });
});

test('网关会把收下的话存着：断开时只退回没送到的和还没选的（D97）', () => {
  const b = new Busy();
  const sent = b.message('甲', 'queue', true);
  b.received(sent.id);
  b.queued = ['甲'];
  b.message('乙', 'queue', true);            // 发出去了，网关还没说收到
  b.ask('丙');
  assert.deepEqual(b.lost(true), { back: ['乙', '丙'], kept: 1 });
  assert.deepEqual(b.lost(true), { back: [], kept: 0 });
});
