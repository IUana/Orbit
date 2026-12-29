import test from 'node:test';
import assert from 'node:assert/strict';
import { addLabel, badge, counts } from './paper-view.js';

const spot = (over) => ({ level: 0, seen: false, ...over });

test('a concept says where it stands, and only what was added counts', () => {
  assert.equal(badge({ added: false, spot: null }), '');
  assert.equal(badge({ added: false, spot: spot() }), '知识点里已经有');
  assert.equal(badge({ added: true, spot: spot() }), '已加进知识点，还没考过');
  assert.equal(badge({ added: true, spot: spot({ seen: true }) }), '上次没答上来');
  assert.equal(badge({ added: true, spot: spot({ seen: true, level: 2 }) }), '能解释');
  assert.deepEqual(counts([{ added: true }, { added: false }, { added: false }]), { open: 2, added: 1 });
  assert.equal(addLabel(0), '加进知识点');
  assert.equal(addLabel(2), '加进知识点（2 个）');
});
