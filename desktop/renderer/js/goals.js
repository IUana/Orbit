// 目标页（D73 ⑰）：左边目标列表，右边详情（研究卡片摘要、待决定的告警、文献对照、决定时间线、运行记录与成本；
// 学习目标是进度、今天的步骤和验收）。按钮是用户亲手点的，等同斜杠命令。论文标题、依据都是外部文字，一律 textContent。
import { $, h, icon, when } from './dom.js';
import { request } from './gw.js';
import { confirmDialog } from './modal.js';

const LEVELS = [['suggest', '仅建议'], ['confirm', '确认后执行'], ['auto', '授权内自动']];
const RUN_TRIGGER = { weekly: '每周', catch_up: '开机补跑', manual: '手动' };
let selected = null;

export async function loadGoals() {
  const res = await request({ type: 'goals_overview' });
  renderList(res);
  if (selected && res.goals.some((g) => g.id === selected)) await openGoal(selected);
  else if (res.goals.length) await openGoal(res.goals[0].id);
  else {
    selected = null;
    $('#goals-detail').replaceChildren(h('div', { class: 'empty' },
      h('p', { text: '还没有目标。在对话里说一句就行，比如：' }),
      h('p', { class: 'muted', text: '“帮我持续关注 LLM 隐私泄露方向的研究”（科研跟踪）' }),
      h('p', { class: 'muted', text: '“下周五前弄懂 RLHF”（学习目标，需要先有一条学习路径）' }),
      h('p', { text: `我会先问一两个问题，再出草稿给你确认。同时最多 ${res.limits.research} 个科研跟踪、${res.limits.learning} 个学习目标。` })));
  }
}

function renderList(res) {
  const list = $('#goals-list');
  if (!res.goals.length) {
    list.replaceChildren(h('p', { class: 'empty', text: '暂无目标' }));
    return;
  }
  list.replaceChildren(...res.goals.map((g) => h('button', {
    class: `goal${g.id === selected ? ' active' : ''}${g.status === 'active' ? '' : ' dim'}`,
    dataset: { id: g.id }, onclick: () => openGoal(g.id),
  },
    h('div', { class: 'goal-top' }, icon(g.template === 'research' ? 'target' : 'study', 16),
      h('span', { class: 'title', text: g.title })),
    h('div', { class: 'spot-meta' },
      h('span', { class: 'pill', text: g.template_label }),
      g.status !== 'active' ? h('span', { class: 'pill', text: g.status_label }) : null,
      g.pending_alerts ? h('span', { class: 'pill bad', text: `待决定 ${g.pending_alerts}` }) : null,
      g.template === 'learning' ? h('span', { class: `pill${g.behind || g.overdue ? ' warn' : ''}`,
        text: g.passed ? '已验收' : g.path_ok ? '待验收' : `${g.done}/${g.total} 步` }) : null,
      g.template === 'research' && g.papers ? h('span', { class: 'pill', text: `文献 ${g.papers}` }) : null))));
}

async function act(msg) {
  try {
    const res = await request(msg);
    flash(res.text);
    renderList(res);
    await openGoal(msg.id);
  } catch (e) {
    flash(e.message, true);
  }
}

function flash(text, error = false) {
  const el = $('#goals-msg');
  el.className = error ? 'flash err' : 'flash';
  el.textContent = text || '';
  clearTimeout(flash.t);
  flash.t = setTimeout(() => { el.textContent = ''; }, 6000);
}

async function openGoal(id) {
  selected = id;
  for (const b of document.querySelectorAll('#goals-list .goal')) b.classList.toggle('active', b.dataset.id === id);
  const box = $('#goals-detail');
  try {
    const g = await request({ type: 'goal_detail', id });
    box.replaceChildren(...header(g), ...(g.template === 'research' ? researchBody(g) : learningBody(g)), ...common(g));
  } catch (e) {
    box.replaceChildren(h('p', { class: 'err', text: e.message }));
  }
}

