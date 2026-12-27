// 动态页的纯函数：时间写法、“上次看到这里”画在哪、一条属于哪一类。不碰 DOM，有测试（feed.test.mjs）。

// 类别 → [图标, 名字]
export const KINDS = {
  model: ['chip', '模型'], product: ['box', '产品'], industry: ['building', '行业'], paper: ['book', '论文'],
  hot: ['flame', '近 30 天热议'], repo: ['star', 'GitHub 本周热门'], tutorial: ['tool', '教程'], opinion: ['quote', '观点'], podcast: ['mic', '播客'], article: ['doc', '文章'], rss: ['rss', '订阅'],
};
export const kindOf = (k) => KINDS[k] || KINDS.article;

// 一天之内写“几分钟前”，再早写日期（when 是壳给的写法，按用户时区）
export function ago(ts, now, when) {
  const s = now - ts;
  if (s < 60) return '刚刚';
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
  return when(ts);
}

// 来源那一行。GitHub 项目不是那天发布的，写它是哪天在周榜上看到的；项目名从地址里取，免得标题里漏写
export const fromLine = (p, when) => (p.kind === 'repo' ? `${new URL(p.url).pathname.slice(1)}，${when(p.published)} 在 GitHub 周榜上看到` : `${p.author}，${when(p.published)} 发布`);

// 试用成绩（D84 ⑩）：看过的里用上三成以上、少看不到两成算达标。看过不到 10 条先不下结论
export function trial({ days, seen, used, less }) {
  if (!seen) return `最近 ${days} 天还没有看过的动态。`;
  const pct = (n) => Math.round((n / seen) * 100);
  const line = `最近 ${days} 天看过 ${seen} 条：打开原文、喜欢或讨论过 ${used} 条（${pct(used)}%），少看 ${less} 条（${pct(less)}%）。`;
  if (seen < 10) return `${line}看过 10 条以后再看准不准。`;
  return line + (used / seen >= 0.3 && less / seen < 0.2 ? '达标：用上的满三成，少看的不到两成。' : '还没达标：目标是用上的满三成，少看的不到两成。');
}

// 分隔线画在第几条前面：上面全是没看过的，下面第一条是看过的。全是新的或全看过就不画
export function seenLine(posts) {
  const i = posts.findIndex((p) => !p.fresh);
  return i > 0 ? i : -1;
}
