// 执行轨迹页（D82）：左边是一次次执行，右边是这一次的时间线。点开一行看这一步的参数、结果、模型说了什么。
// 只读。工具结果和回复可能带外部内容，一律 textContent。
import { $, dayKey, h, icon, shortTime, when } from './dom.js';
import { loadHistory, verb } from './chat.js';
import { request, state } from './gw.js';
import { openPage } from './sidebar.js';
import { bar, dur } from './trace-scale.js';

const SHOWS = [['all', '全部'], ['chat', '对话'], ['jobs', '定时任务'], ['error', '有出错的']];
const PAGE = 60;
const POLL = 2500;              // 有正在跑的任务时，隔多久看一次
let show = 'all';
let routine = false;            // 例行巡检、按钮、飞书重连：默认收起
let limit = PAGE;
let selected = null;
const opened = new Set();       // 展开着的行，重画时保留
let last = '';
let timer = 0;

const visible = () => $('#page-trace').classList.contains('active');
const num = (n) => (n >= 10000 ? `${(n / 10000).toFixed(1)} 万` : String(n));

export async function loadTrace() {
  renderTools();
  await refresh(true);
}

async function refresh(force = false) {
  clearTimeout(timer);
  const asked = JSON.stringify([show, routine, limit]);
  const res = await request({ type: 'trace_overview', show, routine, limit });
  if (asked !== JSON.stringify([show, routine, limit])) return;            // 等的时候又换了筛选
  if (!res.traces.some((t) => t.id === selected)) selected = res.traces[0]?.id ?? null;
  const now = JSON.stringify(res);
  if (force || now !== last) renderList(res);
  last = now;
  await openTrace(selected);
  if (res.traces.some((t) => t.status === 'running')) timer = setTimeout(poll, POLL);
}

async function poll() {
  if (!visible() || !state.connected) return;
  try { await refresh(); } catch { timer = setTimeout(poll, POLL); }
}

function renderTools() {
  $('#trace-tools').replaceChildren(
    h('div', { class: 'tr-filter', role: 'group', 'aria-label': '筛选' }, SHOWS.map(([id, label]) =>
      h('button', { class: `btn small${id === show ? ' primary' : ''}`, 'aria-pressed': String(id === show), text: label, onclick: () => { show = id; limit = PAGE; reload(); } }))));
}

function reload() {
  renderTools();
  refresh(true).catch(fail);
}

function fail(e) {
  $('#trace-detail').replaceChildren(h('p', { class: 'err', text: e.message }));
}

// ---------- 列表 ----------
function renderList(res) {
  const nodes = [];
  let day = null;
  for (const t of res.traces) {
    if (dayKey(t.at) !== day) {
      day = dayKey(t.at);
      nodes.push(h('div', { class: 'session-day', text: when(t.at).replace(/ \d\d:\d\d$/, '') }));
    }
    nodes.push(row(t));
  }
  if (!nodes.length) nodes.push(h('p', { class: 'empty', text: show === 'error' ? '没有出错的执行。' : '还没有执行记录。和 Orbit 说句话，这里就会出现一条。' }));
  if (res.more) nodes.push(h('button', { class: 'btn ghost small', text: '看更早的', onclick: () => { limit += PAGE; reload(); } }));
  if (res.hidden || routine) {
    nodes.push(h('button', { class: 'btn ghost small', text: routine ? '收起例行检查和按钮点击' : `另有 ${res.hidden} 条例行检查和按钮点击，显示出来`,
      onclick: () => { routine = !routine; reload(); } }));
  }
  const box = $('#trace-list');
  const top = box.scrollTop;
  box.replaceChildren(...nodes);
  box.scrollTop = top;
}

function row(t) {
  const facts = [shortTime(t.at), t.kind === 'run' ? null : t.kind_label, t.status === 'running' ? null : dur(t.duration_ms), t.tools ? `${t.tools} 次工具` : null];
  return h('button', { class: `tr${t.id === selected ? ' active' : ''}`, dataset: { id: t.id }, onclick: () => pick(t.id) },
    h('div', { class: 'title', text: t.title }),
    h('div', { class: 'spot-meta' },
      t.status !== 'ok' ? h('span', { class: `pill${t.status === 'error' ? ' bad' : t.status === 'running' ? ' live' : ''}`, text: t.status_label }) : null,
      t.status === 'ok' && t.errors ? h('span', { class: 'pill bad', text: `${t.errors} 步出错` }) : null,
      h('span', { class: 'muted small', text: facts.filter(Boolean).join('，') })));
}

function pick(id) {
  selected = id;
  opened.clear();
  for (const b of document.querySelectorAll('#trace-list .tr')) b.classList.toggle('active', b.dataset.id === id);
  $('#trace-detail').scrollTop = 0;
  openTrace(id).catch(fail);
}

// ---------- 详情 ----------
let drawn = '';
async function openTrace(id) {
  const box = $('#trace-detail');
  if (id === null) { drawn = ''; box.replaceChildren(h('p', { class: 'empty', text: '左边选一次执行，这里显示它每一步花了多久、做了什么。' })); return; }
  const d = await request({ type: 'trace_detail', id });
  if (selected !== id) return;                       // 等的时候又点了别的
  const now = JSON.stringify(d);
  if (now === drawn && box.querySelector('.tr-row')) return;
  drawn = now;
  const top = box.scrollTop;
  box.replaceChildren(...page(d));
  box.scrollTop = top;
}

