// 目标页里学习目标的部分：进度、今天的步骤、验收
import { h, icon, section } from '/js/ui.js';

export const part = {
  template: 'learning', icon: 'study', order: 20, body,
  example: ['下周五前弄懂 RLHF', '学习目标，需要先有一条学习路径'],
  pills: (g) => h('span', { class: `pill${g.behind || g.overdue ? ' warn' : ''}`,
    text: g.passed ? '已验收' : g.path_ok ? '待验收' : `${g.done}/${g.total} 步` }),
};

function body(g) {
  const p = g.progress;
  const pct = p.total ? Math.round((p.done / p.total) * 100) : 0;
  const state = p.passed ? '已验收通过' : p.path_ok ? '每一步都达标了，差一道迁移题验收：在对话里发 /测验 ' + g.title
    : p.overdue ? '已过截止日' : `还剩 ${p.days_left} 天，按剩余天数每天 ${p.quota} 步（上限 ${p.cap}）`;
  return [
    section('进度', 'study',
      h('div', { class: 'meta' }, h('span', { text: `${p.done} / ${p.total} 步达标` }),
        p.behind ? h('span', { class: 'pill warn', text: `落后 ${p.behind} 步，已重排` }) : null,
        p.overloaded ? h('span', { class: 'pill warn', text: '排不开，晚间会问你怎么调' }) : null,
        g.skipped_steps ? h('span', { class: 'pill', text: `缩掉 ${g.skipped_steps} 步` }) : null),
      h('div', { class: 'progress' }, h('div', { style: { width: `${pct}%` } })),
      h('p', { class: 'small', text: state }),
      h('div', { class: 'steps' }, g.steps.map((s) => h('span', {
        class: `step${s.ok ? ' ok' : ''}${s.today ? ' today' : ''}`,
        title: `${s.seen ? `掌握度 L${s.level} · 保持率 ${Math.round(s.retention * 100)}%` : '还没学'}${s.blocking ? ' · 有未解决的误解' : ''}${s.today ? ' · 今天的计划' : ''}`,
      }, s.ok ? icon('check', 12) : null, s.title)))),
    section('验收', 'check', h('p', { class: 'small', text: g.acceptance || '' }),
      h('p', { class: 'muted small', text: '延期、缩范围、加量：/目标 deadline | skip | cap，或者直接跟我说。' })),
  ];
}
