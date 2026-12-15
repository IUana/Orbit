// 通用弹窗：确认框、内容框。审批不走这里（D71 ⑥：审批在对话流里）。
import { $, h } from './dom.js';

const overlay = $('#modal');
const body = $('#modal-body');

export function openModal(children, { wide = false } = {}) {
  body.replaceChildren(...children);
  body.classList.toggle('wide', wide);
  overlay.hidden = false;
}

export function closeModal() {
  overlay.hidden = true;
}

overlay.addEventListener('click', (e) => { if (e.target === overlay) closeModal(); });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !overlay.hidden) closeModal(); });

export function confirmDialog(title, text, okLabel = '确定') {
  return new Promise((resolve) => {
    const done = (v) => { closeModal(); resolve(v); };
    openModal([
      h('h3', { text: title }),
      h('p', { class: 'muted', text }),
      h('div', { class: 'row-end' },
        h('button', { class: 'btn ghost', text: '算了', onclick: () => done(false) }),
        h('button', { class: 'btn primary', text: okLabel, onclick: () => done(true) })),
    ]);
  });
}
