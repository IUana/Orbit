// node --test desktop/test：Markdown 小渲染器的解析树（D71 ④）。DOM 部分只用 createElement / textContent，冒烟截图里看。
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { inline, parse } from '../renderer/js/markdown.js';

const texts = (nodes) => nodes.map((n) => (n.t === 'text' ? n.v : n.t === 'br' ? '\n' : `<${n.t}>`)).join('');

test('标题、段落、分隔线', () => {
  const ast = parse('## 早报\n\n今天有 3 篇论文\n第二行\n\n---');
  assert.deepEqual(ast.map((n) => n.t), ['h', 'p', 'hr']);
  assert.equal(ast[0].level, 2);
  assert.equal(texts(ast[1].c), '今天有 3 篇论文\n第二行');
});

test('嵌套列表与有序列表起始号', () => {
  const ast = parse('- a\n  - b\n- c\n\n3. x\n4. y');
  assert.equal(ast[0].t, 'ul');
  assert.equal(ast[0].items.length, 2);
  assert.equal(ast[0].items[0][1].t, 'ul');          // b 嵌在 a 下面
  assert.equal(ast[1].t, 'ol');
  assert.equal(ast[1].start, 3);
});

test('代码块原样保留，里面的 Markdown 不解析', () => {
  const ast = parse('```python\nprint("**不是加粗**")\n<script>alert(1)</script>\n```');
  assert.equal(ast.length, 1);
  assert.equal(ast[0].t, 'code');
  assert.equal(ast[0].lang, 'python');
  assert.match(ast[0].text, /<script>/);              // 作为文本，渲染时走 textContent
});

test('表格', () => {
  const ast = parse('| 项目 | 金额 |\n|---|---:|\n| 午饭 | 35 |\n| 奶茶 | 15 |');
  assert.equal(ast[0].t, 'table');
  assert.equal(ast[0].rows.length, 2);
  assert.equal(texts(ast[0].rows[1][0]), '奶茶');
});

test('引用里可以有列表', () => {
  const ast = parse('> 注意：\n> - 第一点\n> - 第二点');
  assert.equal(ast[0].t, 'quote');
  assert.equal(ast[0].c[1].t, 'ul');
});

test('行内：代码优先于强调，链接只留文字和地址', () => {
  const nodes = inline('看 `a*b*c` 和 **重点**、*斜体*、~~删掉~~，还有 [官网](https://example.com)');
  assert.deepEqual(nodes.filter((n) => n.t !== 'text').map((n) => n.t), ['code', 'b', 'i', 'del', 'link']);
  assert.equal(nodes[1].v, 'a*b*c');
  const link = nodes.find((n) => n.t === 'link');
  assert.equal(link.href, 'https://example.com');
  assert.equal(texts(link.c), '官网');
});

test('snake_case 里的下划线不算斜体，没闭合的符号原样保留', () => {
  assert.deepEqual(inline('memory_search 和 core_memory_append').map((n) => n.t), ['text']);
  assert.equal(texts(inline('2 * 3 = 6，**没闭合')), '2 * 3 = 6，**没闭合');
});

test('没有 HTML 节点类型：标签只是文字', () => {
  const ast = parse('<img src=x onerror=alert(1)>\n\n<b>hi</b>');
  const kinds = JSON.stringify(ast);
  assert.ok(!/"t":"(html|raw)"/.test(kinds));
  assert.equal(texts(ast[0].c), '<img src=x onerror=alert(1)>');
});
