// 任务页的“编码”一栏（D98）：在后台沙箱里做的活，做到哪了、排在第几、做完等你合。文件名和改动来自沙箱，一律 textContent。
import { closeModal, column, confirmDialog, h, openModal, request, state, titleBlock, when } from '/js/ui.js';
import { buttons, diffLines, filesLine, mergeText, tone, waitingOn, working } from './view.js';

const POLL = 4000;              // 有正在做的时，隔多久看一次
let timer = 0;

export function columns(res, act) {
  return [draw(res.coding || [], act)];
}

function draw(rows, act) {
  const col = column('编码', 'box', rows, (r) => row(r, act), '没有编码任务。在对话里说要改哪个项目、改什么，它会在后台做。');
  const n = waitingOn(rows);
  col.querySelector('.count').textContent = n ? `${n} 件等你` : '';
  clearTimeout(timer);
  if (working(rows)) timer = setTimeout(() => poll(col, rows, act), POLL);
  return col;
}

// 只换这一栏，别的栏不动；离开任务页、断线了就先不问，网关没说变就不重画
async function poll(col, rows, act) {
  if (!col.isConnected) return;
  let now = rows;
  if (col.offsetParent && state.connected) {
    try { now = (await request({ type: 'coding_now' })).coding; } catch { /* 下次再问 */ }
  }
  if (!col.isConnected) return;
  if (JSON.stringify(now) === JSON.stringify(rows)) timer = setTimeout(() => poll(col, rows, act), POLL);
  else col.replaceWith(draw(now, act));
}

function row(r, act) {
  const files = filesLine(r);
  return h('div', { class: `item-row coding ${r.state}` },
    h('div', { class: 'body' },
      ...titleBlock(r.task),
      h('div', { class: 'meta' },
        h('span', { class: `pill ${tone(r.state)}`, text: r.label }),
        h('span', { text: `${r.id} · ${r.project}` }),
        files ? h('span', { text: files }) : null,
        r.tests ? h('span', { text: r.tests }) : null),
      r.note ? h('p', { class: 'coding-note', text: r.note }) : null,
      h('div', { class: 'coding-acts' },
        buttons(r.actions).map((b) => h('button', { class: `btn small${b.main ? ' primary' : ' ghost'}`, type: 'button', text: b.label, onclick: () => press(r, b.action, act) })),
        r.until ? h('small', { text: `${r.state === 'merged' ? '能撤销到' : '留到'} ${when(r.until).replace(/ \d\d:\d\d$/, '')}` }) : null)));
}

async function press(r, action, act) {
  const go = (more = {}) => act({ type: 'coding_act', id: r.id, rev: r.rev, action, ...more });
  if (action === 'diff') return look(r, act);
  if (action === 'say') return say(r, go);
  if (action === 'merge' && !await confirmDialog('合进原项目', mergeText(r), '合进来')) return undefined;
  if (action === 'drop' && !await confirmDialog('不要这份结果', `编号 ${r.id} 在沙箱里改的东西会删掉，找不回来。原项目没有动过。`, '不要了')) return undefined;
  if (action === 'undo' && !await confirmDialog('撤销合并', `把 ${r.workspace} 里合进去的 ${r.count} 个文件放回原样。合完之后又改过的不动。`, '撤销')) return undefined;
  return go();
}

function say(r, go) {
  const text = h('textarea', { rows: 3, 'aria-label': '补一句', placeholder: '比如：顺便把 README 也改了' });
  openModal([
    h('h3', { text: `给编号 ${r.id} 补一句` }),
    h('p', { class: 'muted', text: r.state === 'running' ? '它做完手上这一步就会看到。' : '轮到它做的时候会看到。' }),
    text,
    h('div', { class: 'row-end' },
      h('button', { class: 'btn ghost', type: 'button', text: '算了', onclick: closeModal }),
      h('button', { class: 'btn primary', type: 'button', text: '转给它', onclick: () => { if (text.value.trim()) { closeModal(); go({ text: text.value.trim() }); } } })),
  ]);
  text.focus();
}

async function look(r, act) {
  const box = h('pre', { class: 'coding-diff', text: '正在取…' });
  const foot = h('div', { class: 'row-end' }, h('button', { class: 'btn ghost', type: 'button', text: '关上', onclick: closeModal }));
  openModal([h('h3', { text: `编号 ${r.id} 的改动` }), h('p', { class: 'muted', text: r.workspace }), box, foot], { wide: true });
  let res;
  try { res = await request({ type: 'coding_diff', id: r.id }); } catch (e) { box.textContent = e.message; return; }
  box.replaceChildren(...diffLines(res.text).map((ln) => h('span', { class: ln.kind, text: `${ln.text}\n` })));
  const now = res.coding.find((x) => x.id === r.id);
  if (now?.actions.includes('merge')) foot.append(h('button', { class: 'btn primary', type: 'button', text: '合进来', onclick: () => press(now, 'merge', act) }));
}
