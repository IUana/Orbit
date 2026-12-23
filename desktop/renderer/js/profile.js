// 我的画像页（D76，第一版只读）：总览 / 学习 / 生活 / 谁能看到。
// 按钮只做两件事：跳到别的页，或把一句话填进输入框由用户自己发。画像原文、知识点标题、原话一律 textContent。
import { $, h, icon, when } from './dom.js';
import { request } from './gw.js';
import { focusMemory } from './memory.js';
import { closeModal, openModal } from './modal.js';
import { restartGateway } from './settings.js';
import { drawScene, forgettingCurve, hhmm, retentionAt } from './profile-scene.js';
import { draftInChat, openPage } from './sidebar.js';

const TABS = [['overview', '总览'], ['study', '学习'], ['life', '生活'], ['share', '谁能看到']];
const LEVELS = ['还没验证', '能复述', '能解释', '能应用'];
const TARGET_R = 0.7;                 // 和 vault/mastery.py 的复习线一致
const PASS_LEVEL = 2;
const STATES = {
  wrong: ['需要纠正', 'hot'], verify: ['等待复验', 'wait'], due: ['该复习了', 'hot'],
  ok: ['达标', 'done'], learning: ['在学', ''], new: ['还没开始', ''],
};
const REPAIR = ['需要纠正', '讲过或答对过', '隔一天，新题再答对', '去掉这条'];
const QTYPE = { recall: '复述题', explain: '解释题', apply: '应用题', transfer: '迁移题' };
const RESULT = { correct: '答对', partial: '答对一部分', incorrect: '答错' };
const GRADE = { again: '没答上来', hard: '勉强想起来', good: '答对', easy: '轻松答对' };
const WEEKDAY = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const NO_STEPS = '这条路径没有步骤，多半是旧版本存下的。在对话里重新说一遍想学什么，就能排出新的。';
const PROFILE_SHOWN = 6;
const FOCUS_SHOWN = 3;

const view = { tab: 'overview', group: null, spot: null, phrase: null, more: false };
let data = null;
let cal = null;                       // null = 还没取到；取到后是 {configured, days, error?}
let seq = 0;                          // 页面反复刷新时，只认最后一次请求的结果
let resize = null;

// 出错就写在本页，别只在对话页冒一行；网关还是旧进程时（刚更新过）给一个重启按钮
export async function loadProfile() {
  const mine = ++seq;
  let res;
  try {
    res = await request({ type: 'profile_overview' }, 15000);
  } catch (e) {
    if (mine === seq) {
      $('#profile-tabs').replaceChildren();
      $('#profile-body').replaceChildren(h('div', { class: 'pf-empty' }, h('p', { text: e.message }),
        btn('重启网关', () => restartGateway().then(loadProfile))));
    }
    return;
  }
  if (mine !== seq) return;
  data = res;
  cal = res.calendar ? null : { configured: false, days: [] };
  render();
  if (!res.calendar) return;
  let got;
  try {
    got = await request({ type: 'profile_calendar' }, 90000);
  } catch (e) {
    got = { configured: true, error: e.message, days: [] };
  }
  if (mine !== seq) return;
  cal = got;
  if (view.tab === 'overview' || view.tab === 'life') render();
}

// ---------- 小工具 ----------
const pct = (v) => `${Math.round(v * 100)}%`;
const day = (ts) => when(ts).replace(/ \d\d:\d\d$/, '');
const agoDays = (sp) => Math.max(0, (data.now - sp.last_review) / 86400);
const justNow = (sp) => agoDays(sp) < 1 / 24;          // 刚答完 R 会回到 1，显示“记得 100%”会误导（D76 ③）
const btn = (text, onclick, cls = 'btn small') => h('button', { class: cls, onclick, text });
const link = (text, onclick) => btn(text, onclick, 'pf-link');
const head = (title, ...right) => h('div', { class: 'pf-head' }, h('h3', { text: title }), ...right);
const muted = (text) => h('p', { class: 'muted small', text });

