// 论文页一篇笔记后面的“弄懂它”（D94 ③）：挑出来的概念勾了才变成知识点，再用现有的测验考。
// 概念的说法来自论文，一律 textContent；出处用论文页给的 point 画。
import { draftInChat, h, request } from '/js/ui.js';
import { addLabel, badge, counts } from './paper-view.js';

// n：这篇笔记；point(p)：论文页画一条带出处的要点；again(谁)：请论文扩展把这篇再交过来一次
export function render(n, { point, again }) {
  const el = h('section', { class: 'pr-sec concepts' });
  const say = (text, cls = 'muted') => h('p', { class: cls, text });
  const show = (...nodes) => el.replaceChildren(h('h3', { text: '弄懂它' }), ...nodes.filter(Boolean));

  const pick = async () => {
    show(say('正在从笔记里挑值得长期记住的概念，通常不到一分钟。'));
    if (!(await again('learning')).taken) { show(say('这篇的原文不在这台电脑上了，挑不了概念。')); return; }
    await load();
  };
  // 打开笔记就挑一次；没挑成的等用户点，不自己反复试
  async function load() {
    try {
      const res = await request({ type: 'concepts_page', key: n.key });
      if (res.state === 'none') { await pick(); return; }
      draw(res);
      if (res.state === 'running') setTimeout(() => { if (el.isConnected) load(); }, 2000);
    } catch (e) { show(say(e.message, 'err')); }
  }

  function draw(res) {
    if (res.state === 'running') { show(say('正在从笔记里挑值得长期记住的概念，通常不到一分钟。')); return; }
    if (res.state === 'error') { show(say(`${res.error}。`), h('button', { class: 'btn small', text: '再试一次', onclick: pick })); return; }
    if (!res.items.length) { show(say('这篇里没有挑出换个场景还用得上的概念。')); return; }
    const picked = new Set();
    const { open, added } = counts(res.items);
    const msg = h('span', { class: 'muted small' });
    const add = h('button', { class: 'btn', text: addLabel(0), disabled: true, onclick: async () => {
      add.disabled = true;
      try {
        const next = await request({ type: 'concepts_add', key: n.key, no: n.no, picks: [...picked].join('、') });
        draw(next);
        el.append(h('p', { class: 'muted small', text: next.text }));
      } catch (e) { add.disabled = false; msg.textContent = e.message; msg.className = 'err small'; }
    } });
    show(say('读过不等于会。勾上值得长期记住的，它们会变成知识点，进复习计划。'),
      h('ul', { class: 'concept-list' }, res.items.map((it, i) => concept(it, (on) => {
        if (on) picked.add(i + 1); else picked.delete(i + 1);
        add.textContent = addLabel(picked.size);
        add.disabled = !picked.size;
      }))),
      h('div', { class: 'btn-row' }, open ? add : null,
        added ? h('button', { class: 'btn primary', text: '考考我', title: '先用自己的话讲，讲对了再换个场景问一题', onclick: () => draftInChat(`/测验 论文 ${n.no}`, `《${n.short || n.title}》里的概念`) }) : null, msg));
  }

  function concept(it, toggle) {
    const tag = badge(it);
    const box = it.added ? null : h('input', { type: 'checkbox', onchange: () => toggle(box.checked) });
    return h('li', {}, h('label', { class: 'concept-name' }, box, h('b', { text: it.name }), tag ? h('span', { class: 'pill', text: tag }) : null),
      h('ul', {}, point(it.what), it.how ? point(it.how) : null), it.why ? h('p', { class: 'muted small', text: `为什么值得记：${it.why}` }) : null);
  }

  el.addEventListener('shown', load);          // 考完再回到论文页，状态跟着变
  load();
  return el;
}
