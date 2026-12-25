// 目标页（D73 ⑰）：左边目标列表，右边详情。决定时间线、运行记录每种目标都有；其余的由登记这种目标的扩展画（D83）：
// ui.part('goals', { template, icon, example: [一句示范, 说明], pills: (g) => 列表里的小标签, actions: (g, act) => 多出来的按钮, body: (g) => 详情 })
// 按钮是用户亲手点的，等同斜杠命令。论文标题、依据都是外部文字，一律 textContent。
import { $, h, icon, when } from './dom.js';
import { parts } from './extensions.js';
import { request } from './gw.js';
import { confirmDialog } from './modal.js';

const LEVELS = [['suggest', '仅建议'], ['confirm', '确认后执行'], ['auto', '授权内自动']];
const RUN_TRIGGER = { weekly: '每周', catch_up: '开机补跑', manual: '手动' };
let selected = null;
const partOf = (g) => parts('goals').find((p) => p.template === g.template) || {};

export async function loadGoals() {
  const res = await request({ type: 'goals_overview' });
  renderList(res);
  if (selected && res.goals.some((g) => g.id === selected)) await openGoal(selected);
  else if (res.goals.length) await openGoal(res.goals[0].id);
  else {
    selected = null;
    $('#goals-detail').replaceChildren(h('div', { class: 'empty' },
      h('p', { text: '还没有目标。在对话里说一句就行，比如：' }),
      parts('goals').map((p) => h('p', { class: 'muted', text: `“${p.example[0]}”（${p.example[1]}）` })),
      h('p', { text: `我会先问一两个问题，再出草稿给你确认。同时最多 ${res.limits}。` })));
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
    h('div', { class: 'goal-top' }, icon(partOf(g).icon || 'target', 16),
      h('span', { class: 'title', text: g.title })),
    h('div', { class: 'spot-meta' },
      h('span', { class: 'pill', text: g.template_label }),
      g.status !== 'active' ? h('span', { class: 'pill', text: g.status_label }) : null,
      g.pending_alerts ? h('span', { class: 'pill bad', text: `待决定 ${g.pending_alerts}` }) : null,
      partOf(g).pills?.(g)))));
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
    box.replaceChildren(...header(g), ...(partOf(g).body?.(g) || []), ...common(g));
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
      partOf(g).actions?.(g, act),
      h('button', { class: 'btn small', onclick: () => act({ type: 'goal_action', id: g.id, action: g.status === 'paused' ? 'resume' : 'pause' }) },
        icon(g.status === 'paused' ? 'play' : 'pause', 14), g.status === 'paused' ? ' 恢复' : ' 暂停'),
      h('button', { class: 'btn ghost small', onclick: async () => {
        if (await confirmDialog('关闭目标', `关闭「${g.title}」？记录都会保留，只是不再跑、不再提醒。`, '关闭')) {
          act({ type: 'goal_action', id: g.id, action: 'close' });
        }
      } }, '关闭')) : null,
  ];
}

export function section(title, ic, ...children) {
  return h('section', { class: 'goal-sec' }, h('h4', {}, icon(ic, 15), title), ...children);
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

$('#goals-refresh').replaceChildren(icon('refresh', 15), '刷新');
$('#goals-refresh').addEventListener('click', () => loadGoals().catch((e) => flash(e.message, true)));
