// 对照课题里不碰 DOM 的部分：一个课题现在是什么情况、按钮该写什么。有测试。

// 还没有对照可看时说什么、能点什么；有对照了就只说它是不是按旧卡片写的
export function status(t, running) {
  if (!t.filled) return { text: t.fit ? '这张研究卡片现在是空的，下面是以前对照的。' : '这张研究卡片还空着，没有依据，没法对照。', act: 'talk', label: '用几分钟填好' };
  if (running) return { text: '正在对照，通常一两分钟。' };
  if (t.error) return { text: t.fit ? `${t.error}。下面是上次的。` : `${t.error}。`, act: 'again', label: '再试一次' };
  if (!t.fit) return { text: '还没有对照过。', act: 'again', label: '对照我的课题' };
  return t.stale ? { text: '研究卡片后来改过，下面是按改之前写的。', act: 'again', label: '重新对照' } : null;
}

// 对照的依据够不够，说清楚：卡片哪几项空着、删了几条
export function footnote(t) {
  const out = [];
  if (t.gaps.length) out.push(`卡片里还没写${t.gaps.join('、')}，这几方面没有依据，没有对照。`);
  if (t.fit?.dropped) out.push(`删了 ${t.fit.dropped} 条在原文或卡片里对不上的。`);
  return out.join('');
}

// 有哪几块，空的不出现
export function blocks(fit) {
  if (!fit || fit.relation === 'unrelated') return [];
  return [['borrow', '能借什么，怎么改', fit.borrow.length], ['baseline', '要不要当对比实验', fit.baseline], ['overlap', '和你撞了多少', fit.overlap.length]]
    .filter(([, , has]) => has).map(([key, title]) => ({ key, title }));
}
