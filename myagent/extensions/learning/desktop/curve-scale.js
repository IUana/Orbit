// 遗忘曲线的几何计算（D76）：纯函数，不需要 DOM，同目录的 curve.test.mjs 直接测。
export const retentionAt = (half, days) => 2 ** (-Math.max(0, days) / Math.max(1, half || 1));
export const daysUntil = (half, target) => Math.max(1, half || 1) * Math.log2(1 / target);

// 横轴天数：至少一周；复习过很久的、半衰期很长的，都要能看到“今天”和到期点
export function curveSpan(half, ago, target) {
  return Math.max(7, Math.ceil(ago * 1.35), Math.ceil(daysUntil(half, target) * 1.3));
}

// 横轴刻度：今天必须有；起点、终点离今天太近就让位
export function curveTicks(span, ago) {
  return [ago, ...[0, span].filter((v) => Math.abs(v - ago) >= span * 0.16)].sort((a, b) => a - b);
}
