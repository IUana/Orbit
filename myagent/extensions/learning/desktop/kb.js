// 知识库页：知识点列表（掌握度、保持率、误解）+ 详情（Markdown 渲染，去掉 frontmatter）。只读。
import { $, h, icon, parse, render, request, when } from '/js/ui.js';

const KINDS = { spot: '知识点', paper: '论文', playbook: 'Playbook', moc: '索引', human: '手写笔记' };

export const page = {
  id: 'kb', title: '知识库', icon: 'book', order: 20, wide: true, load: loadKb,
  head: [h('span', { id: 'kb-root', class: 'muted small ellipsis' })],
  body: [h('div', { id: 'kb-counts', class: 'pills' }), h('div', { class: 'split' }, h('div', { id: 'kb-list' }),
    h('article', { id: 'kb-detail' }, h('p', { class: 'empty', text: '点左边的知识点，查看内容和掌握度。' })))],
};

async function loadKb() {
  const ov = await request({ type: 'kb_overview' });
  $('#kb-root').textContent = ov.root ? `${ov.root}${ov.exists ? '' : '（目录还不存在）'}` : '';
  $('#kb-counts').replaceChildren(...Object.entries(ov.counts || {}).map(([k, n]) =>
    h('span', { class: 'pill', text: `${KINDS[k] || k} ${n}` })));
  const list = $('#kb-list');
  if (!ov.spots.length) {
    list.replaceChildren(h('p', { class: 'empty', text: '还没有知识点。在对话里学点东西，然后说 /沉淀，我会把它整理成知识点。' }));
    return;
  }
  list.replaceChildren(...ov.spots.map((s) => {
    const r = Math.max(0, Math.min(1, s.retention || 0));
    return h('button', { class: 'spot', onclick: (e) => { selectSpot(e.currentTarget); openSpot(s.id); } },
      h('div', { class: 'spot-top' },
        h('span', { class: 'title', text: s.title }),
        h('span', { class: 'lvl', text: `L${s.level}` })),
      h('div', { class: 'spot-meta' },
        s.overdue ? h('span', { class: 'pill warn', text: '该复习了' }) : null,
        s.misconceptions ? h('span', { class: 'pill bad', text: `误解 ${s.misconceptions}` }) : null,
        s.owner === 'human' ? h('span', { class: 'pill', text: '你改过' }) : null),
      h('div', { class: `progress thin${r < 0.7 ? ' low' : ''}`, title: `记忆保持率 ${Math.round(r * 100)}%` },
        h('div', { style: { width: `${Math.round(r * 100)}%` } })));
  }));
}

function selectSpot(el) {
  for (const b of document.querySelectorAll('#kb-list .spot')) b.classList.toggle('active', b === el);
}

async function openSpot(id) {
  const detail = $('#kb-detail');
  try {
    const s = await request({ type: 'kb_spot', id });
    const text = String(s.text || '').replace(/^---\n[\s\S]*?\n---\n?/, '');
    const box = h('div', { class: 'md' });
    box.append(render(parse(text || '（文件不存在或为空）')));
    detail.replaceChildren(
      h('h2', { class: 'serif', text: s.title }),
      h('div', { class: 'meta' },
        h('span', { class: 'pill', text: `掌握度 L${s.level}` }),
        h('span', { class: 'pill', text: `保持率 ${Math.round((s.retention || 0) * 100)}%` }),
        s.due ? h('span', { class: 'muted', text: `下次复习 ${when(s.due)}` }) : null),
      box,
      (s.events || []).length ? h('h4', {}, icon('clock', 15), '最近的证据') : null,
      (s.events || []).length ? h('ul', { class: 'events' }, s.events.map((e) =>
        h('li', {}, h('span', { class: 'muted', text: when(e.ts) }), ` ${e.kind}${e.grade ? ` · ${e.grade}` : ''}`))) : null);
  } catch (e) {
    detail.replaceChildren(h('p', { class: 'err', text: e.message }));
  }
}
