// 侧栏（D71 ②）：页面导航、空间（点一下就切换）、历史会话（只读）、左下角设置与连接状态。
import { $, dayKey, h, icon, shortTime, when } from './dom.js';
import { on, request, state } from './gw.js';
import { isViewingArchive, loadHistory, proactiveLabel, sys } from './chat.js';
import { SPACES, currentSpace, onSpace, switchSpace } from './space.js';

const PAGES = { chat: ['对话', 'chat'], goals: ['目标', 'target'], kb: ['知识库', 'book'], labels: ['论文标注', 'tag'],
  tasks: ['任务', 'tasks'], profile: ['我的画像', 'person'], memory: ['记忆', 'memory'] };
const SHARED = ['tasks', 'profile', 'memory'];         // 两个空间都有的页面
let shown = 'chat';
let showPage = () => {};

export function initSidebar(pageSwitcher) {
  showPage = pageSwitcher;
  renderNav();
  $('#settings-btn').replaceChildren(icon('gear', 18));
  $('#settings-btn').addEventListener('click', () => showPage('settings'));
  $('#sessions-refresh').replaceChildren(icon('refresh', 14));
  $('#sessions-refresh').addEventListener('click', () => loadSessions());
  renderSpaces();
}

// 上半截是这个空间自己的页面，下半截两个空间都有
function renderNav() {
  const own = SPACES[currentSpace()].pages;
  $('#nav-pages').replaceChildren(...own.map((p) => navItem(p, ...PAGES[p])), h('div', { class: 'nav-gap' }),
    ...SHARED.filter((p) => !own.includes(p)).map((p) => navItem(p, ...PAGES[p])));
  markPage(shown);
}

onSpace((space) => {
  renderNav();
  renderSpaces();
  // 正开着的页面不属于新空间（比如知识库 → 生活）：回到对话
  if (shown !== 'settings' && !SHARED.includes(shown) && !SPACES[space].pages.includes(shown)) showPage('chat');
});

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
export function draftInChat(text) {
  document.querySelector('.nav-item[data-page="chat"]')?.click();
  const input = $('#input');
  const keep = input.value.trim() && input.value !== lastDraft;
  input.value = keep ? `${input.value.trimEnd()}\n${text}` : text;
  lastDraft = input.value;
  input.focus();
  input.dispatchEvent(new Event('input'));
}

export function markPage(page) {
  shown = page;
  for (const b of document.querySelectorAll('.nav-item')) b.classList.toggle('active', b.dataset.page === page);
  $('#settings-btn').classList.toggle('active', page === 'settings');
}

function renderSpaces() {
  const cur = currentSpace();
  const box = $('#spaces');
  box.dataset.on = cur;
  box.replaceChildren(h('span', { class: 'thumb' }), ...Object.entries(SPACES).map(([id, s]) => h('button', {
    type: 'button', 'aria-pressed': String(id === cur), title: id === cur ? `现在在${s.label}空间` : `切换到${s.label}空间`,
    onclick: async () => {
      try {
        const text = await switchSpace(id);
        if (text && currentSpace() !== id) sys(text);      // 换成了不用说，整个界面都变了；没换成才解释为什么
      } catch (e) { sys(e.message, true); }
    } }, icon(s.icon, 16), h('span', { text: s.label }))));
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
  const title = quiet ? [...new Set((s.sources || []).map(proactiveLabel))].join(' · ') || '主动消息' : s.title;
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
  renderSpaces();
  const conn = $('#conn');
  conn.className = `conn ${state.connected ? 'ok' : 'off'}`;
  $('#conn-text').textContent = state.connected ? (st.feishu ? '已连接 · 飞书在线' : '已连接') : (conn.dataset.text || '未连接');
  const job = st.next_job;
  $('#next-job').textContent = job ? `下一项：${job.at} ${JOB_NAMES[job.name] || job.name}` : '';
}

const JOB_NAMES = { 'morning-brief': '早报', 'evening-checkin': '晚间消息', 'nightly-maintenance': '夜间整理',
  'vault-nightly': '知识库整理', 'metrics-weekly': '每周指标', 'venue-refresh': '论文池刷新' };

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
