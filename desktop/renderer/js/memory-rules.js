// 记忆页的“规则”一栏（D89）：你定的规矩、记下以后又犯了几次；上面放等你拿主意的和待搬的旧纠正。
// act(操作, 编号, 参数, 其他) 由 memory.js 给，做完会重画整页。
import { h, when } from './dom.js';

export function rulesHead(res, act) {
  return [asksBox(res.asks || [], act), res.tidy ? tidyBox(res.tidy, act) : findRow(act)].filter(Boolean);
}

function asksBox(asks, act) {
  if (!asks.length) return null;
  return h('section', { class: 'mem-section' },
    h('h4', { text: '你说过不止一次，以后都这样吗？' }),
    ...asks.map((a) => h('div', { class: 'rule-ask' },
      h('div', {}, h('span', { text: a.text }), ' ', h('span', { class: 'pill', text: a.occasion })),
      h('div', { class: 'muted small', text: `你说过：${a.quotes.map((q) => `“${q}”`).join('、')}` }),
      h('div', { class: 'btn-row' },
        h('button', { class: 'btn primary small', text: '以后都这样', onclick: () => act('rule_yes', a.id) }),
        h('button', { class: 'btn ghost small', text: '只是当时', onclick: () => act('rule_no', a.id) })))));
}

function findRow(act) {
  const btn = h('button', { class: 'btn ghost small', text: '从旧记忆里找', onclick: () => {
    btn.disabled = true;
    btn.textContent = '正在找，要十几秒…';
    act('rule_find').finally(() => { btn.disabled = false; btn.textContent = '从旧记忆里找'; });
  } });
  return h('div', { class: 'rule-find' }, h('span', { class: 'muted small', text: '以前说过的“以后要这样”，可能还散在画像和事实里。找出来核对一下，再搬到这里。' }), btn);
}

function tidyBox(tidy, act) {
  const picks = tidy.rules.map((r) => h('input', { type: 'checkbox', checked: true }));
  const go = h('button', { class: 'btn primary small', text: '搬过去', onclick: () => {
    const only = tidy.rules.filter((_, i) => picks[i].checked).map((r) => r.n);
    if (only.length) act('rule_bring', undefined, undefined, { only });
  } });
  return h('section', { class: 'mem-section' },
    h('h4', { text: '这些旧的纠正，搬到规则里？' }),
    ...tidy.rules.map((r, i) => h('div', { class: 'rule-old' },
      h('label', { class: 'check-label' }, picks[i], h('span', { text: r.text }), h('span', { class: 'pill', text: r.have ? `${r.occasion}，已经有了` : r.occasion })),
      ...r.from.map((s) => h('div', { class: 'muted small rule-from', text: `${s.where}：${s.text}` })))),
    h('p', { class: 'muted small', text: tidy.after }),
    h('div', { class: 'btn-row' }, go, h('button', { class: 'btn ghost small', text: '先不搬', onclick: () => act('rule_leave') })));
}

export function ruleCard(r, act, openSession) {
  const moves = Object.entries(r.moves);
  const buttons = r.disabled
    ? [h('button', { class: 'btn ghost small', text: '恢复', onclick: () => act('rule_on', r.id) })]
    : [moves.length ? h('select', { class: 'small', title: '换一种场合', onchange: (e) => { if (e.target.value) act('rule_move', r.id, e.target.value); } },
      h('option', { value: '', text: '改场合…' }), ...moves.map(([k, v]) => h('option', { value: k, text: v }))) : null,
    h('button', { class: 'btn ghost small', text: '停用', title: '不再照做，可以恢复', onclick: () => act('rule_off', r.id) })];
  return h('article', { class: `mem-card${r.disabled ? ' dim' : ''}`, dataset: { mid: r.id } },
    h('div', { class: 'mem-text', text: r.text }),
    h('blockquote', { class: 'mem-quote', text: r.source }),
    r.words.length ? h('div', { class: 'small muted', text: `不出现：${r.words.join('、')}` }) : null,
    h('div', { class: 'mem-meta small muted' },
      h('span', { class: 'pill', text: r.occasion_label }),
      h('span', { class: r.broken ? 'rule-broken' : '', text: r.tally }),
      r.broken ? h('span', { text: `最近 ${when(r.broken.last)}${r.broken.what ? `：${r.broken.what}` : r.broken.quote ? `：“${r.broken.quote}”` : ''}` }) : null,
      h('span', { text: r.by_code ? '代码会查' : '代码查不出，靠你指出' }),
      h('span', { text: `记于 ${when(r.created_at)}` }),
      r.replaced_by ? h('span', { text: `换成了规则 ${r.replaced_by}` }) : null,
      r.session ? h('button', { class: 'link', text: '看那次对话', onclick: () => openSession(r.session) }) : null),
    h('div', { class: 'btn-row mem-actions' }, ...buttons));
}
