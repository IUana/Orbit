// 我的画像页（D76）。壳管四样：今天的场景、重点清单（profile-focus.js，能改）、核心画像写成的一段话、“谁能看到”；其余由各扩展交（D83）：
// ui.part('profile', { order,
//   tab: { id, title, render: () => 节点 },      自己的一个标签页
//   load: (page) => {},                          总览数据到了。要再等别的数据就自己取，取到后调 page.render()
//   today: () => ({ slot, busy, reminders, slotName }),   画进今天的场景，也给别的扩展看：空档 [起, 止]、日程、提醒 [{t, name}]
//   hero: (slot) => ({ title, sub, actions }),   场景里的那句话，第一个有话说的扩展说了算
//   phrases: () => ({ lead, max, items: [...] }),  接在核心画像后面的一句，每个短语点开看原文和来源
//   brief: () => 节点,                           总览最下面的一小块
//   note: 一句话 })                              “谁能看到”里的补充说明
// page 就是下面的 page 对象。除了重点清单，按钮只做两件事：跳到别的页，或把一句话填进输入框由用户自己发。
// 画像原文、知识点标题、原话一律 textContent。
import { $, h, icon } from './dom.js';
import { onExtensions, parts } from './extensions.js';
import { request } from './gw.js';
import { restartGateway } from './settings.js';
import { focusBlock } from './profile-focus.js';
import { btn, head, link, muted, tip, toMemory } from './profile-kit.js';
import { drawScene, hhmm } from './profile-scene.js';
import { draftInChat, openPage } from './sidebar.js';

const PROFILE_SHOWN = 6;
const FOCUS_SHOWN = 3;

const mine = () => parts('profile');
const tabs = () => [{ id: 'overview', title: '总览', render: overview }, ...mine().map((p) => p.tab).filter(Boolean), { id: 'share', title: '谁能看到', render: share }];
const view = { tab: 'overview', phrase: null, more: false };
let data = null;
let seq = 0;                          // 页面反复刷新时，只认最后一次请求的结果
let resize = null;

export const page = {
  get data() { return data; },
  get seq() { return seq; },
  go,
  // 只有总览和自己的标签页会用到后来才取到的数据，别处不重画
  render: (tab) => { if (!tab || view.tab === 'overview' || view.tab === tab) render(); },
  // 时间戳换成“今天起第几天、几点”：以网关给的 now / hour 为准，不用本机时区（D50）
  hourOf: (ts) => (((ts - dayStart()) % 86400) + 86400) % 86400 / 3600,
  dateOf(ts) {
    const n = Math.floor((ts - dayStart()) / 86400);
    const [y, m, d] = data.today.split('-').map(Number);
    return new Date(Date.UTC(y, m - 1, d + n)).toISOString().slice(0, 10);
  },
  quietFrom() { const [a, b] = data.quiet[0].split(':').map(Number); const t = a + b / 60; return t >= 12 ? t : null; },
  today: () => Object.assign({ hour: data.hour, quietFrom: page.quietFrom(), slot: null, busy: [], reminders: [], slotName: '空着' }, ...mine().map((p) => p.today?.())),
};
const dayStart = () => data.now - data.hour * 3600;

// 出错就写在本页，别只在对话页冒一行；网关还是旧进程时（刚更新过）给一个重启按钮
export async function loadProfile() {
  const own = ++seq;
  let res;
  try {
    res = await request({ type: 'profile_overview' }, 15000);
  } catch (e) {
    if (own === seq) {
      $('#profile-tabs').replaceChildren();
      $('#profile-body').replaceChildren(h('div', { class: 'pf-empty' }, h('p', { text: e.message }),
        btn('重启网关', () => restartGateway().then(loadProfile))));
    }
    return;
  }
  if (own !== seq) return;
  data = res;
  for (const p of mine()) p.load?.(page);
  render();
}

// 顶栏摘要点进来：直接落在对应的那一栏（D78）
export function openProfile(tab) {
  view.tab = tab || 'overview';
  openPage('profile');
}

