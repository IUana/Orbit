// 任务页（D71 ③）：一栏一栏的清单。每一栏归哪个扩展管，就由它来画（D83）：
// ui.part('tasks', { order, columns: (data, act) => [column(标题, 图标, 条目, 画一行的函数, 空着时的说明)] })
// act(msg)：按钮是用户亲手点的，等同斜杠命令；请求的回复带着整页的新数据和一句 text。
import { $, h, icon } from './dom.js';
import { parts } from './extensions.js';
import { request } from './gw.js';

export async function loadTasks() {
  render(await request({ type: 'tasks_overview' }));
}

function render(res) {
  $('#tasks-body').replaceChildren(...parts('tasks').flatMap((p) => p.columns(res, act)));
}

export function column(title, ic, items, row, empty) {
  return h('section', { class: 'col' },
    h('header', {}, icon(ic, 17), h('h3', { text: title }), h('span', { class: 'count', text: items.length || '' })),
    items.length ? h('div', { class: 'col-list' }, items.map(row)) : h('p', { class: 'empty', text: empty }));
}

async function act(msg, okText) {
  try {
    const res = await request(msg);
    render(res);
    flash(res.text || okText);
  } catch (e) {
    flash(e.message, true);
  }
}

function flash(text, error = false) {
  const el = $('#tasks-msg');
  el.className = error ? 'flash err' : 'flash';
  el.textContent = text;
  clearTimeout(flash.t);
  flash.t = setTimeout(() => { el.textContent = ''; }, 5000);
}

// 长文字默认收成 4 行，点文字或“展开”切换；短的原样显示
export function titleBlock(text) {
  const title = h('div', { class: 'title', text });
  if ((text || '').length <= 80) return [title];
  title.classList.add('clamp');
  const more = h('button', { class: 'more', type: 'button', text: '展开' });
  const toggle = () => { more.textContent = title.classList.toggle('open') ? '收起' : '展开'; };
  title.addEventListener('click', toggle);
  more.addEventListener('click', toggle);
  return [title, more];
}
