// 论文页（D94 ①）：左边是读好了没看的、已读的和待读的（平时各列 3 篇），右边是笔记。每条要点后面写着出处，点开就是那段原文。
// 标题、摘要、原文都是外面来的文字，一律 textContent；能打开网页的只有 sourceButton。
import { $, confirmDialog, draftInChat, h, icon, openModal, parts, pickFile, request, sourceButton, when } from '/js/ui.js';
import { FEW, checked, fold, https, missing, sections, sources, status } from './view.js';

let data = null;
let open = null;              // 右边开着的是哪篇
let poll = null;
const unfolded = new Set();    // 左边点开了哪几组，平时每组只列几篇

export const page = {
  id: 'papers', title: '论文', icon: 'doc', order: 15, wide: true, load,
  head: [h('span', { id: 'pr-msg', class: 'flash' }), h('div', { id: 'pr-daily' })],
  body: [h('div', { class: 'split' }, h('div', { id: 'pr-list' }, h('p', { class: 'empty', text: '加载中…' })),
    h('article', { id: 'pr-detail' }))],
};

const isOpen = () => $('#page-papers').classList.contains('active');

async function load() {
  show(await request({ type: 'papers_page' }));
  if (!open) $('#pr-detail').replaceChildren(intro());
  else for (const el of $('#pr-detail').children) el.dispatchEvent(new Event('shown'));       // 聊完、考完回来：后面几段更新一下，读到哪不动
}

function show(res) {
  data = res;
  daily();
  list();
  clearTimeout(poll);
  if (data.running) poll = setTimeout(async () => {
    if (!isOpen()) return;
    try {
      const before = find(open);
      show(await request({ type: 'papers_page' }));
      const now = find(open);
      if (before && now && before.state !== 'ready') waiting(now);       // 右边开着的那篇读好了、或者没读成
    } catch (e) { flash(e.message, true); }
  }, 3000);
}

const all = () => [...data.ready, ...data.queue, ...data.read];
const find = (key) => all().find((r) => r.key === key);

function flash(text, error = false) {
  const el = $('#pr-msg');
  el.className = error ? 'flash err' : 'flash';
  el.textContent = text || '';
  clearTimeout(flash.t);
  flash.t = setTimeout(() => { el.textContent = ''; }, 8000);
}

async function act(msg) {
  try {
    show(await request(msg));
    return true;
  } catch (e) {
    flash(e.message, true);
    return false;
  }
}

// ---------------- 左边 ----------------
function daily() {
  const box = h('input', { type: 'checkbox', 'aria-label': '每天备好一篇', onchange: () => act({ type: 'papers_daily', on: box.checked }) });
  box.checked = data.daily;
  $('#pr-daily').replaceChildren(h('label', { class: 'pr-daily', title: `清早从待读里挑一篇和你的科研目标最近的读好；读好没看的满 ${data.stock} 篇就先不读` },
    h('span', { text: '每天备好一篇' }), h('span', { class: 'switch-wrap' }, box, h('span', { class: 'track' }))));
}

function adder() {
  const input = h('input', { type: 'text', placeholder: 'arXiv 链接，或论文的英文标题', 'aria-label': '要读的论文' });
  const add = async (text) => {
    if (!text.trim()) return;
    input.value = '';                                            // 先清空：成了会重画左边，没成再放回去
    if (!(await act({ type: 'papers_add', text }))) { $('.pr-add input').value = text; return; }
    const row = all().find((r) => r.reading || r.waiting) || data.ready[0];
    if (row) select(row);
  };
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing) add(input.value); });
  return h('div', { class: 'pr-add' }, input,
    h('button', { class: 'btn small', text: '读', onclick: () => add(input.value) }),
    h('button', { class: 'btn small', onclick: async () => {
      const f = await pickFile('.pdf');
      if (f && await confirmDialog('读这个 PDF？', `“${f.name}”的正文会发给你配的阅读模型${data.model ? `（${data.model}）` : ''}来写笔记。文件和里面的图留在这台电脑上。扫描版读不了。`, '读')) add(f.path);
    }, title: '读一个本机的 PDF' }, 'PDF'));
}

