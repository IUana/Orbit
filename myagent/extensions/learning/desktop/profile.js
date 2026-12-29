// 画像页里学习的部分：学习标签页、总览里的路径简报、今天学什么、还没改掉的误解。只读，数据是 data.study。
import { btn, day, draftInChat, h, head, hhmm, icon, link, closeModal, muted, openModal, parse, pct, render, request, tip, when } from '/js/ui.js';
import { forgettingCurve } from './curve.js';
import { retentionAt } from './curve-scale.js';

const LEVELS = ['还没验证', '能复述', '能解释', '能应用'];
const TARGET_R = 0.7;                 // 和 mastery.py 的复习线一致
const PASS_LEVEL = 2;
const STATES = {
  wrong: ['需要纠正', 'hot'], verify: ['等待复验', 'wait'], due: ['该复习了', 'hot'],
  ok: ['达标', 'done'], learning: ['在学', ''], new: ['还没开始', ''],
};
const REPAIR = ['需要纠正', '讲过或答对过', '隔一天，新题再答对', '去掉这条'];
const QTYPE = { recall: '复述题', explain: '解释题', apply: '应用题', transfer: '迁移题' };
const RESULT = { correct: '答对', partial: '答对一部分', incorrect: '答错' };
const GRADE = { again: '没答上来', hard: '勉强想起来', good: '答对', easy: '轻松答对' };
const NO_STEPS = '这条路径没有步骤，多半是旧版本存下的。在对话里重新说一遍想学什么，就能排出新的。';
const TEACHING = { true: '管用', false: '没懂' };
const VERB = { learn: '学', practice: '练', accept: '验收' };

const view = { group: null, spot: null };
let page = null;
const S = () => page.data.study;

export const part = {
  order: 10,
  tab: { id: 'study', title: '学习', render: study },
  load: (p) => { page = p; },
  today: () => (S()?.suggestion ? { slotName: '可以学习' } : {}),
  hero, phrases, brief,
};

const agoDays = (sp) => Math.max(0, (page.data.now - sp.last_review) / 86400);
const justNow = (sp) => agoDays(sp) < 1 / 24;          // 刚答完 R 会回到 1，显示“记得 100%”会误导（D76 ③）

function remembered(sp) {
  if (sp.retention === null) return '';
  return justNow(sp) ? '，刚练过' : `，还记得 ${pct(sp.retention)}`;
}

function openSpot(id) {
  view.spot = id;
  view.group = S().groups.find((g) => g.spots.some((s) => s.id === id))?.id ?? null;
  page.go('study');
}

// ---------- 总览里的几样 ----------
function hero(slot) {
  const sug = S()?.suggestion;
  if (!sug) {
    return { title: page.slotTitle(slot) || ['今天没有', '排好的学习'], sub: '还没有学习计划。说一个想弄懂的主题，我会排出学习路径。',
      actions: [btn('规划学习路径', () => draftInChat('/路径 '), 'btn primary')] };
  }
  const open = slot && slot[0] <= page.data.hour + 0.1;       // 空档已经开始
  const time = slot ? (open ? `现在到 ${hhmm(slot[1])} 有空` : `今晚 ${hhmm(slot[0])}`) : null;
  const what = sug.kind === 'accept' ? `给「${sug.title}」做验收` : `${VERB[sug.kind]}「${sug.title}」`;
  const r = sug.reasons[0];
  return { title: [time ? `${time}，` : '今天可以', what], sub: r ? `${r.title}。${r.text}` : '',
    actions: [btn(sug.kind === 'learn' ? '去学' : sug.kind === 'accept' ? '去验收' : '去练习', () => draftInChat(sug.command), 'btn primary'),
      link('为什么是这个', why)] };
}

function why() {
  const sug = S().suggestion;
  const { slot } = page.today();
  openModal([
    h('h2', { class: 'pf-serif', text: `为什么是「${sug.title}」` }),
    h('ol', { class: 'pf-why' }, sug.reasons.map((r) => h('li', { class: 'study' }, h('b', { text: r.title }), h('p', { text: r.text }))),
      slot ? h('li', { class: 'life' }, h('b', { text: '晚上有一段空着' }), h('p', { text: `${hhmm(slot[0])} 到 ${hhmm(slot[1])} 日历上没有安排。` })) : null),
    muted('和早报的今日计划用同一个排序。'),
    h('div', { class: 'row-end' }, btn('知道了', closeModal, 'btn')),
  ]);
}