function page(d) {
  const used = d.usage.reduce((n, u) => n + u.input + u.output, 0);
  return [
    h('h2', { class: 'tr-title', text: d.title }),
    h('div', { class: 'meta' },
      h('span', { class: 'pill', text: d.kind_label }),
      h('span', { class: `pill${d.status === 'error' ? ' bad' : d.status === 'running' ? ' live' : ''}`, text: d.status_label }),
      h('span', { class: 'muted', text: `${when(d.at)}，${d.status === 'running' ? '已经跑了' : '用了'} ${dur(d.duration_ms)}${used ? `，${num(used)} token` : ''}` }),
      d.session ? h('button', { class: 'btn ghost small', text: '打开那次对话', onclick: () => openSession(d.session) }) : null),
    d.share.length ? shareBar(d) : null,
    timeline(d),
    d.why ? h('p', { class: 'empty', text: `只有时间线，没有每一步的内容：${d.why}。` }) : null,
    block('这一轮的输入', d.input),
    d.context ? h('details', { class: 'tr-more' }, h('summary', { text: '一起带给模型的记忆和背景' }), h('pre', { text: d.context })) : null,
    block('最后的回复', d.reply),
    d.usage.length ? usage(d.usage) : null,
    d.logs.length ? h('section', {}, h('h4', { text: '期间的告警' }), d.logs.map((e) => h('div', { class: 'tr-log' }, h('span', { class: 'muted', text: `${e.at} ` }), e.text))) : null,
  ].filter(Boolean);
}

const block = (title, text) => (text ? h('section', {}, h('h4', { text: title }), h('pre', { class: 'tr-text', text })) : null);

// 正在进行的那次对话还是“当前对话”：网关不把它列进归档，直接回到对话页就行
async function openSession(name) {
  openPage('chat');
  const { sessions } = await request({ type: 'history_sessions' });
  await loadHistory(sessions.some((s) => s.name === name) ? name : null);
}

function shareBar(d) {
  const total = d.share.reduce((n, s) => n + s.ms, 0) || 1;
  return h('div', { class: 'tr-share' },
    h('div', { class: 'tr-strip', 'aria-hidden': 'true' }, d.share.map((s) => h('i', { class: `k-${s.key}`, style: { flexGrow: String(s.ms / total) } }))),
    h('div', { class: 'tr-legend' }, d.share.map((s) => h('span', {}, h('i', { class: `k-${s.key}` }), `${s.label} ${dur(s.ms)}`))));
}

const NOTES = { error: '出错', cancelled: '被中断', blocked: '没有执行', running: '正在运行' };

function timeline(d) {
  return h('section', { class: 'tr-lines' },
    h('div', { class: 'tr-row head', 'aria-hidden': 'true' }, h('span', { text: '步骤' }), h('span', { class: 'tr-axis' }, h('span', { text: '0' }), h('span', { text: dur(d.total_ms) })), h('span', { class: 'num', text: '耗时' })),
    d.spans.map((s) => line(s, d.total_ms)),
    d.spans.some((s) => s.estimated) ? h('p', { class: 'muted small', text: '带“约”的是估算：更新前的记录没有单独记模型耗时。' }) : null);
}

function line(s, total) {
  const { left, width } = bar(s.offset_ms, s.duration_ms, total);
  const name = s.kind === 'tool' ? [verb(s.label), h('code', { text: s.label })] : s.kind === 'approval' ? ['等你确认', h('code', { text: s.label })] : [s.label];
  const more = s.parts.length > 0;
  const box = h('div', { class: 'tr-parts', hidden: !opened.has(s.id) }, s.parts.map(([k, v]) => h('div', {}, h('b', { text: k }), h('pre', { text: v }))));
  const btn = h(more ? 'button' : 'div', { class: `tr-row${more ? ' can' : ''} s-${s.status}`, ...(more ? { 'aria-expanded': String(opened.has(s.id)) } : {}),
    onclick: more ? () => {
      box.hidden = !box.hidden;
      if (box.hidden) opened.delete(s.id); else opened.add(s.id);
      btn.setAttribute('aria-expanded', String(!box.hidden));
    } : null },
  h('span', { class: 'tr-name', style: { paddingLeft: `${s.depth * 14}px` } }, more ? icon('right', 13) : h('i', { class: 'gap' }), h('span', {}, name, NOTES[s.status] ? h('em', { text: NOTES[s.status] }) : null)),
  h('span', { class: 'tr-track' }, h('i', { class: `k-${s.kind}`, style: { left: `${left}%`, width: `${width}%` } })),
  h('span', { class: 'num', text: `${s.estimated ? '约 ' : ''}${s.duration_ms || s.status === 'running' ? dur(s.duration_ms) : ''}` }));
  return h('div', {}, btn, more ? box : null);
}

function usage(rows) {
  return h('section', {}, h('h4', { text: '模型用量' }),
    h('table', { class: 'tr-usage' },
      h('thead', {}, h('tr', {}, ['用在哪', '模型', '调用', '输入 token', '输出 token'].map((t, i) => h('th', { class: i > 1 ? 'num' : '', text: t })))),
      h('tbody', {}, rows.map((u) => h('tr', {}, h('td', { text: u.caller }), h('td', { text: u.model }),
        [u.calls, u.input, u.output].map((n, i) => h('td', { class: 'num', text: `${i && u.estimated ? '约 ' : ''}${n.toLocaleString('en-US')}` })))))));
}