function list() {
  const box = $('#pr-list');
  const typed = $('.pr-add input', box)?.value || '';          // 定时刷新时，正在打的字不能丢
  const focused = document.activeElement === $('.pr-add input', box);
  const group = (title, rows, empty) => {
    const f = fold(rows, unfolded.has(title));
    const label = [title, rows.length ? h('span', { text: String(rows.length) }) : null];
    return [h('h2', { class: 'pr-group' }, f.more ? h('button', { 'aria-expanded': String(f.open), title: f.open ? `只列 ${FEW} 篇` : `展开全部 ${rows.length} 篇`, onclick: () => {
      if (f.open) unfolded.delete(title); else unfolded.add(title);
      list();
      [...document.querySelectorAll('.pr-group button')].find((b) => b.textContent.startsWith(title))?.focus();
    } }, label, icon('chevron', 14)) : label), ...(rows.length ? f.rows.map(line) : [h('p', { class: 'empty', text: empty })])];
  };
  const top = box.scrollTop;
  box.replaceChildren(adder(),
    ...group('读好了没看', data.ready, '还没有。在下面挑一篇点“现在读”。'),
    ...(data.read.length ? group('已读', data.read) : []),
    ...group('待读', data.queue, '早报里点过“加入待读”的论文会排在这里。'));
  const input = $('.pr-add input', box);
  input.value = typed;
  if (focused) input.focus();
  box.scrollTop = top;
}

function line(r) {
  const st = status(r);
  return h('button', { class: `pr-row${r.key === open ? ' active' : ''}`, 'aria-current': r.key === open ? 'true' : null, onclick: () => select(r) },
    h('span', { class: 'pr-name', text: r.short || r.title }),
    h('span', { class: 'pr-sub' }, r.short ? h('span', { class: 'ellipsis', text: r.title }) : r.venue ? h('span', { text: r.venue }) : null,
      st ? h('span', { class: `pill ${st.cls}`, text: st.text }) : null));
}

async function select(r) {
  open = r.key;
  if (r.state !== 'ready') { list(); waiting(r); return; }
  try {
    const n = await request({ type: 'papers_note', key: r.key });
    if (open !== r.key) return;
    r.opened = true;
    list();
    note(n);
  } catch (e) { flash(e.message, true); }
}

// ---------------- 右边 ----------------
const fill = (...nodes) => { const el = $('#pr-detail'); el.replaceChildren(...nodes.filter(Boolean)); el.scrollTop = 0; };

function intro() {
  return h('div', { class: 'pr-intro' },
    h('p', { text: 'Orbit 读一篇论文的全文，写成一份十分钟能看完的中文笔记：解决什么问题、以前为什么不行、关键想法、怎么做、证据够不够、哪里不成立。' }),
    h('p', { class: 'muted', text: '每条后面都有出处，点开就是那段原文。对不上原文的，程序已经删掉了。' }));
}

// 还没读的：说说是什么，能现在读、能不读
function waiting(r) {
  const st = status(r);
  const busy = r.reading || r.waiting;
  if (r.state === 'ready') {
    fill(h('h2', { text: r.short || r.title }), h('p', { text: '读好了。' }), h('button', { class: 'btn primary', text: '看笔记', onclick: () => select(r) }));
    return;
  }
  fill(h('h2', { class: 'pr-en', text: r.title }),
    h('div', { class: 'meta' }, r.venue ? h('span', { class: 'pill', text: r.venue }) : null, h('span', { class: 'muted', text: r.authors })),
    r.about ? h('p', { class: 'pr-about', text: r.about }) : null,
    r.error ? h('p', { class: r.state === 'failed' ? 'err' : 'muted', text: r.error }) : null,
    busy ? h('p', { class: 'muted', text: r.reading ? '正在读全文，通常几分钟。可以先去做别的。' : st.text })
      : h('div', { class: 'btn-row' },
        h('button', { class: 'btn primary', text: r.state === 'failed' || r.error ? '再试一次' : '现在读', disabled: !data.can_read, onclick: async () => {
          if (await act({ type: 'papers_ask', key: r.key })) waiting(find(r.key) || r);
        } }),
        h('button', { class: 'btn', text: '不读了', onclick: async () => {
          if (!(await act({ type: 'papers_drop', key: r.key }))) return;
          open = null; list(); fill(intro());
        } }),
        r.url ? sourceButton(https(r.url)) : null));
}