function go(tab) {
  view.tab = tab;
  render();
  $('#page-profile .page-inner').scrollTop = 0;
}

function render() {
  tip(null, '');
  const all = tabs();
  const cur = all.find((t) => t.id === view.tab) || all[0];
  $('#profile-tabs').replaceChildren(...all.map((t) => h('button', {
    class: t === cur ? 'on' : '', 'aria-current': t === cur ? 'page' : null, text: t.title, onclick: () => go(t.id) })));
  const body = $('#profile-body');
  resize?.disconnect();
  body.replaceChildren(...[cur.render()].flat().filter(Boolean));
  const scene = $('.pf-scene', body);
  if (scene) {
    const draw = () => drawScene(scene, page.today());
    let w = scene.clientWidth;
    draw();
    resize = new ResizeObserver(() => { if (scene.clientWidth && scene.clientWidth !== w) { w = scene.clientWidth; draw(); } });
    resize.observe(scene);
  }
}

// ---------- 总览 ----------
function hero() {
  const { slot } = page.today();
  for (const p of mine()) {
    const c = p.hero?.(slot);
    if (c) return c;
  }
  return { title: page.slotTitle(slot) || ['今天'], actions: [] };
}
// 场景里说空档的那半句：空档已经开始了就说“现在到”
page.slotTitle = (slot) => slot && (slot[0] <= data.hour + 0.1 ? [`现在到 ${hhmm(slot[1])}`, '有空'] : [`今晚 ${hhmm(slot[0])} 到 ${hhmm(slot[1])}`, '有空']);

function overview() {
  const c = hero();
  const briefs = mine().map((p) => p.brief?.()).filter(Boolean);
  return [
    h('section', { class: 'pf-scene' }, h('div', { class: 'pf-copy' },
      h('h2', { class: 'pf-serif' }, c.title.map((t) => h('span', { text: t }))),
      c.sub ? h('p', { text: c.sub }) : null, h('div', { class: 'pf-row' }, c.actions))),
    data.focus ? focusBlock(data, render) : null,
    portrait(),
    briefs.length ? h('div', { class: 'pf-two' }, briefs) : null,
  ];
}

const BLOCKS = {                      // [名字, 什么时候带上]
  user_profile: ['关于你', '每次对话都会带上。'],
  study_profile: ['学习画像', '说到学习的事才会带上。'],
  life_profile: ['生活画像', '说到生活的事才会带上。'],
  current_focus: ['最近的重心', '每次对话都会带上。'],
  proactive_prefs: ['配合方式', '每次对话都会带上。'],
};

// 画像写成一段话：每个短语是代码从原文截的开头一句，点开看原文、来源、谁能用
function corePhrase(r) {
  return { id: r.id, side: { study_profile: 'study', life_profile: 'life' }[r.block] || 'all', text: r.text, title: BLOCKS[r.block][0],
    full: r.full, source: r.date ? `核心画像，记于 ${r.date}` : '核心画像', scope: BLOCKS[r.block][1],
    act: [['改这条', () => draftInChat(`把我的画像里这条改一下：「${r.text}」。改成：`)], ['去记忆页看', () => toMemory('关于我')]] };
}

