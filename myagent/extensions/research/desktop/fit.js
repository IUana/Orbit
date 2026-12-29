// 论文页一篇笔记后面的“对照我的课题”（D94 ②）。论文说的带出处，Orbit 的推断单独标出来；“采纳”才写进研究卡片。
// 论文和卡片里的字都当外部文字，一律 textContent。
import { draftInChat, h, request, when } from '/js/ui.js';
import { blocks, footnote, status } from './fit-view.js';

const START = '/课题 ';

// n：这篇笔记；point(p)：论文页画一条带出处的要点；again(谁)：请论文扩展把这篇再交过来一次
export function render(n, { point, again }) {
  const el = h('section', { class: 'pr-sec fit' });
  const load = async () => {
    try {
      const res = await request({ type: 'research_fit', key: n.key });
      show(el, res, { point, load, again: async () => { await again('research'); await load(); } });
      if (res.running) setTimeout(() => { if (el.isConnected) load(); }, 3000);
    } catch (e) { el.replaceChildren(h('h3', { text: '对照我的课题' }), h('p', { class: 'err', text: e.message })); }
  };
  load();
  return el;
}

function show(el, res, ctx) {
  el.replaceChildren(h('h3', { text: '对照我的课题' }), ...(res.topics.length ? res.topics.flatMap((t) => topic(t, res.running, ctx)) : [
    h('p', { class: 'muted', text: '还没有科研课题。说一句你在研究什么，Orbit 问你几个问题，用你的原话写成研究卡片，之后每篇论文都拿它对照。' }),
    h('button', { class: 'btn', text: '说说我的课题', onclick: () => draftInChat(START) })]));
}

function topic(t, running, ctx) {
  const st = status(t, running);
  const fit = t.fit;
  const note = footnote(t);
  return [h('h4', { class: 'fit-goal' }, h('span', { text: t.goal }), fit ? h('span', { class: `pill fit-${fit.relation}`, text: fit.relation === 'unrelated' ? '关系不大' : fit.label }) : null),
    st ? h('div', { class: 'fit-state' }, h('span', { text: st.text }), st.act ? button(st, t, ctx) : null) : null,
    fit?.why ? h('p', { class: 'fit-why', text: fit.why }) : null,
    ...blocks(fit).map((b) => h('div', { class: 'fit-block' }, h('h5', { text: b.title }), DRAW[b.key](t, ctx))),
    t.filled && note && (fit || !running) ? h('p', { class: 'muted small', text: note }) : null].filter(Boolean);
}

function button(st, t, ctx) {
  const btn = h('button', { class: 'btn small', text: st.label, onclick: async () => {
    if (st.act === 'talk') { draftInChat(`${START}${t.goal_id}`, `「${t.goal}」的研究卡片`); return; }
    btn.disabled = true;
    try { await ctx.again(); } catch (e) { btn.disabled = false; btn.after(h('span', { class: 'err small', text: e.message })); }
  } });
  return btn;
}

const guess = (label, text) => h('p', { class: 'fit-guess' }, h('span', { class: 'fit-tag', text: label }), text);
const yours = (text) => h('p', { class: 'fit-yours' }, h('span', { class: 'fit-tag', text: '你的卡片' }), `“${text}”`);

const DRAW = {
  borrow: (t, ctx) => h('ul', {}, t.fit.borrow.map((b, i) => {
    const li = ctx.point(b);
    li.append(yours(b.card), guess('Orbit 推断的改法', b.change), adopt(b, `${t.id}.${i + 1}`));
    return li;
  })),
  baseline: (t, ctx) => {
    const b = t.fit.baseline;
    return [guess('Orbit 的看法', b.why ? `${b.label}。${b.why}` : `${b.label}。`),
      b.facts.length ? h('ul', {}, b.facts.map((f) => { const li = ctx.point(f); li.prepend(h('b', { text: `${f.about}：` })); return li; }))
        : h('p', { class: 'muted small', text: '代码、模型、评分方法、资源这几项，论文里没找到能对上的原文。' })];
  },
  overlap: (t, ctx) => h('ul', {}, t.fit.overlap.map((o) => {
    const li = ctx.point(o);
    li.append(yours(o.card), guess('Orbit 建议往哪走', o.way));
    return li;
  })),
};

// 采纳：写进研究卡片的“实验设计”，能撤回。卡片用户自己改过就写不了，把那一行原样给出来，自己贴
function adopt(b, ref) {
  const msg = h('span', { class: 'fit-msg' });
  const btn = h('button', { class: 'btn small', onclick: async () => {
    btn.disabled = true;
    try {
      msg.textContent = (await request({ type: b.adopted ? 'research_unadopt' : 'research_adopt', ref })).text;
      msg.className = 'fit-msg muted';
      b.adopted = !b.adopted;
      name();
    } catch (e) {
      msg.textContent = e.message;
      msg.className = 'fit-msg err';
    }
    btn.disabled = false;
  } });
  const name = () => { btn.textContent = b.adopted ? '撤回采纳' : '采纳到研究卡片'; };
  name();
  return h('div', { class: 'fit-adopt' }, btn, msg);
}
