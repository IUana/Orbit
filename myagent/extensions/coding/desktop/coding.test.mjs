import assert from 'node:assert/strict';
import test from 'node:test';
import { buttons, diffLines, filesLine, mergeText, tone, waitingOn, working } from './view.js';

test('数的是等用户拿主意的，正在做的不算', () => {
  const rows = ['running', 'queued', 'paused', 'stopped', 'ready', 'merged'].map((state) => ({ state }));
  assert.equal(waitingOn(rows), 3);
  assert.equal(working(rows), true);
  assert.equal(working([{ state: 'ready' }]), false);
  assert.equal(tone('paused'), 'warn');
  assert.equal(tone('merged'), '');
});

test('突出的按钮只有一个，没做完的先突出接着做', () => {
  const labels = (actions) => buttons(actions).map((b) => b.label + (b.main ? '*' : '')).join(' ');
  assert.equal(labels(['merge', 'diff', 'drop']), '合进来* 看改动 不要了');
  assert.equal(labels(['merge', 'go', 'diff', 'drop']), '接着做* 合进来 看改动 不要了');
  assert.equal(labels(['say', 'stop']), '补一句 停下');
});

test('改动逐行认：文件名那两行不算删和加', () => {
  const kinds = diffLines('--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n c').map((l) => l.kind);
  assert.deepEqual(kinds, ['file', 'file', 'at', 'del', 'add', '']);
  assert.deepEqual(diffLines('----\n').map((l) => l.kind), ['del', '']);
});

test('合之前说清写哪里、写什么，会自己运行的单独提醒', () => {
  const r = { files: [{ path: 'a.py', plus: 2, minus: 1 }, { path: 'x.bin', plus: null, minus: null }], count: 2, workspace: 'D:\\p', days: 7, runs: [] };
  assert.equal(filesLine(r), '改了 2 个文件（+2 −1）');
  assert.match(mergeText(r), /a\.py、x\.bin 写进 D:\\p/);
  assert.doesNotMatch(mergeText(r), /自己运行/);
  assert.match(mergeText({ ...r, runs: ['setup.py'] }), /看清楚再合：setup\.py/);
  assert.equal(filesLine({ files: [], count: 0 }), '');
  assert.equal(filesLine({ files: r.files, count: 40 }), '改了 40 个文件');
});
