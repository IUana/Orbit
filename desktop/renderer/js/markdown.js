// 自写的 Markdown 小渲染器（D71 ④）。
//
// 为什么不用 marked + DOMPurify：回复里可能带外部内容（邮件、论文摘要、网页），安全不想押在第三方消毒库上。
// 这里分两步：parse() 把文本变成一棵只含已知节点类型的树（纯函数，node --test 可测）；
// render() 只用 createElement / textContent 建节点，从不拼 HTML 字符串。
// 链接只显示文字（地址放在 title 里），不可点：钓鱼链接最常见的载体就是“看起来正常的文字 + 别的地址”。
// 支持：标题、段落、无序 / 有序列表（可嵌套）、引用、代码块、行内代码、加粗、斜体、删除线、表格、分隔线。

const FENCE = /^(\s*)(```+|~~~+)\s*([\w+-]*)\s*$/;
const HEADING = /^(#{1,6})\s+(.*?)\s*#*\s*$/;
const HR = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
const QUOTE = /^\s{0,3}>\s?(.*)$/;
const LIST = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const TABLE_SEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

export function parse(text) {
  const lines = String(text ?? '').replace(/\r\n?/g, '\n').split('\n');
  return blocks(lines);
}

function blocks(lines) {
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    let m;
    if ((m = line.match(FENCE))) {
      const fence = m[2];
      const body = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith(fence)) body.push(lines[i++]);
      i++;                                   // 跳过结束标记（没有结束标记就吃到文末）
      out.push({ t: 'code', lang: m[3] || '', text: body.join('\n') });
      continue;
    }
    if ((m = line.match(HEADING))) {
      out.push({ t: 'h', level: m[1].length, c: inline(m[2]) });
      i++;
      continue;
    }
    if (HR.test(line)) { out.push({ t: 'hr' }); i++; continue; }
    if (QUOTE.test(line)) {
      const body = [];
      while (i < lines.length && (m = lines[i].match(QUOTE))) { body.push(m[1]); i++; }
      out.push({ t: 'quote', c: blocks(body) });
      continue;
    }
    if (line.includes('|') && i + 1 < lines.length && TABLE_SEP.test(lines[i + 1]) && lines[i + 1].includes('-')) {
      const head = cells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) rows.push(cells(lines[i++]));
      out.push({ t: 'table', head: head.map(inline), rows: rows.map((r) => head.map((_, k) => inline(r[k] ?? ''))) });
      continue;
    }
    if ((m = line.match(LIST))) {
      const [list, next] = parseList(lines, i, m[1].length);
      out.push(list);
      i = next;
      continue;
    }
    const para = [];
    while (i < lines.length && lines[i].trim() && !startsBlock(lines, i)) para.push(lines[i++].trim());
    if (!para.length) para.push(lines[i++].trim());     // 兜底：保证前进
    out.push({ t: 'p', c: inline(para.join('\n')) });
  }
  return out;
}

function startsBlock(lines, i) {
  const l = lines[i];
  return FENCE.test(l) || HEADING.test(l) || HR.test(l) || QUOTE.test(l) || LIST.test(l)
    || (l.includes('|') && i + 1 < lines.length && TABLE_SEP.test(lines[i + 1]) && lines[i + 1].includes('-'));
}

function parseList(lines, i, indent) {
  const first = lines[i].match(LIST);
  const ordered = /\d/.test(first[2]);
  const list = { t: ordered ? 'ol' : 'ul', start: ordered ? parseInt(first[2], 10) : 1, items: [] };
  while (i < lines.length) {
    const m = lines[i].match(LIST);
    if (!m || m[1].length !== indent || /\d/.test(m[2]) !== ordered) break;
    const body = [m[3]];
    i++;
    while (i < lines.length) {
      const l = lines[i];
      if (!l.trim()) {
        // 空行之后如果下一行缩进更深，还算这一项（多段落列表项）
        const nxt = lines[i + 1];
        if (nxt !== undefined && nxt.trim() && nxt.search(/\S/) > indent) { body.push(''); i++; continue; }
        break;
      }
      const lead = l.search(/\S/);
      if (lead <= indent && (LIST.test(l) || startsBlock(lines, i))) break;   // 同级新项或新的块
      body.push(lead > indent ? l.slice(Math.min(lead, indent + 2)) : l.trim());   // 缩进续行 / 懒续行
      i++;
    }
    list.items.push(blocks(body));
  }
  return [list, i];
}

function cells(line) {
  let s = line.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  return s.split('|').map((c) => c.trim());
}

// ---------- 行内 ----------
const INLINE = [
  ['code', /`([^`\n]+)`/],
  ['link', /\[([^\]\n]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/],
  ['b', /\*\*(?=\S)([\s\S]*?\S)\*\*|__(?=\S)([\s\S]*?\S)__/],
  ['del', /~~(?=\S)([\s\S]*?\S)~~/],
  ['i', /\*(?=[^\s*])([^*\n]*?[^\s*])\*|(?<![\w])_(?=[^\s_])([^_\n]*?[^\s_])_(?![\w])/],
];

export function inline(text) {
  const out = [];
  let rest = String(text ?? '');
  while (rest) {
    let best = null;
    for (const [t, re] of INLINE) {
      const m = re.exec(rest);
      if (m && (best === null || m.index < best.m.index)) best = { t, m };
    }
    if (!best) { pushText(out, rest); break; }
    const { t, m } = best;
    if (m.index) pushText(out, rest.slice(0, m.index));
    if (t === 'code') out.push({ t: 'code', v: m[1] });
    else if (t === 'link') out.push({ t: 'link', href: m[2], c: inline(m[1]) });
    else out.push({ t, c: inline(m[1] ?? m[2]) });
    rest = rest.slice(m.index + m[0].length);
  }
  return out;
}

function pushText(out, s) {
  const parts = s.split('\n');
  parts.forEach((p, k) => {
    if (k) out.push({ t: 'br' });
    if (p) out.push({ t: 'text', v: p });
  });
}

// ---------- 建 DOM ----------
const TAGS = { b: 'strong', i: 'em', del: 'del' };

export function render(nodes, doc = document) {
  const frag = doc.createDocumentFragment();
  for (const n of nodes) frag.append(block(n, doc));
  return frag;
}

function el(doc, tag, cls) {
  const e = doc.createElement(tag);
  if (cls) e.className = cls;
  return e;
}

function block(n, doc) {
  switch (n.t) {
    case 'h': { const e = el(doc, `h${Math.min(n.level + 2, 6)}`, 'md-h'); e.append(inlines(n.c, doc)); return e; }
    case 'p': { const e = el(doc, 'p'); e.append(inlines(n.c, doc)); return e; }
    case 'hr': return el(doc, 'hr');
    case 'code': {
      const pre = el(doc, 'pre');
      const code = el(doc, 'code');
      code.textContent = n.text;
      if (n.lang) pre.dataset.lang = n.lang;
      pre.append(code);
      return pre;
    }
    case 'quote': { const e = el(doc, 'blockquote'); e.append(render(n.c, doc)); return e; }
    case 'ul': case 'ol': {
      const e = el(doc, n.t);
      if (n.t === 'ol' && n.start !== 1) e.setAttribute('start', String(n.start));
      for (const item of n.items) {
        const li = el(doc, 'li');
        // 只有一个段落的列表项不包 <p>，行距更紧凑
        if (item.length === 1 && item[0].t === 'p') li.append(inlines(item[0].c, doc));
        else li.append(render(item, doc));
        e.append(li);
      }
      return e;
    }
    case 'table': {
      const wrap = el(doc, 'div', 'md-table');
      const table = el(doc, 'table');
      const thead = el(doc, 'thead');
      const tr = el(doc, 'tr');
      for (const c of n.head) { const th = el(doc, 'th'); th.append(inlines(c, doc)); tr.append(th); }
      thead.append(tr);
      const tbody = el(doc, 'tbody');
      for (const row of n.rows) {
        const r = el(doc, 'tr');
        for (const c of row) { const td = el(doc, 'td'); td.append(inlines(c, doc)); r.append(td); }
        tbody.append(r);
      }
      table.append(thead, tbody);
      wrap.append(table);
      return wrap;
    }
    default: { const e = el(doc, 'p'); e.textContent = ''; return e; }
  }
}

function inlines(nodes, doc) {
  const frag = doc.createDocumentFragment();
  for (const n of nodes) {
    if (n.t === 'text') frag.append(doc.createTextNode(n.v));
    else if (n.t === 'br') frag.append(el(doc, 'br'));
    else if (n.t === 'code') { const c = el(doc, 'code'); c.textContent = n.v; frag.append(c); }
    else if (n.t === 'link') {
      const s = el(doc, 'span', 'md-link');
      s.title = n.href;                       // 只显示，不可点
      s.append(inlines(n.c, doc));
      frag.append(s);
    } else if (TAGS[n.t]) { const e = el(doc, TAGS[n.t]); e.append(inlines(n.c, doc)); frag.append(e); }
  }
  return frag;
}
