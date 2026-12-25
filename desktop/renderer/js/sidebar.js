// 侧栏（D71 ②）：页面导航、历史会话（只读）、左下角设置与连接状态。
import { $, dayKey, h, icon, shortTime, when } from './dom.js';
import { onExtensions, pages, parts } from './extensions.js';
import { label, on, request, sourceLabel, state } from './gw.js';
import { isViewingArchive, loadHistory, sys } from './chat.js';

// 每一项 [页面, 名字, 图标]。中间一组跟着开着的扩展走：有哪种目标可建才有目标页，后面是扩展自己的页面
const groups = () => [
  [['chat', '对话', 'chat']],
  [...(parts('goals').length ? [['goals', '目标', 'target']] : []), ...pages().map((p) => [p.id, p.title, p.icon])],
  [['tasks', '任务', 'tasks'], ['profile', '我的画像', 'person'], ['memory', '记忆', 'memory'], ['trace', '执行轨迹', 'trace']],
].filter((g) => g.length);
let shown = 'chat';
let showPage = () => {};

export function initSidebar(pageSwitcher) {
  showPage = pageSwitcher;
  renderNav();
  $('#settings-btn').replaceChildren(icon('gear', 18));
  $('#settings-btn').addEventListener('click', () => showPage('settings'));
  $('#sessions-refresh').replaceChildren(icon('refresh', 14));
  $('#sessions-refresh').addEventListener('click', () => loadSessions());
}

function renderNav() {
  $('#nav-pages').replaceChildren(...groups().flatMap((g, i) => [
    i ? h('div', { class: 'nav-gap' }) : null, ...g.map((p) => navItem(...p))]).filter(Boolean));
  markPage(shown);
}

function navItem(page, label, ic) {
  return h('button', { class: 'nav-item', dataset: { page }, onclick: () => {
    showPage(page);
    // 只有在看旧会话时才重新加载：当前对话里还没处理的卡片（撤销、建议）不在会话日志里，重载会丢
    if (page === 'chat' && isViewingArchive()) loadHistory(null).catch(() => {});
  } },
    icon(ic, 18), h('span', { text: label }));
}

// 别的页面要跳页（比如记忆页“打开那次对话”）时用，和点侧栏一样
export function openPage(page) { showPage(page); }

// 切到对话页、把一句话填进输入框，由用户自己发。输入框里有用户自己写的内容就接在后面；
// 还是上次替他填的那句（没改过）就直接换掉
let lastDraft = null;
// about：这句话说的是哪一条，只显示在输入框上面，不会发出去（外部标题混进用户原话会被当成用户说的记下来）
export function draftInChat(text, about = '') {
  document.querySelector('.nav-item[data-page="chat"]')?.click();
  const input = $('#input');
  const keep = input.value.trim() && input.value !== lastDraft;
  input.value = keep ? `${input.value.trimEnd()}\n${text}` : text;
  lastDraft = input.value;
  $('#about').textContent = about && `正在聊：${about}`;
  $('#about').hidden = !about;
  input.focus();
  input.dispatchEvent(new Event('input'));
}

export function markPage(page) {
  shown = page;
  for (const b of document.querySelectorAll('.nav-item')) b.classList.toggle('active', b.dataset.page === page);
  $('#settings-btn').classList.toggle('active', page === 'settings');
}

// 历史会话按天分组（D72 后续）：一条 = 一个主会话文件。换会话的规则在网关（/new、空闲 4 小时、跨凌晨 4 点），
// 这里只负责让人看懂：小标题写哪天，每条写起止时间；只有早报 / 提醒的会话用主动消息的名字当标题。
const dayLabel = (ts) => when(ts).replace(/ \d\d:\d\d$/, '');

function timeRange(s) {
  const a = shortTime(s.ts);
  const end = s.end_ts || s.ts;
  if (end - s.ts < 60) return a;
  return `${a}–${dayKey(end) === dayKey(s.ts) ? '' : '次日'}${shortTime(end)}`;
}

function sessionRow(s) {
  const quiet = !s.title;
  const title = quiet ? [...new Set((s.sources || []).map(sourceLabel))].join(' · ') || '主动消息' : s.title;
  return h('button', {
    class: `session${quiet ? ' quiet' : ''}`,
    title: quiet ? `${when(s.ts)} · 只有主动消息` : `${when(s.ts)} 开始 · 你说了 ${s.count} 句`,
    onclick: () => { showPage('chat', { keep: true }); loadHistory(s.name).catch((e) => sys(e.message, true)); },
  }, h('span', { class: 'title', text: title }), h('span', { class: 'when', text: timeRange(s) }));
}

export async function loadSessions() {
  try {
    const res = await request({ type: 'history_sessions' });
    const box = $('#sessions');
    if (!res.sessions.length) {
      box.replaceChildren(h('div', { class: 'side-empty', text: '还没有归档的会话' }));
      return;
    }
    const nodes = [];
    let day = null;
    for (const s of res.sessions) {
      if (dayKey(s.ts) !== day) {
        day = dayKey(s.ts);
        nodes.push(h('div', { class: 'session-day', text: dayLabel(s.ts) }));
      }
      nodes.push(sessionRow(s));
    }
    box.replaceChildren(...nodes);
  } catch { /* 设置模式下没有主会话也没关系 */ }
}

function renderStatus() {
  const st = state.status;
  const conn = $('#conn');
  conn.className = `conn ${state.connected ? 'ok' : 'off'}`;
  $('#conn-text').textContent = state.connected ? `已连接${st.remote ? ` · ${label(st.remote) || st.remote}在线` : ''}` : (conn.dataset.text || '未连接');
  const job = st.next_job;
  $('#next-job').textContent = job ? `下一项：${job.at} ${label(job.name) || job.name}` : '';
}

onExtensions(renderNav);
on('welcome', () => { renderStatus(); loadSessions(); });
// /new 之后旧会话进了历史列表；对话区也换成新的空会话，露出空白页的引导语（D72）
on('reply', () => {
  if (!(state.lastInput || '').startsWith('/new')) return;
  state.lastInput = '';
  loadSessions();
  loadHistory(null).catch((e) => sys(e.message, true));
});
on('status', renderStatus);
on('connection', (st) => {
  $('#conn').dataset.text = st.text || '';
  renderStatus();
});
