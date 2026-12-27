// 动态页（D84）：后台写好的短文，新的在上。不提醒、没有红点，用户想看时自己点开。
// 标题、正文、来源名都来自外部内容，一律 textContent；能打开网页的只有写着域名的“原文”按钮（ui.js 的 sourceButton）。
import { $, closeModal, draftInChat, h, icon, openModal, openPage, request, sourceButton, when } from '/js/ui.js';
import { ago, fromLine, kindOf, seenLine, trial } from './view.js';

let data = null;
let poll = null;
let watcher = null;
let queued = new Set();       // 滚到过、还没告诉网关的
let draft = null;             // 面板里写了还没存的主旨：点别的按钮重画时不能丢

export const page = {
  id: 'feed', title: '动态', icon: 'news', order: 5, load,
  head: [h('span', { id: 'feed-msg', class: 'flash' }),
    h('button', { class: 'icon-btn', title: '想看什么、少看什么', 'aria-label': '想看什么、少看什么', onclick: () => { draft = null; panel(); } }, icon('sliders', 19))],
  body: [h('div', { id: 'feed-list' }, h('p', { class: 'empty', text: '加载中…' }))],
};

const scroller = () => $('#page-feed .page-inner');
const isOpen = () => $('#page-feed').classList.contains('active');

async function load() {
  data = await request({ type: 'feed_overview' });
  render();
  wait();
}

// 正在写就隔几秒看一眼；页面关了就停，下次打开会重新取
function wait() {
  clearTimeout(poll);
  if (!data.writing) return;
  poll = setTimeout(async () => {
    if (!isOpen()) return;
    try {
      const old = new Set(data.posts.map((p) => p.id));
      data = await request({ type: 'feed_overview' });
      const n = data.posts.filter((p) => !old.has(p.id)).length;
      if (data.writing) { wait(); return; }
      if (n && scroller().scrollTop > 60) flash(`写好了 ${n} 条新的，点“刷新”看`);      // 正往下看着，不把内容顶走
      else render();
      if (data.error) flash(data.error, true);
      else if (!n) flash('看过一遍了，这会儿没有值得写的');
    } catch (e) { flash(e.message, true); }
  }, 4000);
}

function flash(text, error = false) {
  const el = $('#feed-msg');
  el.className = error ? 'flash err' : 'flash';
  el.textContent = text || '';
  clearTimeout(flash.t);
  flash.t = setTimeout(() => { el.textContent = ''; }, 8000);
}

function render() {
  const line = seenLine(data.posts);
  const nodes = data.posts.flatMap((p, i) => [i === line ? h('div', { class: 'feed-line' }, h('span', { text: '上次看到这里' })) : null, post(p)]);
  if (data.writing) nodes.unshift(h('p', { class: 'feed-note', text: data.posts.length ? '正在写新的一批…' : '正在写第一批，一般一两分钟就好…' }));
  else if (data.error) nodes.unshift(h('p', { class: 'feed-note err', text: `上一批没写成：${data.error}` }));
  else if (!data.posts.length) nodes.push(h('p', { class: 'feed-note', text: `还没有动态。每天 ${data.times.join('、')} 各写一批，也可以点右上角的调节按钮现在写一批。` }));
  if (!data.focus.text && data.posts.length) nodes.unshift(h('p', { class: 'feed-note' }, h('span', { text: data.focus.profile.length
    ? `现在按画像里的关注主题挑：${data.focus.profile.slice(0, 4).join('、')}。` : '还不知道你想看什么，现在只挑大家都在看的。' }),
  h('button', { class: 'link', text: '写一段想看什么', onclick: () => { draft = null; panel(); } })));
  $('#feed-list').replaceChildren(...nodes.filter(Boolean));
  watch();
}

// ---------------- 一条动态 ----------------
function post(p) {
  const [ic, name] = kindOf(p.kind);
  const el = h('article', { class: 'feed-post', dataset: { id: p.id } });
  const whyBox = h('p', { class: 'feed-why', hidden: true, text: `为什么给你看：${p.why}。` });
  const acts = h('div', { class: 'feed-acts' });
  const like = h('button', { class: `feed-act heart${p.liked ? ' on' : ''}`, title: '喜欢', 'aria-label': '喜欢', 'aria-pressed': String(p.liked), onclick: async () => {
    if (!await act(p, p.liked ? 'unlike' : 'like')) return;
    p.liked = !p.liked;
    like.classList.toggle('on', p.liked);
    like.setAttribute('aria-pressed', String(p.liked));
  } }, icon('heart', 18));
  const opened = () => act(p, 'open');
  acts.append(like,
    h('button', { class: 'feed-act', title: '在对话里聊这条，Orbit 会先去读一遍原文', onclick: () => draftInChat(`聊聊动态 #${p.id}：`, p.title) }, icon('chat', 17), h('span', { text: '讨论' })),
    h('button', { class: 'feed-act', onclick: () => choose(p, el, acts) }, icon('eyeoff', 17), h('span', { text: '少看' })),
    sourceButton(p.url, { onopen: opened }));
  el.append(
    h('div', { class: 'feed-icon', title: name }, icon(ic, 21)),
    h('div', { class: 'feed-main' },
      h('div', { class: 'feed-top' }, h('h2', { text: p.title }),
        h('span', { class: 'feed-time', title: `写于 ${when(p.created)}`, text: ago(p.created, Date.now() / 1000, when) }),
        h('button', { class: 'icon-btn small', title: '更多', 'aria-label': '更多', 'aria-haspopup': 'menu', onclick: (e) => menu(e.currentTarget, p, el, whyBox) }, icon('more', 18))),
      h('p', { class: 'feed-body', text: p.body }),
      h('p', { class: 'feed-from', text: fromLine(p, when) }),
      p.more.length ? h('div', { class: 'feed-more' }, h('span', { text: p.kind === 'hot' ? '讨论' : '同一件事' }), p.more.map((m) => sourceButton(m.url, { label: '', onopen: opened }))) : null,
      whyBox, acts));
  return el;
}

