// 任务页里的两栏：待办任务、即将到来的提醒
import { column, confirmDialog, h, icon, titleBlock, when } from '/js/ui.js';

const SPACE = { study: '学习', life: '生活' };
const KIND = { trip: '行程', path: '学习路径' };

export const columns = (res, act) => [
  column('待办', 'tasks', res.tasks, (t) => taskRow(t, act), '没有进行中的任务。规划行程、确认学习路径后会出现在这里。'),
  column('提醒', 'bell', res.reminders, (r) => reminderRow(r, act), '没有待发的提醒。试试说“明天上午 9 点提醒我交作业”。')];

function taskRow(t, act) {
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

function reminderRow(r, act) {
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