function remembered(sp) {
  if (sp.retention === null) return '';
  return justNow(sp) ? '，刚练过' : `，还记得 ${pct(sp.retention)}`;
}

function tip(e, text) {
  let el = $('#pf-tip');
  if (!el) { el = h('div', { id: 'pf-tip' }); document.body.append(el); }
  el.hidden = !text;
  if (!text) return;
  el.textContent = text;
  el.style.left = `${Math.max(8, Math.min(innerWidth - el.offsetWidth - 12, e.clientX + 14))}px`;
  el.style.top = `${Math.max(8, e.clientY - el.offsetHeight - 12)}px`;
}

// 顶栏摘要点进来：直接落在对应的那一栏（D78）
export function openProfile(tab) {
  view.tab = TABS.some(([id]) => id === tab) ? tab : 'overview';
  openPage('profile');
}

function go(tab) {
  view.tab = tab;
  render();
  $('#page-profile .page-inner').scrollTop = 0;
}

function openSpot(id) {
  view.spot = id;
  view.group = data.study.groups.find((g) => g.spots.some((s) => s.id === id))?.id ?? null;
  go('study');
}

function toMemory(tab) {
  openPage('memory');
  if (tab) setTimeout(() => [...document.querySelectorAll('#memory-tools .segmented button')].find((b) => b.textContent.startsWith(tab))?.click(), 400);
}

function render() {
  tip(null, '');
  $('#profile-tabs').replaceChildren(...TABS.map(([id, label]) => h('button', {
    class: id === view.tab ? 'on' : '', 'aria-current': id === view.tab ? 'page' : null, text: label, onclick: () => go(id) })));
  const body = $('#profile-body');
  resize?.disconnect();
  body.replaceChildren(...[{ overview, study, life, share }[view.tab]()].flat().filter(Boolean));
  const scene = $('.pf-scene', body);
  if (scene) {
    const draw = () => drawScene(scene, today());
    let w = scene.clientWidth;
    draw();
    resize = new ResizeObserver(() => { if (scene.clientWidth && scene.clientWidth !== w) { w = scene.clientWidth; draw(); } });
    resize.observe(scene);
  }
}

// ---------- 总览 ----------
const quietFrom = () => { const [a, b] = data.quiet[0].split(':').map(Number); const t = a + b / 60; return t >= 12 ? t : null; };

function today() {
  const d = cal?.days?.[0];
  const key = data.today;
  return {
    hour: data.hour, quietFrom: quietFrom(), slot: d?.slot || null, study: Boolean(data.study?.suggestion), busy: d?.busy || [],
    reminders: data.life.reminders.filter((r) => dateOf(r.at) === key).map((r) => ({ t: hourOf(r.at), name: r.name })),
  };
}

// 时间戳换成“今天起第几天、几点”：以网关给的 now / hour 为准，不用本机时区（D50）
const dayStart = () => data.now - data.hour * 3600;
const hourOf = (ts) => (((ts - dayStart()) % 86400) + 86400) % 86400 / 3600;
function dateOf(ts) {
  const n = Math.floor((ts - dayStart()) / 86400);
  const [y, m, d] = data.today.split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d + n)).toISOString().slice(0, 10);
}

const VERB = { learn: '学', practice: '练', accept: '验收' };

