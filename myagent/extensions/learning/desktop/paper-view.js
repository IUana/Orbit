// 论文页“弄懂它”里不碰 DOM 的部分：一个概念现在是什么情况、按钮写什么。有测试。
const LEVELS = ['还没考过', '能复述', '能解释', '能应用'];

// 概念名旁边那个小标签。没加进来的、名字又没撞上已有知识点的，不用标
export function badge(item) {
  if (!item.spot) return '';
  if (!item.added) return '知识点里已经有';
  if (!item.spot.seen) return '已加进知识点，还没考过';
  return item.spot.level ? LEVELS[item.spot.level] : '上次没答上来';
}

// 还能勾的、已经加进来的各有几个；考考我只在加过之后出现
export function counts(items) {
  const added = items.filter((it) => it.added).length;
  return { open: items.length - added, added };
}

export const addLabel = (n) => (n ? `加进知识点（${n} 个）` : '加进知识点');