async function act(p, what, reason) {
  try {
    data.less = (await request({ type: 'feed_act', id: p.id, act: what, reason })).less;
    return true;
  } catch (e) { flash(e.message, true); return false; }
}

// 少看：点了再选原因，选完收成一行，当场能撤
function choose(p, el, acts) {
  const pickReason = (reason, text) => async () => { if (await act(p, 'less', reason)) fold(el, text, () => act(p, 'unless')); };
  const row = h('div', { class: 'feed-acts choose' },
    h('span', { class: 'muted small', text: '少看什么？' }),
    p.topic ? h('button', { class: 'btn small', text: `“${p.topic}”这类话题`, onclick: pickReason('topic', `以后少写“${p.topic}”`) }) : null,
    h('button', { class: 'btn small', text: `${p.author} 的内容`, onclick: pickReason('author', `以后少写 ${p.author} 的内容`) }),
    h('button', { class: 'btn small', text: '只是这条不好', onclick: pickReason('post', '收起了这一条') }),
    h('button', { class: 'btn ghost small', text: '算了', onclick: () => row.replaceWith(acts) }));
  acts.replaceWith(row);
  row.querySelector('button').focus();
}

function fold(el, text, undo) {
  const line = h('div', { class: 'feed-folded' }, h('span', { text }),
    h('button', { class: 'btn ghost small', onclick: async () => { if (await undo()) line.replaceWith(el); } }, icon('undo', 14), '撤销'));
  el.replaceWith(line);
}

function menu(btn, p, el, whyBox) {
  const open = document.querySelector('.feed-menu');
  open?.close();
  if (open?.parentElement === btn.parentElement) return;
  const item = (text, ic, fn) => h('button', { class: 'item', role: 'menuitem', onclick: () => { box.close(); fn(); } }, icon(ic, 16), h('span', { text }));
  const box = h('div', { class: 'pop feed-menu', role: 'menu' },
    item(whyBox.hidden ? '为什么给我看' : '收起原因', 'eye', () => { whyBox.hidden = !whyBox.hidden; }),
    item('删除', 'x', async () => { if (await act(p, 'delete')) fold(el, '删掉了一条动态', () => act(p, 'undelete')); }));
  const outside = (e) => { if (!box.contains(e.target) && !btn.contains(e.target)) box.close(); };
  const esc = (e) => { if (e.key === 'Escape') { box.close(); btn.focus(); } };
  box.close = () => { box.remove(); document.removeEventListener('click', outside, true); document.removeEventListener('keydown', esc); };
  document.addEventListener('click', outside, true);
  document.addEventListener('keydown', esc);
  btn.parentElement.append(box);
  box.querySelector('button').focus();
}

// ---------------- 看没看过：露出大半才算 ----------------
function watch() {
  watcher?.disconnect();
  watcher = new IntersectionObserver((rows) => {
    for (const r of rows) if (r.isIntersecting) { queued.add(+r.target.dataset.id); watcher.unobserve(r.target); }
    clearTimeout(watch.t);
    watch.t = setTimeout(() => {
      if (!queued.size) return;
      request({ type: 'feed_seen', ids: [...queued] }).catch(() => {});
      queued = new Set();
    }, 800);
  }, { root: scroller(), threshold: 0.6 });
  const fresh = new Set(data.posts.filter((p) => p.fresh).map((p) => String(p.id)));
  for (const el of document.querySelectorAll('.feed-post')) if (fresh.has(el.dataset.id)) watcher.observe(el);
}

// ---------------- 右上角：想看什么、少看什么 ----------------
const block = (title, ...kids) => h('section', { class: 'feed-set' }, h('h4', { text: title }), ...kids);
const chip = (text, sub, onclick) => h('button', { class: 'btn small feed-chip', title: '点一下去掉', onclick }, h('span', { text }), sub ? h('small', { text: sub }) : null, icon('x', 13));
const note = (text) => h('p', { class: 'muted small', text });
const names = (t) => t.terms.filter((x) => x.toLowerCase() !== t.name.toLowerCase()).join(' / ');