function heroCopy() {
  const sug = data.study?.suggestion;
  const slot = cal?.days?.[0]?.slot;
  const open = slot && slot[0] <= data.hour + 0.1;       // 空档已经开始
  const time = slot ? (open ? `现在到 ${hhmm(slot[1])} 有空` : `今晚 ${hhmm(slot[0])}`) : null;
  if (sug) {
    const what = sug.kind === 'accept' ? `给「${sug.title}」做验收` : `${VERB[sug.kind]}「${sug.title}」`;
    const r = sug.reasons[0];
    return { title: [time ? `${time}，` : '今天可以', what], sub: r ? `${r.title}。${r.text}` : '',
      actions: [btn(sug.kind === 'learn' ? '去学' : sug.kind === 'accept' ? '去验收' : '去练习', () => draftInChat(sug.command), 'btn primary'),
        link('为什么是这个', why)] };
  }
  const title = slot ? (open ? [`现在到 ${hhmm(slot[1])}`, '有空'] : [`今晚 ${hhmm(slot[0])} 到 ${hhmm(slot[1])}`, '有空']) : ['今天没有', '排好的学习'];
  if (!data.study) return { title: slot ? title : ['今天'], sub: '学习助理没有开启，可以在设置里打开。', actions: [btn('去设置', () => openPage('settings'), 'btn primary')] };
  return { title, sub: '还没有学习计划。说一个想弄懂的主题，我会排出学习路径。',
    actions: [btn('规划学习路径', () => draftInChat('/路径 '), 'btn primary')] };
}

function overview() {
  const c = heroCopy();
  return [
    h('section', { class: 'pf-scene' }, h('div', { class: 'pf-copy' },
      h('h2', { class: 'pf-serif' }, c.title.map((t) => h('span', { text: t }))),
      c.sub ? h('p', { text: c.sub }) : null, h('div', { class: 'pf-row' }, c.actions))),
    portrait(),
    h('div', { class: 'pf-two' }, pathBrief(), eveningsBrief()),
  ];
}

function why() {
  const sug = data.study.suggestion;
  const slot = cal?.days?.[0]?.slot;
  openModal([
    h('h2', { class: 'pf-serif', text: `为什么是「${sug.title}」` }),
    h('ol', { class: 'pf-why' }, sug.reasons.map((r) => h('li', { class: 'study' }, h('b', { text: r.title }), h('p', { text: r.text }))),
      slot ? h('li', { class: 'life' }, h('b', { text: '晚上有一段空着' }), h('p', { text: `${hhmm(slot[0])} 到 ${hhmm(slot[1])} 日历上没有安排。` })) : null),
    muted('和早报的学习计划用同一个排序。'),
    h('div', { class: 'row-end' }, btn('知道了', closeModal, 'btn')),
  ]);
}

const BLOCKS = {                      // [名字, 什么时候带上]
  user_profile: ['关于你', '每次对话都会带上。'],
  study_profile: ['学习画像', '说到学习的事才会带上。'],
  life_profile: ['生活画像', '说到生活的事才会带上。'],
  current_focus: ['最近的重心', '每次对话都会带上。'],
  proactive_prefs: ['配合方式', '每次对话都会带上。'],
};

// 画像写成一段话：每个短语是代码从原文截的开头一句，点开看原文、来源、谁能用
function phrases() {
  const out = new Map();
  for (const rows of Object.values(data.core)) {
    for (const r of rows) {
      out.set(r.id, { side: { study_profile: 'study', life_profile: 'life' }[r.block] || 'all', text: r.text, title: BLOCKS[r.block][0],
        full: r.full, source: r.date ? `核心画像，记于 ${r.date}` : '核心画像', scope: BLOCKS[r.block][1],
        act: [['改这条', () => draftInChat(`把我的画像里这条改一下：「${r.text}」。改成：`)], ['去记忆页看', () => toMemory('关于我')]] });
    }
  }
  for (const f of data.life.facts) {
    out.set(`fact:${f.id}`, { side: 'life', text: f.short, title: '生活里记得的事', full: f.text, quote: f.quote,
      source: `记于 ${when(f.created_at)}`, scope: '说到生活的事才会带上；聊学习时最多带两条很相关的。', act: [['去记忆页改', () => focusMemory({ ...f, state: 'active' })]] });
  }
  for (const s of (data.study?.groups || []).flatMap((g) => g.spots)) {
    const m = s.misconceptions.find((x) => x.status === 'active' || x.status === 'repairing');
    if (!m) continue;
    out.set(`mis:${m.id}`, { side: 'study', text: m.short, title: m.status === 'active' ? '还没改掉的误解' : '等着复验的误解', full: m.text, quote: m.quote,
      source: `${s.title}，${when(m.created_at)}`, scope: '说到学习的事才会带上。隔一天独立答对新题后会去掉。', act: [['看这个知识点', () => openSpot(s.id)]] });
  }
  return out;
}

