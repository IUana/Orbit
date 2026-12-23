// 今日摘要（D78，D79 起学习和生活放在一起）：顶栏和空白对话页共用。内容由网关算好，这里只显示。
import { $, h, icon, when } from './dom.js';
import { on, request } from './gw.js';

export const SIDES = { study: '学习', life: '生活', global: '通用' };
export const PLACEHOLDER = '想弄懂什么，要办什么事？（Enter 发送，/ 看命令）';
export const EMPTY = '眼下没有要复习的，也没有待发的提醒和行程。';
export const CHIPS = ['我最近在学什么？', '出一道题考考我', '帮我记一笔：午饭 35', '明天上午 9 点提醒我取快递'];

let items = null;                    // null = 还没取到（和“取到了、确实没有”分开，别把没取到说成没有）
let open = () => {};
const listeners = [];
export const homeItems = () => items;
export function onHome(fn) { listeners.push(fn); }

export async function refreshHome() {
  try { items = (await request({ type: 'home' }, 15000)).items; } catch { items = null; }
  render();
  for (const fn of listeners) fn();
}

export function initHomeBar(openItem) { open = openItem; render(); }

export function itemButton(it, extra = {}) {
  const label = it.ts ? `${when(it.ts)} ${it.text}` : it.text;
  return h('button', { type: 'button', class: it.space, title: label, onclick: () => open(it), ...extra },
    icon(it.icon, 15), h('span', { class: 't', text: label }));
}

// 顶栏窄：每边只放第一条
function render() {
  const first = ['study', 'life'].map((s) => (items || []).find((it) => it.space === s)).filter(Boolean);
  $('#today').replaceChildren(...first.map((it) => itemButton(it)));
}

// “学习 5 · 生活 1”
export const sideCounts = (n) => Object.entries(SIDES).filter(([k]) => n[k]).map(([k, name]) => `${name} ${n[k]}`).join(' · ');

on('reply', () => { refreshHome(); });