function portrait() {
  const { core } = data;
  const about = [...core.user_profile, ...core.study_profile, ...core.life_profile, ...core.proactive_prefs].sort((a, b) => a.setup - b.setup).map(corePhrase);
  const focus = data.focus ? [] : core.current_focus.map(corePhrase);          // 有清单的在上面单独一块；没有的是旧网关
  const more = mine().map((p) => p.phrases?.()).filter((x) => x?.items.length);
  const all = new Map([about, focus, ...more.map((x) => x.items)].flat().map((x) => [x.id, x]));
  if (!all.size) {
    return h('section', { class: 'pf-empty' }, h('p', { text: '它还不了解你。做一次简单的自我介绍，之后每次对话都会带上。' }),
      btn('介绍一下自己', () => draftInChat('/profile init')));
  }
  if (!all.has(view.phrase)) view.phrase = all.keys().next().value;
  const pick = (id) => { view.phrase = id; render(); $('.pf-phrase.on')?.focus({ preventScroll: true }); };
  const p = (x) => h('span', { role: 'button', tabindex: 0, class: `pf-phrase ${x.side}${x.id === view.phrase ? ' on' : ''}`,
    'aria-pressed': String(x.id === view.phrase), text: x.text, onclick: () => pick(x.id),
    onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(x.id); } } });
  const line = (lead, list) => (list.length ? h('p', {}, lead, list.flatMap((x, i) => [i ? '；' : null, p(x)]), '。') : null);
  const cut = (list, n) => (view.more ? list : list.slice(0, n));
  const hidden = Math.max(0, about.length - PROFILE_SHOWN) + Math.max(0, focus.length - FOCUS_SHOWN);
  const cur = all.get(view.phrase);
  return h('section', { class: 'pf-portrait' },
    h('div', { class: 'pf-prose pf-serif' },
      line('你', cut(about, PROFILE_SHOWN)), line('最近，', cut(focus, FOCUS_SHOWN)), more.map((x) => line(x.lead, x.items.slice(0, x.max))),
      h('div', { class: 'pf-legend' },
        [['all', '通用'], ['study', '学习'], ['life', '生活']].map(([k, t]) => h('span', {}, h('i', { class: `pf-rule ${k}` }), t)),
        hidden || view.more ? link(view.more ? '收起' : `还有 ${hidden} 条`, () => { view.more = !view.more; render(); }) : null)),
    h('aside', { class: `pf-margin ${cur.side}` },
      h('h3', { text: cur.title }),
      cur.quote ? h('blockquote', { class: 'pf-serif', text: `“${cur.quote}”` }) : null,
      cur.quote && cur.full.includes(cur.quote) ? null : h('p', { class: 'full', text: cur.full }),
      muted(cur.source), h('p', { class: 'small', text: cur.scope }),
      h('div', { class: 'pf-row' }, cur.act.map(([t, fn], i) => (i ? link(t, fn) : btn(t, fn))))));
}

// ---------- 谁能看到 ----------
function share() {
  const v = data.visibility;
  const ids = Object.keys(v.spaces);
  const how = { always: '每次都带', main: '挑相关的', few: `最多 ${v.quota.few} 条`, none: '不带' };
  return h('div', { class: 'pf-two wide first' },
    h('section', {}, h('table', { class: 'pf-sees' },
      h('thead', {}, h('tr', {}, h('th', { scope: 'col', text: '你说的这句话' }), ids.map((k) => h('th', { scope: 'col', text: `在说${v.spaces[k]}` })))),
      h('tbody', {}, v.rows.map((r) => h('tr', {}, h('th', { scope: 'row' }, r.name, h('small', { class: 'muted', text: r.count })),
        ids.map((k) => h('td', { class: r.how[k], text: how[r.how[k]] })))))),
    muted(`每句话以哪边为主，由代码按这句话和两边记忆有多像来判断，不用你切换。主边和通用合起来最多 ${v.quota.main} 条；两边都相关就各带一些。`),
    mine().map((p) => (p.note ? muted(p.note) : null)),
    muted('分错了可以在记忆页改，下一句话就按新的来。')),
    h('section', {}, head('每次都带着的原文', link('去记忆页', () => toMemory('关于我'))),
      h('div', { class: 'pf-sent' }, ['user_profile', 'current_focus', 'proactive_prefs'].map((k) => (data.core[k].length ? [
        h('h4', { text: BLOCKS[k][0] }),
        h('ul', {}, data.core[k].map((r) => h('li', { text: r.full })))] : null))),
      muted('聊学习、聊生活都会带着这些。不想每次都带着的，在对话里说一声就能删掉。')));
}

$('#profile-refresh').replaceChildren(icon('refresh', 15), '刷新');
$('#profile-refresh').addEventListener('click', loadProfile);
onExtensions(() => { if (data && $('#page-profile').classList.contains('active')) loadProfile(); });
