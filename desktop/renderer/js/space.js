// 空间（D78）：学习 / 生活。换空间 = 换颜色、换侧栏的页面、换顶栏摘要、换空白页的建议；
// 模型那边的区别（只看哪些记忆、怎么回答）由网关负责，这里只负责让人看见。
import { $, h, icon, when } from './dom.js';
import { on, request, state } from './gw.js';

export const SPACES = {
  study: { label: '学习', icon: 'study', pages: ['chat', 'goals', 'kb', 'labels'],
    placeholder: '想弄懂什么？（Enter 发送，Shift+Enter 换行，/ 看命令）',
    empty: '眼下没有要复习的，也没有在赶的学习目标。',
    chips: ['我最近在学什么？', '出一道题考考我', '规划一条学习 Redis 的路径，三天学完'] },
  life: { label: '生活', icon: 'life', pages: ['chat', 'tasks'],
    placeholder: '要办什么事？（Enter 发送，Shift+Enter 换行，/ 看命令）',
    empty: '眼下没有待发的提醒，也没有定下的行程。',
    chips: ['帮我记一笔：午饭 35', '明天上午 9 点提醒我取快递', '这个月钱花在哪了？'] },
};
const KEY = 'orbit.space';
let home = null;                     // {space, items}
const listeners = [];

export const currentSpace = () => (SPACES[document.body.dataset.space] ? document.body.dataset.space : 'study');
// null = 这个空间的摘要还没取到（和“取到了、确实没有”分开，别把没取到说成没有）
export const spaceItems = () => (home?.space === currentSpace() ? home.items : null);
export function onSpace(fn) { listeners.push(fn); }
const homeListeners = [];
export function onHome(fn) { homeListeners.push(fn); }

// 上次在哪个空间先记在本机：打开时欢迎页就用对的颜色，不用等网关
export function restoreSpace() {
  let saved = null;
  try { saved = localStorage.getItem(KEY); } catch { /* 存不了也没关系 */ }
  document.body.dataset.space = SPACES[saved] ? saved : 'study';
}

function apply(space) {
  if (!SPACES[space] || space === currentSpace()) return;
  document.body.dataset.space = space;
  try { localStorage.setItem(KEY, space); } catch { /* 同上 */ }
  for (const fn of listeners) fn(space);
}

export async function switchSpace(space) {
  if (space === currentSpace() || !state.connected) return null;
  const res = await request({ type: 'space_set', space: SPACES[space].label });
  state.status = { ...state.status, ...res.status };
  apply(state.status.space);          // 正在跑的一轮结束后才切时，网关给的还是旧空间，这里也跟着不动
  await refreshHome();
  return res.text;
}

export async function refreshHome() {
  try { home = await request({ type: 'space_home' }, 15000); } catch { home = null; }
  render();
  for (const fn of homeListeners) fn();
  return home;
}

let open = () => {};
export function initSpaceBar(openItem) { open = openItem; render(); }

export function itemButton(it, extra = {}) {
  const label = it.ts ? `${when(it.ts)} ${it.text}` : it.text;
  return h('button', { type: 'button', title: label, onclick: () => open(it), ...extra },
    icon(it.icon, 15), h('span', { class: 't', text: label }));
}

function render() {
  $('#space-bar').replaceChildren(
    h('span', { class: 'name', text: `${SPACES[currentSpace()].label}空间` }),
    h('div', { class: 'today' }, (spaceItems() || []).slice(0, 2).map((it) => itemButton(it))));
}
onSpace(render);

on('welcome', () => { apply(state.status.space); render(); });
on('status', () => { const old = currentSpace(); apply(state.status.space); if (old !== currentSpace()) refreshHome(); });
on('reply', () => { refreshHome(); });
