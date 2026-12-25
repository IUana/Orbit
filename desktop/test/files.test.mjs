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

test('只有 https 的正经域名能交给浏览器，页面和主进程的规则一致', async () => {
  const { safeUrl } = files;
  const src = (await import('node:fs')).readFileSync(new URL('../renderer/js/source.js', import.meta.url), 'utf8');
  const body = /export (function parseSource[\s\S]*?\n\})/.exec(src)[1];
  const parseSource = new Function(`${body}; return parseSource;`)();      // source.js 要 DOM，只取出这个纯函数
  for (const u of ['https://x.com/a/status/1', 'https://www.ithome.com/1/047/138.htm', 'https://mp.weixin.qq.com/s/abc?x=1#y']) {
    assert.equal(safeUrl(u), u);
    assert.equal(parseSource(u).url, u);
  }
  assert.equal(parseSource('https://www.anthropic.com/news').host, 'anthropic.com');
  assert.match(parseSource('https://аpple.com/').host, /^xn--/);            // 长得像的外文字母要露馅
  for (const u of ['http://x.com/', 'javascript:alert(1)', 'file:///C:/Windows/System32/calc.exe', 'https://apple.com@evil.example/',
    'https://127.0.0.1/', 'https://localhost/', 'https://[::1]/', 'ms-settings:', '', null, 'x.com/a']) {
    assert.equal(safeUrl(u), null, String(u));
    assert.equal(parseSource(u), null, String(u));
  }
});
