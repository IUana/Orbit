import assert from 'node:assert/strict';
import test from 'node:test';
import { nextStep, tone, waitingOn } from './view.js';

test('办完的没有下一步，也不加颜色', () => {
  assert.equal(nextStep('deciding'), '去选');
  assert.equal(nextStep('done'), '');
  assert.equal(tone('done'), '');
  assert.equal(tone('deciding'), 'warn');
});

test('数的是等用户处理的事，不是邀约的条数', () => {
  const t = (open) => ({ open });
  assert.equal(waitingOn([]), 0);
  assert.equal(waitingOn([{ stage: 'deciding', todos: [] }, { stage: 'waiting', todos: [] },
    { stage: 'settled', todos: [t(true), t(false), t(true)] }, { stage: 'done', todos: [] }]), 3);
});
