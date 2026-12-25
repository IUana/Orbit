// 今日摘要（D78，D79 起学习和生活放在一起）：顶栏和空白对话页共用。内容由网关算好，这里只显示。
import { $, h, icon, when } from './dom.js';
import { onExtensions, parts } from './extensions.js';
import { on, request } from './gw.js';

const SIDES = { study: '学习', life: '生活', global: '通用' };
export const PLACEHOLDER = '想弄懂什么，要办什么事？（Enter 发送，/ 看命令）';
export const EMPTY = '眼下没有等着你处理的事。';
export const chips = () => parts('chips').flatMap((p) => p.chips);      // 空白对话页上可以直接说的话，各扩展自己给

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
onExtensions(() => { if (items) refreshHome(); });
