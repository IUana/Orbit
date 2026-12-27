// 任务页的“邀约”一栏：等你决定 → 等朋友回话 → 已定 → 最近一周办完的
import { column, confirmDialog, draftInChat, h, icon, titleBlock } from '/js/ui.js';
import { nextStep, tone, waitingOn } from './view.js';

export function columns(res, act) {
  const col = column('邀约', 'person', res.invites, (r) => row(r, act), '没有邀约。有人约你见面，在对话里转述一句就行。');
  const n = waitingOn(res.invites);
  col.querySelector('.count').textContent = n ? `${n} 件等你` : '';
  return [col];
}

function row(r, act) {
  const step = nextStep(r.stage);
  return h('div', { class: `item-row invite ${r.stage}` },
    h('div', { class: 'body' },
      ...titleBlock(r.title),
      h('div', { class: 'meta' },
        h('span', { class: `pill ${tone(r.stage)}`, text: r.label }),
        r.note ? h('span', { text: r.note }) : null),
      r.todos.length ? h('ul', { class: 'invite-todos' }, r.todos.map((t) => todo(r, t, act))) : null,
      step ? h('button', { class: 'more', type: 'button', text: step, title: '把命令填进对话的输入框，你按发送', onclick: () => draftInChat(`/邀约 ${r.id}`) }) : null),
    step ? h('button', { class: 'icon-btn', title: '取消这个邀约', onclick: async () => {
      if (await confirmDialog('取消邀约', `确定取消「${r.title}」吗？Orbit 不会替你通知对方。`, '取消邀约')) {
        act({ type: 'invite_update', id: r.id, action: 'cancel' });
      }
    } }, icon('x', 15)) : null);
}

// 撞上的一件原有安排。说过怎么处理的才能打勾；还没说的，到对话的卡片上选
function todo(r, t, act) {
  return h('li', { class: t.open ? '' : 'ok' },
    t.open && !t.undecided
      ? h('button', { class: 'check', type: 'button', title: '办完了', onclick: () => act({ type: 'invite_update', id: r.id, action: 'done', n: t.n }) }, icon('check', 11))
      : h('span', { class: 'dot' }, t.open ? null : icon('check', 11)),
    h('span', { text: t.text }), h('small', { text: t.state }));
}