function header(g) {
  const live = g.status === 'active' || g.status === 'paused';
  const level = h('select', { class: 'level', title: '这个目标的自主档位（实际取目标、工具和全局权限模式里最严的）',
    onchange: (e) => act({ type: 'goal_action', id: g.id, action: 'level', level: e.target.value }) },
  LEVELS.map(([v, label]) => h('option', { value: v, text: label, selected: v === g.level })));
  return [
    h('h2', { class: 'serif', text: g.title }),
    h('div', { class: 'meta' },
      h('span', { class: 'pill', text: g.template_label }),
      h('span', { class: 'pill', text: g.status_label }),
      g.deadline ? h('span', { class: 'muted', text: `截止 ${when(g.deadline)}` }) : null,
      h('span', { class: 'muted', text: `建于 ${when(g.created_at)}` })),
    live ? h('div', { class: 'goal-actions' },
      h('label', { class: 'muted small' }, '自主档位 ', level),
      g.effective_label ? h('span', { class: 'pill warn', text: `全局模式更严，实际：${g.effective_label}` }) : null,
      h('span', { class: 'grow' }),
      g.template === 'research' && g.status === 'active'
        ? h('button', { class: 'btn small', onclick: () => act({ type: 'goal_action', id: g.id, action: 'run' }) }, icon('play', 14), ' 现在跑一轮') : null,
      h('button', { class: 'btn small', onclick: () => act({ type: 'goal_action', id: g.id, action: g.status === 'paused' ? 'resume' : 'pause' }) },
        icon(g.status === 'paused' ? 'play' : 'pause', 14), g.status === 'paused' ? ' 恢复' : ' 暂停'),
      h('button', { class: 'btn ghost small', onclick: async () => {
        if (await confirmDialog('关闭目标', `关闭「${g.title}」？记录都会保留，只是不再跑、不再提醒。`, '关闭')) {
          act({ type: 'goal_action', id: g.id, action: 'close' });
        }
      } }, '关闭')) : null,
  ];
}

function section(title, ic, ...children) {
  return h('section', { class: 'goal-sec' }, h('h4', {}, icon(ic, 15), title), ...children);
}

function researchBody(g) {
  const out = [];
  out.push(h('div', { class: 'kv' },
    h('div', {}, h('span', { class: 'muted', text: '首要目的' }), g.focus || '—'),
    h('div', {}, h('span', { class: 'muted', text: '检索词' }), g.keywords.join('、') || '—'),
    h('div', {}, h('span', { class: 'muted', text: '什么情况打扰你' }), g.alert_on.join('；') || '—')));
  const pending = g.alerts.filter((a) => a.status === 'pending');
  out.push(section(`待决定${pending.length ? `（${pending.length}）` : ''}`, 'bell',
    pending.length ? pending.map((a) => h('div', { class: 'alert-card' },
      h('div', { class: 'muted small', text: `${a.kind} · ${when(a.created_at)}` }),
      h('pre', { class: 'alert-text', text: a.text }),
      h('button', { class: 'btn small', onclick: () => discuss(g, a) }, icon('chat', 14), ' 去对话里决定')))
      : h('p', { class: 'empty', text: '没有待你决定的告警。新告警会在第 3 条主动消息或第二天早报里出现。' })));
  const card = g.card;
  out.push(section('研究卡片', 'book',
    h('div', { class: 'muted small', text: card.path ? `${card.path}${card.owner === 'human' ? ' · 你改过（我只读、只能提议）' : ''}` : '知识库里还没有这张卡片（没配置知识库目录？）' }),
    h('dl', { class: 'card-secs' }, card.sections.map((s) => [h('dt', { text: s.label }), h('dd', { text: s.text || '（待补充）', class: s.text ? '' : 'muted' })]))));
  out.push(section(`文献对照${g.papers.length ? `（最近 ${g.papers.length} 篇）` : ''}`, 'tasks',
    g.papers.length ? h('div', { class: 'papers' }, g.papers.map((p) => h('div', { class: `paper rel-${p.relation_key}` },
      h('div', { class: 'paper-top' }, h('span', { class: 'pill', text: p.relation }), h('span', { class: 'title', text: p.title })),
      p.evidence ? h('div', { class: 'evidence', text: `“${p.evidence}”` }) : null,
      p.note ? h('div', { class: 'muted small', text: p.note }) : null,
      h('div', { class: 'muted small', text: `${p.source} · ${when(p.seen_at)}${p.written ? '' : ' · 还没写进文献表'}` }))))
      : h('p', { class: 'empty', text: '还没有对照过的论文。每周日夜里跑一轮，也可以点“现在跑一轮”。' }),
    g.skipped ? h('p', { class: 'muted small', text: `另有 ${g.skipped} 篇粗筛命中、但没排进细看（每轮最多细看 15 篇）。` }) : null));
  return out;
}

