// 论文标注页（D74 A3）：一次标一组（20 篇），给“推荐排序到底有没有变好”攒干净的证据。
// 标注只进评测、不进画像；这篇是随机抽的还是某种排序推上来的，界面一律不显示。标题、摘要都是外部文字，一律 textContent。
import { $, h, icon, request } from '/js/ui.js';

let data = null;
let goalPick = { goal: null, label: null };   // 目标相关度是可选的：没点就只记兴趣
let busy = false;

export const page = {
  id: 'labels', title: '论文标注', icon: 'tag', order: 30, load: loadLabels,
  head: [h('span', { id: 'labels-msg', class: 'flash' })],
  body: [h('div', { id: 'labels-stats' }), h('div', { id: 'labels-body' }, h('p', { class: 'empty', text: '加载中…' }))],
};

async function loadLabels() {
  render(await request({ type: 'labels_overview' }));
}

async function send(msg) {
  if (busy) return;
  busy = true;
  try {
    render(await request(msg));
  } catch (e) {
    flash(e.message, true);
  } finally {
    busy = false;
  }
}

function flash(text, error = false) {
  const el = $('#labels-msg');
  el.className = error ? 'flash err' : 'flash';
  el.textContent = text || '';
  clearTimeout(flash.t);
  flash.t = setTimeout(() => { el.textContent = ''; }, 6000);
}

function render(res) {
  data = res;
  if (!goalPick.goal || !res.goals.some((g) => g.id === goalPick.goal)) goalPick.goal = res.goals[0]?.id || null;
  goalPick.label = null;
  $('#labels-stats').replaceChildren(...statsLine(res.stats, res.goals));
  $('#labels-body').replaceChildren(...(res.item ? itemView(res) : doneView(res)));
}

function statsLine(st, goals) {
  const need = (n) => Math.max(0, st.threshold - n);
  const out = [
    h('span', { class: 'pill', text: `想读 ${st.yes}` }),
    h('span', { class: 'pill', text: `不想读 ${st.no}` }),
    h('span', { class: 'pill', text: `跳过 ${st.skip}` }),
    h('span', { class: st.ready ? 'pill good' : 'muted',
      text: st.ready ? '样本够了，可以跑评测' : `离评测门槛还差：想读 ${need(st.yes)} 篇、不想读 ${need(st.no)} 篇` }),
  ];
  for (const g of goals) if (st.goals[g.id]) out.push(h('span', { class: 'pill', text: `「${g.title}」相关度 ${st.goals[g.id]}` }));
  return out;
}

function itemView(res) {
  const it = res.item;
  const meta = [it.venue, it.year, it.track].filter(Boolean).join(' · ');
  const progress = h('div', { class: 'label-progress' },
    h('div', { class: 'bar' }, h('i', { style: { width: `${Math.round((res.done / Math.max(res.total, 1)) * 100)}%` } })),
    h('span', { class: 'muted', text: `第 ${res.done + 1} / ${res.total} 篇` }));
  const paper = h('article', { class: 'label-paper' },
    h('div', { class: 'muted small', text: meta }),
    h('h2', { class: 'serif', text: it.title }),
    h('p', { class: 'abstract', text: it.abstract }),
    it.url ? h('div', { class: 'faint small', text: it.url }) : null);
  const interest = h('div', { class: 'btn-row label-actions' },
    h('button', { class: 'btn primary', text: '想读（1）', onclick: () => mark('yes') }),
    h('button', { class: 'btn', text: '不想读（2）', onclick: () => mark('no') }),
    h('button', { class: 'btn ghost', text: '跳过（3）', onclick: () => mark('skip') }),
    h('button', { class: 'btn ghost small undo', onclick: () => send({ type: 'labels_undo' }),
      disabled: res.done === 0 }, icon('undo', 14), '撤回上一篇'));
  return [progress, paper, ...goalRow(res), interest];
}

function goalRow(res) {
  if (!res.goals.length) return [];
  const sel = res.goals.length > 1 ? h('select', { onchange: (e) => { goalPick.goal = e.target.value; } },
    ...res.goals.map((g) => h('option', { value: g.id, text: g.title, selected: g.id === goalPick.goal })))
    : h('span', { text: `「${res.goals[0].title}」` });
  const btns = Object.entries(res.goal_labels).map(([k, label]) => h('button', {
    class: 'btn small toggle', dataset: { k }, text: label,
    onclick: (e) => {
      goalPick.label = goalPick.label === k ? null : k;
      for (const b of e.target.parentElement.querySelectorAll('.toggle')) b.classList.toggle('on', b.dataset.k === goalPick.label);
    },
  }));
  return [h('div', { class: 'label-goal' },
    h('span', { class: 'muted', text: '对科研目标（可选）：' }), sel, h('div', { class: 'btn-row' }, ...btns))];
}

function mark(interest) {
  if (!data?.item) return;
  const msg = { type: 'labels_set', key: data.item.key, interest };
  if (goalPick.goal && goalPick.label) Object.assign(msg, { goal_id: goalPick.goal, goal_label: goalPick.label });
  send(msg);
}

function doneView(res) {
  const start = h('button', { class: 'btn primary', text: res.total ? '再来一组（20 篇）' : '开始标注（一组 20 篇）' });
  start.addEventListener('click', async () => {
    start.disabled = true;
    start.textContent = '正在抽论文…';
    await send({ type: 'labels_batch' });
  });
  return [h('div', { class: 'empty label-intro' },
    h('p', { text: res.total ? '这一组标完了，谢谢！' : '从顶会论文池里抽一组没推送过的论文，你只要说想不想读。' }),
    h('p', { class: 'muted', text: '这些标注只用来检验“推荐排序有没有变好”，不会改变你的早报。'
      + '有科研目标时，可以顺手标这篇该不该打扰你，用来检验科研跟踪。' }),
    h('p', { class: 'muted', text: `候选池里还有 ${res.pool} 篇可标。` }),
    res.pool ? start : null)];
}

// 1 / 2 / 3 快捷键：只在标注页可见、焦点不在输入框里时生效
document.addEventListener('keydown', (e) => {
  if (!$('#page-labels')?.classList.contains('active') || !data?.item) return;
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName) || e.ctrlKey || e.metaKey || e.altKey) return;
  const k = { 1: 'yes', 2: 'no', 3: 'skip' }[e.key];
  if (k) {
    e.preventDefault();
    mark(k);
  }
});
