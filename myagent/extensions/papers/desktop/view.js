// 论文页里不碰 DOM 的部分：一行写什么状态、笔记分哪几节、同一个出处怎么写。有测试。

// 待读里的一行现在是什么情况；没什么可说的给 null
export function status(row) {
  if (row.reading) return { text: '正在读…', cls: 'live' };
  if (row.waiting) return { text: '排着，马上读', cls: 'live' };
  if (row.state === 'failed') return { text: '读不了', cls: 'bad' };
  return row.error ? { text: '上次没读成', cls: 'warn' } : null;
}

// 一组论文平时只列前几篇，点了标题才全列。more：有没有必要给展开的标志
export const FEW = 3;
export function fold(rows, open) {
  const more = rows.length > FEW;
  return { more, open: more && open, rows: more && !open ? rows.slice(0, FEW) : rows };
}

// 笔记的节，空的不出现。“哪里不成立”由作者承认的和 Orbit 看出来的两半合成，两半分开标
export function sections(note, titles) {
  const get = (key) => note.sections[key] || [];
  const out = ['problem', 'before', 'idea', 'how', 'threat', 'evidence'].filter((k) => get(k).length)
    .map((k) => ({ key: k, title: titles[k], groups: [{ points: get(k) }] }));
  const weak = [['limits', '作者自己承认的'], ['doubts', 'Orbit 看出来的，不一定对']].filter(([k]) => get(k).length)
    .map(([k, label]) => ({ label, points: get(k) }));
  if (weak.length) out.push({ key: 'weak', title: '哪里不成立', groups: weak });
  return out;
}

// 一条要点的出处：依据那句，数字在别处的再加一处
export const sources = (p) => [{ ...p, label: source(p) }, ...(p.more ? [{ ...p.more, label: `数字：${source(p.more)}` }] : [])];
export const source = (p) => (p.kind === 'table' ? `${p.where} 的表` : p.kind === 'figure' ? `${p.where} 的图注` : p.where);

// 核对这件事要说清楚：核对的是依据那句原文，不是中文转述；删了几条、有没有截断
export function checked(note) {
  const parts = ['每条的依据都在原文里逐字找到了，转述仍可能有偏差'];
  if (note.dropped) parts.push(`删了 ${note.dropped} 条对不上的`);
  if (note.cut) parts.push('正文太长，最后一段没读到');
  return `${parts.join('，')}。附录没读。`;
}

// 一次追问里没找到的部分怎么说：论文没讲、没看全、模型写的对不上原文，是三回事
export function missing(a) {
  const out = [];
  if (a.unsaid) out.push(`${a.all ? '论文没讲' : '看过的部分没讲（附录没有全看）'}：${a.unsaid}`);
  else if (!a.points.length && !a.dropped) out.push(a.all ? '论文没讲。' : '看过的部分没讲，附录没有全看。');
  if (a.dropped) out.push(`删了 ${a.dropped} 条和原文对不上的。`);
  return out.join(' ');
}

// http 的 arXiv 地址也能开成 https；别的不动，交给“原文”按钮自己把关
export const https = (url) => String(url || '').replace(/^http:\/\/(arxiv\.org|www\.usenix\.org)\//, 'https://$1/');