function note(n) {
  const secs = sections(n.note, data.titles);
  const figs = h('div', { class: 'pr-figs' }, n.note.figures.map((f) => figure(n.key, f)));
  const body = secs.flatMap((s) => [
    h('section', { class: `pr-sec pr-${s.key}` }, h('h3', { text: s.title }),
      s.groups.map((g) => [g.label ? h('h4', { text: g.label }) : null, h('ul', {}, g.points.map(point))])),
    s.key === 'idea' && n.note.figures.length ? figs : null]);
  if (n.note.figures.length && !secs.some((s) => s.key === 'idea')) body.push(figs);
  const official = https(n.url);
  const host = (u) => String(u).split('/')[2];
  fill(h('h2', { text: n.short || n.title }), h('p', { class: 'pr-title', text: n.title }),
    h('div', { class: 'meta' }, h('span', { class: 'pill', text: data.kinds[n.note.kind] }), n.venue ? h('span', { class: 'pill', text: n.venue }) : null,
      h('span', { class: 'muted ellipsis', title: n.authors, text: n.authors }), talk(n)),
    n.note.sections.brief?.length ? h('section', { class: 'pr-brief' }, h('h3', { text: '一分钟版' }), h('ul', {}, n.note.sections.brief.map(point))) : null,
    ...body,
    asked(n),
    ...parts('paper').map((p) => p.render(n, { point, again: (want) => request({ type: 'papers_share', key: n.key, want }) })),        // 别的扩展接着写的（对照课题、弄懂它）
    h('footer', { class: 'pr-foot' },
      h('p', { text: `读的是 ${n.version}，${when(n.read_at)} 读好。${checked(n.note)}引用数字时请以正式版为准。` }),
      h('div', { class: 'btn-row' }, n.read_url ? sourceButton(https(n.read_url), { label: '读的这版' }) : null,
        official && host(official) !== host(n.read_url) ? sourceButton(official, { label: '来源' }) : null),
      h('p', { class: 'muted small', text: n.note_path ? `知识库里也有一份：${n.note_path}` : '没有写进知识库：那份你改过，或者还没设知识库目录。' })));
}

// 填进输入框的只有编号：标题是外面来的文字，混进用户原话会被记忆抽取读到
const talk = (n) => h('button', { class: 'btn small pr-talk', title: '在对话里接着问，每次都会回原文里找', text: '接着聊', onclick: () => draftInChat(`聊聊论文 #${n.no}：`, `《${n.short || n.title}》`) });

// 你问过的：论文里讲到的带出处；论文没讲的写明。推断只在对话里，不存在这里
function asked(n) {
  const el = h('section', { class: 'pr-sec pr-asked' });
  let all = false;
  const draw = (asks) => {
    const f = fold(asks, all);
    el.replaceChildren(...[h('h3', { text: asks.length ? '你问过的' : '接着聊' }),
      asks.length ? null : h('p', { class: 'muted', text: '哪里没看懂，或者想知道它换个条件还成不成立，直接问。每次都会回原文里找，论文没讲的会明说，再和 Orbit 的推断分开写。' }),
      ...f.rows.map((a) => h('div', { class: 'pr-ask' }, h('h4', { text: a.question }), h('ul', {}, a.points.map(point)), missing(a) ? h('p', { class: 'muted small', text: missing(a) }) : null)),
      h('div', { class: 'btn-row' }, talk(n), f.more ? h('button', { class: 'btn small', text: f.open ? '只看最近的' : `更早的 ${asks.length - FEW} 条`, onclick: () => { all = !all; draw(asks); } }) : null)].filter(Boolean));
  };
  el.addEventListener('shown', async () => {
    try { draw((await request({ type: 'papers_note', key: n.key })).asks); } catch { /* 没取到就留着原来的 */ }
  });
  draw(n.asks);
  return el;
}

function point(p) {
  const pairs = sources(p).map((s) => {
    const passage = h('blockquote', { hidden: true }, s.before, h('mark', { text: s.hit }), s.after);
    const btn = h('button', { class: 'pr-src', title: s.heading ? `${s.where} ${s.heading}：看原文` : '看原文', 'aria-expanded': 'false', onclick: () => {
      passage.hidden = !passage.hidden;
      btn.setAttribute('aria-expanded', String(!passage.hidden));
    } }, s.label, icon('chevron', 12));
    return { btn, passage };
  });
  return h('li', {}, h('span', { text: p.text }), ' ', pairs.map((x) => x.btn), pairs.map((x) => x.passage));
}

function figure(key, f) {
  const imgs = f.files.map((name) => {
    const img = h('img', { alt: f.caption });
    request({ type: 'papers_figure', key, name }).then((r) => { img.src = r.src; }, (e) => { img.replaceWith(h('p', { class: 'err small', text: e.message })); });
    return h('button', { class: 'pr-zoom', title: '放大看', onclick: () => openModal([h('img', { class: 'pr-big', src: img.src, alt: f.caption })], { wide: true }) }, img);
  });
  return h('figure', {}, h('div', { class: `pr-panels${imgs.length > 1 ? ' many' : ''}` }, imgs),
    h('figcaption', {}, f.why ? h('b', { text: f.why }) : null, h('span', { text: f.page ? `第 ${f.page} 页。${f.caption}` : f.caption })));
}