async function save(change) {
  data.focus = (await request({ type: 'feed_focus', text: data.focus.text, topics: data.focus.topics, avoid: data.focus.avoid, ...change })).focus;
}

function panel(message = '', error = false) {
  if (!data) return;
  const f = data.focus;
  const say = h('p', { class: error ? 'small flash err' : 'small flash', role: 'status', text: message });
  const guard = (fn) => async () => { try { await fn(); } catch (e) { say.className = 'small flash err'; say.textContent = e.message; } };
  const text = h('textarea', { rows: 3, maxlength: 600, 'aria-label': '想看什么', oninput: () => { draft = text.value; },
    placeholder: '用大白话写。比如：我在做智能体安全，想看提示注入、模型评测和 Claude Code 的新玩法，不想看融资新闻' });
  text.value = draft ?? (f.text || (f.profile.length ? `想看：${f.profile.join('、')}` : ''));
  const store = h('button', { class: 'btn primary small', text: '保存', onclick: async () => {
    store.disabled = true;
    say.className = 'small flash';
    say.textContent = '正在拆成话题…';
    try {
      const got = await request({ type: 'feed_split', text: text.value });
      await save({ text: text.value, topics: got.topics, avoid: got.avoid });
      draft = null;
      panel(text.value.trim() ? '存好了，从下一批开始按这些话题挑。拆得不对可以直接去掉或补上。' : '清空了，回到按画像里的关注主题挑。');
    } catch (e) { store.disabled = false; say.className = 'small flash err'; say.textContent = e.message; }
  } });
  const add = h('input', { type: 'text', maxlength: 40, placeholder: '补一个话题，回车', 'aria-label': '补一个话题', onkeydown: async (e) => {
    if (e.key !== 'Enter' || e.isComposing || !add.value.trim()) return;
    add.disabled = true;
    try {
      const got = await request({ type: 'feed_split', text: `想看${add.value.trim()}` });
      await save({ topics: [...f.topics, ...got.topics] });
      panel();
    } catch (err) { add.disabled = false; say.className = 'small flash err'; say.textContent = err.message; }
  } });
  const drop = (key, t) => guard(async () => { await save({ [key]: f[key].filter((x) => x.name !== t.name) }); panel(); });
  const less = (title, key, none) => block(title, data.less[key].length
    ? h('div', { class: 'feed-chips' }, data.less[key].map((v) => chip(v, '', guard(async () => {
      data.less = (await request({ type: 'feed_unless', group: key, value: v })).less; panel(); load();
    })))) : note(none));
  openModal([
    h('h3', { text: '动态怎么写' }),
    note(`每天 ${data.times.join('、')} 各写一批，每批最多 4 条，没有值得写的就不写。${data.last ? `上一批写于${when(data.last)}。` : ''}`
      + `${data.failed.length ? `这几个来源没取到：${data.failed.join('、')}。` : ''}`),
    block('想看什么', text, h('div', { class: 'feed-save' }, say, store),
      f.topics.length || f.text ? h('div', { class: 'feed-chips' }, f.topics.map((t) => chip(t.name, names(t), drop('topics', t))), add) : null,
      f.avoid.length ? h('div', { class: 'feed-chips' }, h('span', { class: 'muted small', text: '不想看' }), f.avoid.map((t) => chip(t.name, names(t), drop('avoid', t)))) : null),
    f.goals.length ? block('来自你的目标', f.goals.map((g) => h('label', { class: 'feed-goal' },
      h('span', { class: 'switch-wrap' }, h('input', { type: 'checkbox', checked: g.on, onchange: guard(async () => {
        data.focus = (await request({ type: 'feed_goal', id: g.id, on: !g.on })).focus; panel();
      }) }), h('span', { class: 'track' })),
      h('span', {}, h('b', { text: g.term ? `${g.name} · ${g.term}` : '写下一批时取一个宽泛的词' }), h('small', { text: g.title }))))) : null,
    note('每天最多一条近 30 天热议：拿上面的英文词去 Hacker News 搜。发出去的只有这些词，不发你写的原文和目标内容。'),
    note('每天最多一条 GitHub 本周涨星多的项目：每天读一次它的趋势页，不带任何你的信息；疑似刷星的不写。'),
    less('少看的话题', 'topics', '还没有。在一条动态下面点“少看”，选话题就会记到这里。'),
    less('少看的来源', 'authors', '还没有。'),
    block('挑得准不准', note(trial(data.stats))),
    h('div', { class: 'row-end' },
      h('button', { class: 'btn ghost', text: '改来源', title: '设置页的 feed.toml', onclick: () => { closeModal(); openPage('settings'); } }),
      h('button', { class: 'btn ghost', text: '关闭', onclick: () => { closeModal(); render(); } }),
      h('button', { class: 'btn', text: data.writing ? '正在写…' : '现在写一批', disabled: data.writing, onclick: async () => {
        closeModal();
        try { await request({ type: 'feed_write' }); data.writing = true; render(); wait(); } catch (e) { flash(e.message, true); }
      } })),
  ].filter(Boolean), { wide: true });
}
