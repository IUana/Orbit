// 执行轨迹页的几何和时间写法：纯函数，test/trace.test.mjs 离线测。

// 毫秒 → 人话。一秒以内给毫秒，一分钟以内给一位小数，再往上只给到秒 / 分
export function dur(ms) {
  if (ms < 1) return '不到 1 毫秒';
  if (ms < 1000) return `${Math.round(ms)} 毫秒`;
  if (ms < 59950) return `${(ms / 1000).toFixed(1)} 秒`;
  const s = Math.round(ms / 1000);
  if (s < 3600) return s % 60 ? `${Math.floor(s / 60)} 分 ${s % 60} 秒` : `${s / 60} 分`;
  const m = Math.round(s / 60);
  return m % 60 ? `${Math.floor(m / 60)} 小时 ${m % 60} 分` : `${m / 60} 小时`;
}

// 一条时间条的左边界和宽度（百分比）。很短的也留一点宽度，不然看不见；贴着右边时往左让，不画出界
const MIN = 0.6;
export function bar(offset, duration, total) {
  if (!(total > 0)) return { left: 0, width: 100 };
  const width = Math.min(100, Math.max(MIN, (duration / total) * 100));
  const left = Math.min(100 - width, Math.max(0, (offset / total) * 100));
  return { left, width };
}
