// 任务页里的两栏：学习路径的进度、没想通的疑问
import { column, draftInChat, h, icon, titleBlock, when } from '/js/ui.js';

export const columns = (res, act) => [
  column('学习路径', 'study', res.paths, pathRow, '还没有学习路径。说“/路径 RLHF”让我规划一条。'),
  column('疑问', 'study', res.questions, (q) => questionRow(q, act), '没有还没解决的疑问。聊到知识点时说出哪里没想通，会记在这里。')];

function pathRow(p) {
  const pct = p.total ? Math.round((p.done / p.total) * 100) : 0;
  return h('div', { class: 'item-row path' },
    h('div', { class: 'body' },
      ...titleBlock(p.goal),
      h('div', { class: 'meta' }, h('span', { text: `${p.done} / ${p.total} 步达标` }),
        p.total && !p.steps.some((s) => s.seen) ? h('button', { class: 'more', type: 'button', text: '先测测哪些已经会了', onclick: () => draftInChat(`/路径 摸底 ${p.goal}`) }) : null),
      h('div', { class: 'progress' }, h('div', { style: { width: `${pct}%` } })),
      h('div', { class: 'steps' }, p.steps.map((s) => h('span', {
        class: `step${s.ok ? ' ok' : ''}`, title: s.seen ? `掌握度 L${s.level} · 保持率 ${Math.round(s.retention * 100)}%` : '还没学',
      }, s.ok ? icon('check', 12) : null, s.title)))));
}

function questionRow(q, act) {
  const set = (action) => () => act({ type: 'question_update', id: q.id, action });
  return h('div', { class: 'item-row' },
    h('button', { class: 'check', title: '已解决', onclick: set('done') }, icon('check', 14)),
    h('div', { class: 'body' },
      ...titleBlock(q.text),
      h('div', { class: 'meta' },
        q.spot ? h('span', { class: 'pill', text: q.spot }) : null,
        h('span', { text: q.snooze_until ? `${when(q.snooze_until)} 再提` : `${when(q.created_at)} 记下` }),
        q.snooze_until ? null : h('button', { class: 'more', type: 'button', text: '7 天后再提', onclick: set('snooze') }))),
    h('button', { class: 'icon-btn', title: '不管了（不删除，以后不再提）', onclick: set('close') }, icon('x', 15)));
}
