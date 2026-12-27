// 任务页“邀约”一栏里的纯函数，有测试（invites.test.mjs）

// 每个阶段接下来做什么：按钮上的字。去不去、怎么处理都在对话的卡片上选，这里只负责带过去
const NEXT = { asking: '去补充', deciding: '去选', waiting: '看拟好的回复', settled: '看详情' };

export const nextStep = (stage) => NEXT[stage] || '';

// 标签的颜色：等用户的醒目一点，定了的是绿的，办完的不加颜色
export const tone = (stage) => ({ asking: 'warn', deciding: 'warn', settled: 'good' }[stage] || '');

// 还开着的邀约有几件事等用户处理：没选的算一件，定了的数没办完的安排
export function waitingOn(rows) {
  return rows.reduce((n, r) => n + (r.stage === 'asking' || r.stage === 'deciding' ? 1 : r.todos.filter((t) => t.open).length), 0);
}