function phrases() {
  const items = (S()?.groups || []).flatMap((g) => g.spots).flatMap((s) => {
    const m = s.misconceptions.find((x) => x.status === 'active' || x.status === 'repairing');
    return m ? [{ id: `mis:${m.id}`, side: 'study', text: m.short, title: m.status === 'active' ? '还没改掉的误解' : '等着复验的误解', full: m.text, quote: m.quote,
      source: `${s.title}，${when(m.created_at)}`, scope: '说到学习的事才会带上。隔一天独立答对新题后会去掉。', act: [['看这个知识点', () => openSpot(s.id)]] }] : [];
  });
  return { lead: '学习上还没改过来的：', max: 4, items: [...new Map(items.map((x) => [x.id, x])).values()] };      // 一个知识点可能在好几组里
}

function brief() {
  const groups = S()?.groups || [];
  const g = groups.find((x) => x.kind !== 'other' && x.spots.length) || groups.find((x) => x.spots.length) || groups[0];
  if (!g) return h('section', {}, head('学习'), h('p', { class: 'muted', text: '还没有知识点。学过的东西说一声 /沉淀，就会出现在这里。' }));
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

// ---------- 学习标签页 ----------
function study() {
  const { groups } = S();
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
        onclick: () => { view.group = x.id; view.spot = null; page.render(); } }))) : h('h3', { text: g.title }),
      goalLine(g)),
    h('div', { class: 'pf-explorer' },
      h('div', { class: 'pf-spots' }, g.spots.map((s) => {
        const [t, c] = STATES[s.state];
        return h('button', { class: s.id === view.spot ? 'on' : '', 'aria-current': s.id === view.spot ? 'true' : null, onclick: () => { view.spot = s.id; page.render(); } },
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
    s.teaching.length ? h('h4', { text: '怎么讲你听得懂' }) : null,
    s.teaching.length ? h('ul', { class: 'pf-events' }, s.teaching.map((t) => teachingRow(t, s.id))) : null,
    h('h4', { text: '依据' }),
    s.events.length ? h('ul', { class: 'pf-events' }, s.events.map((e) => h('li', {}, h('span', { class: 'muted small', text: `${when(e.ts)}，${describe(e)}` }),
      e.quote ? h('q', { text: e.quote }) : null, e.answer_id ? asked(e) : null))) : muted('还没有。答过题、或者在对话里讲过自己的理解之后，会带着原话列在这里。'),
  ];
}

// 哪种讲法有用（D96）：原话是用户的；没懂时用的是哪种讲法由 Orbit 填，要写明
function teachingRow(t, spot) {
  const by = t.helped ? '' : '，讲法是 Orbit 记的';
  const li = h('li', {}, h('span', { class: 'muted small', text: `${when(t.ts)}，${t.way}${TEACHING[t.helped]}${t.detail ? `（${t.detail}${by}）` : by}` }),
    h('q', { text: t.quote }),
    h('div', { class: 'pf-asked small' }, link('记错了，删掉', async () => {
      try {
        const s = await request({ type: 'teaching_update', id: t.id, spot, action: 'remove' });
        li.closest('.pf-detail')?.replaceChildren(...detailNodes(s).filter(Boolean));
      } catch (e) {
        li.append(h('p', { class: 'err', text: e.message }));
      }
    })));
  return li;
}

// 测验作答：能翻开看当时的题目；判得不对就把命令填进输入框，由用户自己发（D93）
function asked(e) {
  const question = h('div', { class: 'md' });
  if (e.question) question.append(render(parse(e.question)));
  return h('div', { class: 'pf-asked small' }, e.question ? h('details', {}, h('summary', { text: '看题目' }), question) : null,
    link('判得不对？', () => draftInChat(`/测验 记录 ${e.answer_id}`)));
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
    return `${e.probe ? '摸底，' : ''}${QTYPE[e.qtype] || '测验'}，${hints}，${RESULT[e.result] || GRADE[e.grade] || ''}`.replace(/，$/, '');
  }
  const kind = { raw: '对话里说的', review: '复习', note: '手写笔记' }[e.kind] || e.kind;
  return GRADE[e.grade] ? `${kind}，${GRADE[e.grade]}` : kind;
}