function portrait() {
  const all = phrases();
  if (!all.size) {
    return h('section', { class: 'pf-empty' }, h('p', { text: '它还不了解你。做一次简单的自我介绍，之后每次对话都会带上。' }),
      btn('介绍一下自己', () => draftInChat('/profile init')));
  }
  if (!all.has(view.phrase)) view.phrase = all.keys().next().value;
  const pick = (id) => { view.phrase = id; render(); $('.pf-phrase.on')?.focus({ preventScroll: true }); };
  const p = (id) => h('span', { role: 'button', tabindex: 0, class: `pf-phrase ${all.get(id).side}${id === view.phrase ? ' on' : ''}`,
    'aria-pressed': String(id === view.phrase), text: all.get(id).text, onclick: () => pick(id),
    onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(id); } } });
  const join = (ids) => ids.flatMap((id, i) => [i ? '；' : null, p(id)]);
  const about = [...data.core.user_profile, ...data.core.study_profile, ...data.core.life_profile, ...data.core.proactive_prefs].sort((a, b) => a.setup - b.setup).map((r) => r.id);
  const focus = data.core.current_focus.map((r) => r.id);
  const ids = (prefix) => [...all.keys()].filter((k) => k.startsWith(prefix));
  const cut = (list, n) => (view.more ? list : list.slice(0, n));
  const hidden = Math.max(0, about.length - PROFILE_SHOWN) + Math.max(0, focus.length - FOCUS_SHOWN);
  const facts = ids('fact:');
  const wrong = ids('mis:');
  const cur = all.get(view.phrase);
  return h('section', { class: 'pf-portrait' },
    h('div', { class: 'pf-prose pf-serif' },
      about.length ? h('p', {}, '你', join(cut(about, PROFILE_SHOWN)), '。') : null,
      focus.length ? h('p', {}, '最近，', join(cut(focus, FOCUS_SHOWN)), '。') : null,
      wrong.length ? h('p', {}, '学习上还没改过来的：', join(wrong.slice(0, 4)), '。') : null,
      facts.length ? h('p', {}, '生活里，', join(facts.slice(0, 5)), '。') : null,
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

function pathBrief() {
  const groups = data.study?.groups || [];
  const g = groups.find((x) => x.kind !== 'other' && x.spots.length) || groups.find((x) => x.spots.length) || groups[0];
  if (!g) return h('section', {}, head('学习'), h('p', { class: 'muted', text: data.study ? '还没有知识点。学过的东西说一声 /沉淀，就会出现在这里。' : '学习助理没有开启。' }));
  if (!g.spots.length) return h('section', {}, head(g.title), h('p', { class: 'muted', text: NO_STEPS }));
  const shown = g.spots.length > 6 ? around(g.spots, 6) : g.spots;
  const right = g.kind === 'other' ? `${g.total} 个` : `${g.done} / ${g.total} 步达标${g.days_left > 0 ? `，还剩 ${g.days_left} 天` : ''}`;
  return h('section', {}, head(g.title, h('span', { class: 'muted small', text: right })),
    h('ol', { class: `pf-path${g.kind === 'other' ? ' loose' : ''}` }, shown.map((s) => h('li', { class: STATES[s.state][1] }, h('button', { onclick: () => openSpot(s.id) },
      h('span', { class: 'pf-node' }, s.state === 'ok' ? icon('check', 12) : null), h('b', { text: s.title }), h('small', { text: STATES[s.state][0] }))))));
}

// 步骤多时只画当前这步附近的几步
function around(spots, n) {
  const i = Math.max(0, spots.findIndex((s) => s.state !== 'ok'));
  const from = Math.max(0, Math.min(spots.length - n, i - 2));
  return spots.slice(from, from + n);
}

function eveningsBrief() {
  const box = (...c) => h('section', {}, head('这几天晚上的空档', link('看一周', () => go('life'))), ...c);
  if (!cal) return box(muted('正在读日历…'));
  if (!cal.configured) return box(h('p', { class: 'muted', text: '没接日历，看不出哪天有空。' }), h('div', { class: 'pf-row' }, btn('去设置里接上', () => openPage('settings'))));
  if (cal.error) return box(calError());
  const max = Math.max(60, ...cal.days.map((d) => minutes(d.slot)));
  return box(h('div', { class: 'pf-evenings' }, cal.days.map((d, i) => h('div', { class: i ? '' : 'today' },
    h('span', { class: 'n', text: short(minutes(d.slot)) }),
    h('span', { class: 'track' }, h('i', { style: { height: `${(minutes(d.slot) / max) * 100}%` } })),
    h('span', { class: 'muted', text: i ? WEEKDAY[d.weekday] : '今天' })))),
  muted(`18:00 到${quietFrom() ? ` ${data.quiet[0]} ` : '半夜'}之间最长的一段。`));
}
const minutes = (slot) => (slot ? Math.round((slot[1] - slot[0]) * 60) : 0);
const short = (m) => (!m ? '没空' : m < 60 ? `${m} 分` : `${+(m / 60).toFixed(1)} 小时`);
const calError = () => h('p', { class: 'muted', text: '日历没取到，这里先不猜。过一会儿重新打开这个页面再试。' });

// ---------- 学习 ----------
function study() {
  if (!data.study) return h('div', { class: 'pf-empty' }, h('p', { text: '学习助理没有开启，可以在设置里打开。' }), btn('去设置', () => openPage('settings')));
  const groups = data.study.groups;
  if (!groups.length) {
    return h('div', { class: 'pf-empty' }, h('p', { text: '还没有知识点。说一个想弄懂的主题，我会排出学习路径；或者学过的东西说一声 /沉淀。' }),
      btn('规划学习路径', () => draftInChat('/路径 ')));
  }
  const g = groups.find((x) => x.id === view.group) || groups.find((x) => x.spots.length) || groups[0];
  view.group = g.id;
  if (!g.spots.some((s) => s.id === view.spot)) view.spot = (g.spots.find((s) => s.state !== 'ok') || g.spots[0])?.id ?? null;
  const detail = h('article', { class: 'pf-detail' }, muted('加载中…'));
  if (view.spot) fillDetail(detail, view.spot);
  else detail.replaceChildren(h('p', { class: 'muted', text: NO_STEPS }));
  return [
    h('div', { class: 'pf-goal' },
      groups.length > 1 ? h('div', { class: 'segmented' }, groups.map((x) => h('button', { class: x === g ? 'on' : '', text: x.title, title: x.title,
        onclick: () => { view.group = x.id; view.spot = null; render(); } }))) : h('h3', { text: g.title }),
      goalLine(g)),
    h('div', { class: 'pf-explorer' },
      h('div', { class: 'pf-spots' }, g.spots.map((s) => {
        const [t, c] = STATES[s.state];
        return h('button', { class: s.id === view.spot ? 'on' : '', 'aria-current': s.id === view.spot ? 'true' : null, onclick: () => { view.spot = s.id; render(); } },
          h('span', { class: `pf-node ${c}` }, s.state === 'ok' ? icon('check', 12) : null),
          h('span', { class: 'grow' }, h('b', { text: s.title }), h('small', { text: LEVELS[s.level] + remembered(s) })),
          h('span', { class: `pf-state ${c}`, text: t }));
      }), g.total > g.spots.length ? muted(`还有 ${g.total - g.spots.length} 个，在知识库里看。`) : null),
      detail),
  ];
}

function goalLine(g) {
  if (g.kind === 'other') return h('p', { class: 'muted', text: '没有放进学习目标或路径的。' });
  if (g.kind === 'path') return h('p', { class: 'muted', text: `学习路径，${g.done} / ${g.total} 步达标。没设截止日。` });
  const left = g.total - g.done;
  const pace = g.paused ? '已暂停。' : g.path_ok ? '每一步都达标了，还差一道验收题。' : g.overdue ? `已过截止日，还差 ${left} 步。`
    : g.days_left ? `还差 ${left} 步、${g.days_left} 天，每天 ${g.quota} 步${g.quota > g.cap ? '，排不开了' : ''}。` : `还差 ${left} 步。`;
  return h('p', {}, g.deadline ? `${day(g.deadline)}截止。` : '', h('span', { class: 'muted', text: pace }));
}

async function fillDetail(box, id) {
  try {
    const s = await request({ type: 'profile_spot', id });
    if (box.isConnected) box.replaceChildren(...detailNodes(s).filter(Boolean));
  } catch (e) {
    box.replaceChildren(h('p', { class: 'err', text: e.message }));
  }
}

function detailNodes(s) {
  const learn = s.state === 'new';
  const open = s.misconceptions.filter((m) => m.status !== 'suspected');
  const maybe = s.misconceptions.filter((m) => m.status === 'suspected');
  const missing = s.prereqs.filter((p) => !p.ok);
  return [
    h('div', { class: 'pf-head' }, h('h2', { class: 'pf-serif', text: s.title }),
      btn(learn ? '去学' : '去练习', () => draftInChat(learn ? `给我讲讲「${s.title}」，讲完出一道题` : `/测验 ${s.title}`), 'btn primary small')),
    s.focus ? h('p', { class: 'small' }, h('span', { class: 'muted', text: '这一步要学到：' }), s.focus) : null,
    s.note || learn ? null : h('p', { class: 'small muted' }, '还没有笔记。', s.ok ? link('沉淀成笔记', () => draftInChat(`/沉淀 ${s.title}`)) : '学会以后可以沉淀成一篇。'),
    missing.length ? h('p', { class: 'small' }, '先修还没达标：', missing.flatMap((p, i) => [i ? '、' : null, link(p.title, () => openSpot(p.id))])) : null,
    ...open.map((m) => repairBox(m)),
    ...maybe.map((m) => h('p', { class: 'pf-maybe small' }, `聊天里像是有个误解：${m.text}。`, h('span', { class: 'muted', text: '下次测验会先确认，现在不影响达标。' }))),
    h('div', { class: 'pf-measures' },
      h('div', {}, h('h4', { text: '能做到哪一步' }),
        h('div', { class: 'pf-ladder' }, LEVELS.slice(1).map((t, i) => h('span', { class: s.level > i ? 'on' : '', text: t }))),
        muted(s.level === 0 ? (s.retention === null ? '还没有作答记录。' : '上次没答上来，要从头验证。') : s.level < PASS_LEVEL ? '到“能解释”才算达标。' : s.level === PASS_LEVEL ? '达标线是“能解释”；“能应用”要靠做题证明。' : '用应用题或迁移题证明过。')),
      h('div', {}, h('h4', {}, '现在还记得多少', s.retention === null ? null : h('span', { class: `big${justNow(s) ? ' cn' : ''}`, text: justNow(s) ? '刚练过' : pct(s.retention) })),
        s.retention === null ? muted('第一次答题之后才开始估算。') : curve(s))),
    h('h4', { text: '依据' }),
    s.events.length ? h('ul', { class: 'pf-events' }, s.events.map((e) => h('li', {}, h('span', { class: 'muted small', text: `${when(e.ts)}，${describe(e)}` }),
      e.quote ? h('q', { text: e.quote }) : null))) : muted('还没有。答过题、或者在对话里讲过自己的理解之后，会带着原话列在这里。'),
  ];
}

function curve(s) {
  const ago = agoDays(s);
  const text = (d) => day(s.last_review + d * 86400);
  const box = h('div', { class: 'pf-curvebox' });
  const draw = () => box.replaceChildren(forgettingCurve({ half: s.half_life_days, ago, target: TARGET_R, label: text, width: box.clientWidth,
    onMove: (e, d) => tip(e, d === null ? '' : `${text(d)}，大约还记得 ${pct(retentionAt(s.half_life_days, d))}`) }));
  let w = 0;
  new ResizeObserver(() => { if (box.clientWidth && box.clientWidth !== w) { w = box.clientWidth; draw(); } }).observe(box);
  return box;
}

function repairBox(m) {
  const stage = m.status === 'active' ? 0 : m.ready ? 2 : 1;
  return h('div', { class: 'pf-wrong' }, h('b', { text: m.text }), m.quote ? h('q', { text: m.quote }) : null,
    h('ol', {}, REPAIR.map((t, i) => h('li', { class: i < stage ? 'past' : i === stage ? 'now' : '', text: t }))));
}

function describe(e) {
  if (e.qtype) {
    const hints = e.hints ? `用了 ${e.hints} 次提示` : '没用提示';
    return `${QTYPE[e.qtype] || '测验'}，${hints}，${RESULT[e.result] || GRADE[e.grade] || ''}`.replace(/，$/, '');
  }
  const kind = { raw: '对话里说的', review: '复习', note: '手写笔记' }[e.kind] || e.kind;
  return GRADE[e.grade] ? `${kind}，${GRADE[e.grade]}` : kind;
}

// ---------- 生活 ----------
function life() {
  const L = data.life;
  return [
    weekStrip(),
    h('div', { class: 'pf-two wide' },
      h('section', {}, head('生活里它记得的事', link('去记忆页', () => toMemory())),
        L.facts.length ? h('ul', { class: 'pf-facts' }, L.facts.slice(0, 12).map((f) => h('li', {},
          h('button', { onclick: () => focusMemory({ ...f, state: 'active' }), title: '去记忆页看或改' }, h('span', { text: f.text.replace(/^用户的?/, '') })),
          f.quote ? h('q', { text: f.quote }) : null, h('small', { class: 'muted', text: day(f.created_at) }))))
          : h('p', { class: 'muted', text: '还没有。聊到作息、饮食、习惯，会自动归到生活，记在这里。' })),
      h('section', {}, ...ledger(L.ledger), reminders(L.reminders))),
  ];
}

function weekStrip() {
  const A = 7;
  const W = (t) => `${((Math.max(A, t) - A) / (24 - A)) * 100}%`;
  const width = (a, b) => `calc(${((b - Math.max(A, a)) / (24 - A)) * 100}% - 2px)`;
  const block = (cls, a, b, name) => (b > A ? h('i', { class: `blk ${cls}`, style: { left: W(a), width: width(a, b) }, 'aria-label': `${hhmm(a)} 到 ${hhmm(b)}，${name}`, role: 'img',
    onpointermove: (e) => tip(e, `${name}，${hhmm(a)} 到 ${hhmm(b)}`), onpointerleave: (e) => tip(e, '') }) : null);
  const [y, m, d0] = data.today.split('-').map(Number);
  const q = quietFrom();
  const days = Array.from({ length: 7 }, (_, i) => {
    const d = new Date(Date.UTC(y, m - 1, d0 + i));
    const iso = d.toISOString().slice(0, 10);
    const c = cal?.days?.find((x) => x.date === iso);
    return h('div', { class: `day${i ? '' : ' today'}` },
      h('span', { class: 'name' }, i ? WEEKDAY[(d.getUTCDay() + 6) % 7] : '今天', h('small', { text: d.getUTCDate() })),
      h('div', { class: 'lane' }, q !== null ? block('quiet', q, 24, '不主动打扰') : null,
        c?.slot ? block('free', c.slot[0], c.slot[1], '晚上最长的空档') : null,
        (c?.busy || []).map(([a, b]) => block('busy', a, b, '日程')),
        c?.all_day ? h('span', { class: 'allday', text: `${c.all_day} 个全天日程` }) : null,
        data.life.reminders.filter((r) => dateOf(r.at) === iso && hourOf(r.at) >= A).map((r) => h('i', { class: 'pin', style: { left: W(hourOf(r.at)) }, role: 'img', 'aria-label': `${hhmm(hourOf(r.at))}，${r.name}`,
          onpointermove: (e) => tip(e, `${hhmm(hourOf(r.at))}，${r.name}`), onpointerleave: (e) => tip(e, '') })),
        i ? null : h('i', { class: 'now', style: { left: W(data.hour) } })));
  });
  const legend = [cal?.configured && !cal.error ? ['busy', '日程'] : null, cal?.configured && !cal.error ? ['free', '晚上的空档'] : null, ['pin', '提醒'], q !== null ? ['quiet', '不主动打扰'] : null].filter(Boolean);
  const note = !cal ? '正在读日历…' : !cal.configured ? null : cal.error ? '日历没取到，下面只有提醒和安静时段。' : null;
  return h('section', {}, head('接下来一周', h('div', { class: 'pf-legend' }, legend.map(([k, t]) => h('span', {}, h('i', { class: `sw ${k}` }), t)))),
    cal && !cal.configured ? h('p', { class: 'muted small' }, '没接日历，下面只有提醒和安静时段。 ', link('去设置里接上', () => openPage('settings'))) : null,
    note ? muted(note) : null,
    h('div', { class: 'pf-week' }, h('div', { class: 'hours' }, [8, 12, 16, 20, 24].map((t) => h('span', { style: { left: W(t) }, text: `${t}:00` }))), days));
}

function ledger(l) {
  if (!l) return [];
  const money = (v) => Math.round(v).toLocaleString('zh-CN');
  const cny = l.totals.CNY || 0;
  const total = l.budgets.find((b) => b.category === '总');
  const over = total && total.ratio >= 1;
  return [head(`${l.month} 月花销`, l.count ? h('span', { class: 'muted small', text: `${l.count} 笔` }) : null),
    l.count || total ? h('p', { class: 'pf-spend' }, h('span', { class: 'big', text: money(cny) }), h('span', { class: 'muted', text: total ? ` / ${money(total.cap)} 元` : ' 元' })) : muted('这个月还没有记账。说一句“午饭 25”就行。'),
    total ? h('div', { class: `pf-meter${over ? ' over' : ''}`, role: 'img', 'aria-label': `预算用了 ${pct(total.ratio)}` }, h('i', { style: { width: `${Math.min(100, total.ratio * 100)}%` } })) : null,
    over ? h('p', { class: 'small err', text: `超出 ${money(total.spent - total.cap)} 元` }) : null].filter(Boolean);
}

function reminders(rows) {
  return h('div', {}, head('接下来的提醒', link('去任务页', () => openPage('tasks'))),
    rows.length ? h('ul', { class: 'pf-reminders' }, rows.slice(0, 5).map((r) => h('li', {}, h('span', { text: r.name }), h('small', { class: 'muted', text: `${when(r.at)}${r.repeat ? '，重复' : ''}` }))))
      : muted('没有排着的提醒。'));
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
    muted('账目和日历不会自动带进对话；你问到花销、早报算空闲时间时才会去查。'),
    muted('分错了可以在记忆页改，下一句话就按新的来。')),
    h('section', {}, head('每次都带着的原文', link('去记忆页', () => toMemory('关于我'))),
      h('div', { class: 'pf-sent' }, ['user_profile', 'current_focus', 'proactive_prefs'].map((k) => (data.core[k].length ? [
        h('h4', { text: BLOCKS[k][0] }),
        h('ul', {}, data.core[k].map((r) => h('li', { text: r.full })))] : null))),
      muted('聊学习、聊生活都会带着这些。不想每次都带着的，在对话里说一声就能删掉。')));
}

$('#profile-refresh').replaceChildren(icon('refresh', 15), '刷新');
$('#profile-refresh').addEventListener('click', loadProfile);
