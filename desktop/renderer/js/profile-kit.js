// 画像页的小工具：壳（profile.js）和各扩展的那一份共用。
import { $, h, when } from './dom.js';
import { openPage } from './sidebar.js';

export const pct = (v) => `${Math.round(v * 100)}%`;
export const day = (ts) => when(ts).replace(/ \d\d:\d\d$/, '');
export const btn = (text, onclick, cls = 'btn small') => h('button', { class: cls, onclick, text });
export const link = (text, onclick) => btn(text, onclick, 'pf-link');
export const head = (title, ...right) => h('div', { class: 'pf-head' }, h('h3', { text: title }), ...right);
export const muted = (text) => h('p', { class: 'muted small', text });

export function tip(e, text) {
  let el = $('#pf-tip');
  if (!el) { el = h('div', { id: 'pf-tip' }); document.body.append(el); }
  el.hidden = !text;
  if (!text) return;
  el.textContent = text;
  el.style.left = `${Math.max(8, Math.min(innerWidth - el.offsetWidth - 12, e.clientX + 14))}px`;
  el.style.top = `${Math.max(8, e.clientY - el.offsetHeight - 12)}px`;
}

export function toMemory(tab) {
  openPage('memory');
  if (tab) setTimeout(() => [...document.querySelectorAll('#memory-tools .segmented button')].find((b) => b.textContent.startsWith(tab))?.click(), 400);
}
