// 画像页最上面的重点清单（D100）：主线、同时在做、先放着。点一件，右边出原话和能做的事；早报和定时任务都照它走。
// 改动走 focus_action，和敲 /重点 是同一个操作。文字一律 textContent。
import { h } from './dom.js';
import { request } from './gw.js';
import { btn, head, link, muted } from './profile-kit.js';
import { short, whenText } from './profile-scene.js';
import { draftInChat } from './sidebar.js';

const EMPTY = { main: '还没定主线', side: '没有', parked: '没有' };
const TO = { main: '当主线', side: '同时在做', parked: '先放着', done: '做完了' };
const view = { id: null, note: null, busy: false, skip: new Set() };        // skip：连带检查里去掉勾的“编号:第几处”

export function focusBlock(data, render) {
  const f = data.focus;
  const act = async (action, id, arg) => {
    if (view.busy) return;
    view.busy = true;
    render();
    try {
      const res = await request({ type: 'focus_action', action, id, arg }, action === 'tidy' ? 90000 : 15000);
      data.focus = res.focus;
      view.note = { text: res.text.split('\n')[0], undo: ['level', 'until'].includes(action) };
    } catch (e) {
      view.note = { text: e.message, bad: true };
    }
    view.busy = false;
    render();
  };
  const note = view.note ? h('p', { class: `small pf-note${view.note.bad ? ' bad' : ''}`, role: 'status' }, view.note.text, ' ',
    view.note.undo ? link('撤回', () => act('undo')) : null) : null;
  if (f.draft) return draft(f.draft, act, note);
  if (!f.started) {
    const more = (f.changes || []).map((c) => change(c, act, render));
    return [more.length ? h('div', { class: 'pf-changes' }, more) : null, start(f, act, note)];
  }

  const cur = f.items.find((x) => x.id === view.id) || f.items[0];
  const pick = (x) => { view.id = x.id; render(); document.querySelector('.pf-item.on')?.focus({ preventScroll: true }); };
  const item = (x) => h('button', { class: `pf-item ${x.level}${x === cur ? ' on' : ''}`, 'aria-pressed': String(x === cur), onclick: () => pick(x) },
    h('span', { class: x.level === 'main' ? 'pf-serif' : null, text: x.text }), h('small', { class: x.over ? 'over' : null, text: whenText(x, data.today) }));
  return h('section', { class: 'pf-focus' },
    (f.changes || []).length ? h('div', { class: 'pf-changes' }, f.changes.map((c) => change(c, act, render))) : null,
    h('div', {}, Object.entries(f.levels).map(([k, name]) => {
      const rows = f.items.filter((x) => x.level === k);
      return h('div', { class: 'pf-level' }, h('h4', { text: name }), h('div', {}, rows.length ? rows.map(item) : muted(EMPTY[k])));
    }), note),
    cur ? h('aside', { class: 'pf-margin' }, h('h3', { text: cur.text }),
      cur.quote ? h('blockquote', { class: 'pf-serif', text: `“${cur.quote}”` }) : null,
      muted(`${short(cur.since)} 起${cur.next ? `，做完接着做「${cur.next}」` : ''}`),
      h('div', { class: 'pf-row' }, Object.entries(TO).filter(([k]) => k !== cur.level).map(([k, t]) => h('button', { class: 'btn small', text: t, disabled: view.busy, onclick: () => act('level', cur.id, k) }))),
      cur.level === 'parked' ? null : h('label', { class: 'pf-until small' }, '做到哪天 ',
        h('input', { type: 'date', value: cur.until || '', min: data.today, disabled: view.busy, onchange: (e) => act('until', cur.id, e.target.value) }))) : null,
    h('p', { class: 'muted small pf-foot' }, '早报先排主线，先放着的不再提醒。', link('加一件', () => draftInChat('/重点 同时 '))));
}

// 改了主意之后牵连到的几处：等着点头的能勾选，改好的能放回原样
function change(c, act, render) {
  const open = c.places.filter((p) => p.state === 'open');
  const key = (p) => `${c.id}:${p.n}`;
  const picked = open.filter((p) => !view.skip.has(key(p)));
  const flip = (p) => { if (!view.skip.delete(key(p))) view.skip.add(key(p)); render(); };
  if (c.state === 'done') {
    const done = c.places.filter((p) => p.state === 'done');
    return h('details', { class: 'pf-change small' }, h('summary', { text: `跟着改了 ${done.length} 处：${c.title}` }),
      h('ul', {}, done.map((p) => h('li', { class: 'muted', text: p.text }))), link('放回原样', () => act('back', c.id)));
  }
  return h('div', { class: 'pf-change open' }, h('h4', { text: c.title }),
    h('ul', {}, c.places.filter((p) => ['open', 'tip'].includes(p.state)).map((p) => h('li', {}, p.state === 'tip' ? h('p', { class: 'muted small', text: p.text })
      : h('label', {}, h('input', { type: 'checkbox', checked: picked.includes(p), disabled: view.busy, onchange: () => flip(p) }), h('span', { text: p.text }))))),
    h('div', { class: 'pf-row' }, h('button', { class: 'btn small primary', text: picked.length === open.length ? '都改' : `改这 ${picked.length} 处`, disabled: view.busy || !picked.length,
      onclick: () => act('apply', c.id, picked.map((p) => p.n).join(',')) }), h('button', { class: 'btn small', text: '都不改', disabled: view.busy, onclick: () => act('skip', c.id) })));
}

// 还没有清单：说一句话就行；以前那一块文字可以理一份草稿
function start(f, act, note) {
  return h('section', { class: 'pf-empty pf-start' }, h('h3', { text: '最近在忙什么？' }),
    h('p', { text: f.old.length ? `以前记的近期重心有 ${f.old.length} 行，有的可能早就过去了。理成一份短清单，早报和提醒就照它走。`
      : '跟它说一句“最近主要在准备期末，到 1 月 10 日”，早报和提醒就照着走。' }),
    f.old.length ? h('ul', {}, f.old.map((t) => h('li', { class: 'muted small', text: t }))) : null,
    h('div', { class: 'pf-row' }, f.old.length ? h('button', { class: 'btn small primary', text: view.busy ? '正在理…' : '理成清单', disabled: view.busy, onclick: () => act('tidy') }) : null,
      btn('自己说一句', () => draftInChat('最近主要在忙'))), note);
}

function draft(rows, act, note) {
  return h('section', { class: 'pf-empty pf-start' }, head('这份清单对吗？'),
    h('ul', {}, rows.map((r) => h('li', {}, h('b', { text: `${r.label}：${r.text}` }), r.until ? `（到 ${short(r.until)}）` : null, h('div', { class: 'muted small', text: `来自：${r.from}` })))),
    muted('没写进来的旧内容会收起来，不删。'),
    h('div', { class: 'pf-row' }, h('button', { class: 'btn small primary', text: '就用这份', disabled: view.busy, onclick: () => act('use') }), btn('都不要', () => act('drop'))), note);
}