function learningBody(g) {
  const p = g.progress;
  const pct = p.total ? Math.round((p.done / p.total) * 100) : 0;
  const state = p.passed ? '已验收通过' : p.path_ok ? '每一步都达标了，差一道迁移题验收：在对话里发 /测验 ' + g.title
    : p.overdue ? '已过截止日' : `还剩 ${p.days_left} 天，按剩余天数每天 ${p.quota} 步（上限 ${p.cap}）`;
  return [
    section('进度', 'study',
      h('div', { class: 'meta' }, h('span', { text: `${p.done} / ${p.total} 步达标` }),
        p.behind ? h('span', { class: 'pill warn', text: `落后 ${p.behind} 步，已重排` }) : null,
        p.overloaded ? h('span', { class: 'pill warn', text: '排不开，晚间会问你怎么调' }) : null,
        g.skipped_steps ? h('span', { class: 'pill', text: `缩掉 ${g.skipped_steps} 步` }) : null),
      h('div', { class: 'progress' }, h('div', { style: { width: `${pct}%` } })),
      h('p', { class: 'small', text: state }),
      h('div', { class: 'steps' }, g.steps.map((s) => h('span', {
        class: `step${s.ok ? ' ok' : ''}${s.today ? ' today' : ''}`,
        title: `掌握度 L${s.level} · 保持率 ${Math.round(s.retention * 100)}%${s.blocking ? ' · 有未解决的误解' : ''}${s.today ? ' · 今天的计划' : ''}`,
      }, s.ok ? icon('check', 12) : null, s.title)))),
    section('验收', 'check', h('p', { class: 'small', text: g.acceptance || '' }),
      h('p', { class: 'muted small', text: '延期、缩范围、加量：/目标 deadline | skip | cap，或者直接跟我说。' })),
  ];
}

function common(g) {
  const out = [];
  out.push(section('决定时间线', 'clock',
    g.decisions.length ? h('ol', { class: 'timeline' }, g.decisions.map((d) => h('li', { class: `dec st-${d.status}` },
      h('div', {}, h('b', { text: `#${d.id} ` }), d.conclusion),
      h('div', { class: 'muted small', text: `${when(d.created_at)} · ${d.status_label}${d.superseded_by ? ` → #${d.superseded_by}` : ''}`
        + `${d.review_at && (d.status === 'active' || d.status === 'review') ? ` · 复盘 ${when(d.review_at)}` : ''}${d.linked ? '' : ' · 未挂目标'}` }),
      d.reasons.length ? h('div', { class: 'small', text: `理由：${d.reasons.join('；')}` }) : null,
      d.premises.length ? h('div', { class: 'small', text: `前提：${d.premises.join('；')}` }) : null)))
      : h('p', { class: 'empty', text: '还没有记下的决定。你说“先不做 A，因为……”时我会提议记下来。' })));
  const w = g.week;
  out.push(section('运行记录', 'refresh',
    h('p', { class: 'muted small', text: `最近 7 天：跑了 ${w.runs} 轮，细看 ${w.judged} 篇，约 ${w.tokens.toLocaleString()} tokens` }),
    g.runs.length ? h('table', { class: 'runs' },
      h('tr', {}, ['时间', '触发', '细看', '跳过', '告警', 'tokens', '状态'].map((t) => h('th', { text: t }))),
      g.runs.map((r) => h('tr', {},
        h('td', { text: when(r.started_at) }), h('td', { text: RUN_TRIGGER[r.trigger] || r.trigger || '' }),
        h('td', { text: r.judged }), h('td', { text: r.skipped }), h('td', { text: r.alerts }),
        h('td', { text: r.tokens }), h('td', { text: r.status === 'ok' ? '完成' : r.status === 'error' ? `失败 ${r.error || ''}` : r.status }))))
      : h('p', { class: 'empty', text: '还没有运行记录。' })));
  return out;
}

// “去对话里决定”：切到对话页、把告警的要点填进输入框，用户自己改完再发
function discuss(g, a) {
  const first = (a.text.split('\n')[1] || '').trim();
  document.querySelector('.nav-item[data-page="chat"]')?.click();
  const input = $('#input');
  input.value = `关于目标「${g.title}」的告警 ${first}：我选方案 `;
  input.focus();
  input.dispatchEvent(new Event('input'));
}

$('#goals-refresh').replaceChildren(icon('refresh', 15), '刷新');
$('#goals-refresh').addEventListener('click', () => loadGoals().catch((e) => flash(e.message, true)));
