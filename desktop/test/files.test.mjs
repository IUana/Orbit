// app:// 路径到文件的映射：只有壳的 renderer/ 和自带扩展的 desktop/，别的一律没有。
import assert from 'node:assert/strict';
import path from 'node:path';
import test from 'node:test';
import files from '../files.js';

const { RENDERER, EXTENSIONS, resolveFile } = files;

test('壳的文件和扩展的 desktop/ 目录能取到', () => {
  assert.equal(resolveFile('/'), path.join(RENDERER, 'index.html'));
  assert.equal(resolveFile('/js/app.js'), path.join(RENDERER, 'js', 'app.js'));
  assert.equal(resolveFile('/ext/learning/index.js'), path.join(EXTENSIONS, 'learning', 'desktop', 'index.js'));
});

test('越界、扩展的其他文件、不合规的名字都取不到', () => {
  for (const p of ['/../main.js', '/..%2fmain.js', '/%2e%2e/main.js', '/ext/learning/../notes.py', '/ext/learning/..%2f..%2fmail%2f__init__.py',
    '/ext/learning/..\\__init__.py', '/ext/..%2f..%2f/index.js', '/%E0%A4%A']) {
    const f = resolveFile(p);
    assert.ok(f === null || f.startsWith(RENDERER + path.sep) || f.startsWith(path.join(EXTENSIONS, 'learning', 'desktop') + path.sep), `${p} → ${f}`);
    assert.ok(!f || !/\.py$/.test(f), p);
  }
});
