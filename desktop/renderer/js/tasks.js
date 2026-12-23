// 任务页（D71 ③）：待办任务、即将到来的提醒、学习路径进度。按钮是用户亲手点的，等同斜杠命令。
import { $, h, icon, when } from './dom.js';
import { request } from './gw.js';
import { confirmDialog } from './modal.js';
import { currentSpace } from './space.js';

const SPACE = { study: '学习', life: '生活' };
const KIND = { trip: '行程', path: '学习路径' };

export async function loadTasks() {
  const res = await request({ type: 'tasks_overview' });
  render(res);
}

function render(res) {
  const root = $('#tasks-body');
  root.replaceChildren(...[
    column('待办', 'tasks', res.tasks, taskRow, '没有进行中的任务。规划行程、确认学习路径后会出现在这里。'),
    column('提醒', 'bell', res.reminders, reminderRow, '没有待发的提醒。试试说“明天上午 9 点提醒我交作业”。'),
    // 学习路径只在学习空间里摆出来（D78）
    currentSpace() === 'study' ? column('学习路径', 'study', res.paths, pathRow, '还没有学习路径。说“/路径 RLHF”让我规划一条。') : null].filter(Boolean));
}

function column(title, ic, items, row, empty) {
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
function titleBlock(text) {
  const title = h('div', { class: 'title', text });
  if ((text || '').length <= 80) return [title];
  title.classList.add('clamp');
  const more = h('button', { class: 'more', type: 'button', text: '展开' });
  const toggle = () => { more.textContent = title.classList.toggle('open') ? '收起' : '展开'; };
  title.addEventListener('click', toggle);
  more.addEventListener('click', toggle);
  return [title, more];
}

function taskRow(t) {
  const due = t.deadline || t.expires_at;
  return h('div', { class: 'item-row' },
    h('button', { class: 'check', title: '标记完成', onclick: () => act({ type: 'tasks_update', id: t.id, action: 'done' }) }, icon('check', 14)),
    h('div', { class: 'body' },
      ...titleBlock(t.goal),
      h('div', { class: 'meta' },
        h('span', { class: 'pill', text: KIND[t.kind] || t.kind }),
        h('span', { class: 'pill', text: SPACE[t.space] || t.space }),
        t.status === 'draft' ? h('span', { class: 'pill warn', text: '草稿' }) : null,
        due ? h('span', { text: `${t.deadline ? '截止' : '到期'} ${when(due)}` }) : null)),
    h('button', { class: 'icon-btn', title: '关闭（不删除，晚间不再问）', onclick: () => act({ type: 'tasks_update', id: t.id, action: 'close' }) }, icon('x', 15)));
}

function reminderRow(r) {
  return h('div', { class: 'item-row' },
    h('div', { class: 'time' }, h('div', { class: 'big', text: r.due_at ? when(r.due_at).split(' ').pop() : '—' }),
      h('div', { class: 'small', text: r.due_at ? when(r.due_at).split(' ').slice(0, -1).join(' ') || '今天' : '' })),
    h('div', { class: 'body' },
      ...titleBlock(r.text || r.name),
      h('div', { class: 'meta' }, r.repeat ? h('span', { class: 'pill', text: '重复' }) : null,
        r.kind === 'reminder' ? null : h('span', { class: 'pill', text: '定时任务' }))),
    h('button', { class: 'icon-btn', title: '取消这个提醒', onclick: async () => {
      if (await confirmDialog('取消提醒', `确定取消「${r.text || r.name}」吗？取消后不会再发。`, '取消提醒')) {
        act({ type: 'tasks_cancel_reminder', id: r.id }, '已取消');
      }
    } }, icon('x', 15)));
}

function pathRow(p) {
  const pct = p.total ? Math.round((p.done / p.total) * 100) : 0;
  const bar = h('div', { class: 'progress' }, h('div', { style: { width: `${pct}%` } }));
  return h('div', { class: 'item-row path' },
    h('div', { class: 'body' },
      ...titleBlock(p.goal),
      h('div', { class: 'meta' }, h('span', { text: `${p.done} / ${p.total} 步达标` })),
      bar,
      h('div', { class: 'steps' }, p.steps.map((s) => h('span', {
        class: `step${s.ok ? ' ok' : ''}`, title: s.seen ? `掌握度 L${s.level} · 保持率 ${Math.round(s.retention * 100)}%` : '还没学',
      }, s.ok ? icon('check', 12) : null, s.title)))));
}
