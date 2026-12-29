// 跑一段代码做出来的图，直接画在卡片里；别的文件只有名字，在卡片正文里。
import { h, openModal, request } from '/js/ui.js';

export function made(local) {
  if (!local.made) return null;
  const box = h('div', { class: 'coding-made' });
  request({ type: 'coding_made', id: local.made }).then(({ images }) => {
    box.append(...images.map((im) => h('button', {
      class: 'coding-pic', title: '放大看', 'aria-label': `放大看 ${im.name}`,
      onclick: () => openModal([h('img', { class: 'coding-big', src: im.src, alt: im.name })], { wide: true }),
    }, h('img', { src: im.src, alt: im.name }))));
  }, () => {});                 // 看不了图也不要紧：卡片上写着文件在哪
  return box;
}
