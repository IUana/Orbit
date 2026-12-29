// 目标页里科研跟踪的部分：待决定的告警、研究卡片摘要、文献对照。论文标题、依据都是外部文字，一律 textContent。
import { draftInChat, h, icon, section, when } from '/js/ui.js';

export const part = {
  template: 'research', icon: 'target', order: 10, body,
  example: ['帮我持续关注 LLM 隐私泄露方向的研究', '科研跟踪'],
  pills: (g) => (g.papers ? h('span', { class: 'pill', text: `文献 ${g.papers}` }) : null),
  actions: (g, act) => (g.status === 'active'
    ? h('button', { class: 'btn small', onclick: () => act({ type: 'goal_action', id: g.id, action: 'run' }) }, icon('play', 14), ' 现在跑一轮') : null),
};

function body(g) {
  const out = [];
  out.push(h('div', { class: 'kv' },
    h('div', {}, h('span', { class: 'muted', text: '首要目的' }), g.focus || '—'),
    h('div', {}, h('span', { class: 'muted', text: '检索词' }), g.keywords.join('、') || '—'),
    h('div', {}, h('span', { class: 'muted', text: '什么情况打扰你' }), g.alert_on.join('；') || '—')));
  const pending = g.alerts.filter((a) => a.status === 'pending');
  out.push(section(`待决定${pending.length ? `（${pending.length}）` : ''}`, 'bell',
    pending.length ? pending.map((a) => h('div', { class: 'alert-card' },
      h('div', { class: 'muted small', text: `${a.kind} · ${when(a.created_at)}` }),
      h('pre', { class: 'alert-text', text: a.text }),
      h('button', { class: 'btn small', onclick: () => discuss(g, a) }, icon('chat', 14), ' 去对话里决定')))
      : h('p', { class: 'empty', text: '没有待你决定的告警。新告警会在第 3 条主动消息或第二天早报里出现。' })));
  const card = g.card;
  out.push(section('研究卡片', 'book',
    h('div', { class: 'muted small', text: card.path ? `${card.path}${card.owner === 'human' ? ' · 你改过（我只读、只能提议）' : ''}` : '知识库里还没有这张卡片（没配置知识库目录？）' }),
    h('dl', { class: 'card-secs' }, card.sections.map((s) => [h('dt', { text: s.label }), h('dd', { text: s.text || '（待补充）', class: s.text ? '' : 'muted' })])),
    g.status === 'active' ? h('button', { class: 'btn small card-talk', onclick: () => draftInChat(`/课题 ${g.id}`, `「${g.title}」的研究卡片`) },
      icon('chat', 14), card.gaps.length ? ' 用几分钟填好' : ' 再聊聊，改一改') : null));
  out.push(section(`文献对照${g.papers.length ? `（最近 ${g.papers.length} 篇）` : ''}`, 'tasks',
    g.papers.length ? h('div', { class: 'papers' }, g.papers.map((p) => h('div', { class: `paper rel-${p.relation_key}` },
      h('div', { class: 'paper-top' }, h('span', { class: 'pill', text: p.relation }), h('span', { class: 'title', text: p.title })),
      p.evidence ? h('div', { class: 'evidence', text: `“${p.evidence}”` }) : null,
      p.note ? h('div', { class: 'muted small', text: p.note }) : null,
      h('div', { class: 'muted small', text: `${p.source} · ${when(p.seen_at)}${p.written ? '' : ' · 还没写进文献表'}` }))))
      : h('p', { class: 'empty', text: '还没有对照过的论文。每周日夜里跑一轮，也可以点“现在跑一轮”。' }),
    g.skipped ? h('p', { class: 'muted small', text: `另有 ${g.skipped} 篇粗筛命中、但没排进细看（每轮最多细看 15 篇）。` }) : null));
  return out;
}

// “去对话里决定”：切到对话页、把告警的要点填进输入框，用户自己改完再发
function discuss(g, a) {
  const first = (a.text.split('\n')[1] || '').trim();
  draftInChat(`关于目标「${g.title}」的告警 ${first}：我选方案 `);
}
