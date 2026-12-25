// 遗忘曲线：只用 createElementNS / textContent 画。
import { svg as s } from '/js/ui.js';
import { curveSpan, curveTicks, daysUntil, retentionAt } from './curve-scale.js';

// width 用容器的实际宽度：按比例缩放会把字也缩小
// label(days) → 那天的日期文字；onMove(event, days | null) 给悬停提示用
export function forgettingCurve({ half, ago, target, label, onMove, width = 520 }) {
  const W = Math.max(240, width), H = 170, L = 44, R = 14, T = 14, B = 26;
  const span = curveSpan(half, ago, target);
  const X = (v) => L + (v / span) * (W - L - R);
  const Y = (v) => T + (1 - v) * (H - T - B);
  const at = (v) => retentionAt(half, v);
  const line = (a, b) => `M${Array.from({ length: 41 }, (_, i) => { const v = a + ((b - a) * i) / 40; return `${X(v).toFixed(1)},${Y(at(v)).toFixed(1)}`; }).join(' L')}`;
  const cross = s('line', { y1: T, y2: H - B, class: 'cross', visibility: 'hidden' });
  const dot = s('circle', { r: 4.5, class: 'dot', visibility: 'hidden' });
  const due = daysUntil(half, target);
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, class: 'pf-curve', role: 'img',
    'aria-label': `估计现在还记得 ${Math.round(at(ago) * 100)}%，${due <= ago ? '已经该复习' : `${label(due)}该复习`}` },
  [1, 0.5, 0].map((v) => [s('line', { x1: L, x2: W - R, y1: Y(v), y2: Y(v), class: 'grid' }),
    s('text', { x: L - 8, y: Y(v) + 4, 'text-anchor': 'end', text: `${v * 100}%` })]),
  s('line', { x1: L, x2: W - R, y1: Y(target), y2: Y(target), class: 'target' }),
  s('text', { x: W - R, y: Y(target) - 6, 'text-anchor': 'end', text: `低于 ${Math.round(target * 100)}% 就该复习` }),
  s('path', { d: line(0, Math.max(ago, 0.001)), class: 'line' }),
  s('path', { d: line(ago, span), class: 'line ahead' }),
  s('circle', { cx: X(ago), cy: Y(at(ago)), r: 5, class: 'dot' }),
  curveTicks(span, ago).map((v) => s('text', { x: X(v), y: H - 7,
    'text-anchor': v < span * 0.08 ? 'start' : v > span * 0.92 ? 'end' : 'middle', text: v === ago ? '今天' : label(v) })),
  cross, dot);
  svg.addEventListener('pointermove', (e) => {
    const r = svg.getBoundingClientRect();
    const v = Math.max(0, Math.min(span, ((((e.clientX - r.left) / r.width) * W - L) / (W - L - R)) * span));
    for (const el of [cross, dot]) el.setAttribute('visibility', 'visible');
    cross.setAttribute('x1', X(v)); cross.setAttribute('x2', X(v));
    dot.setAttribute('cx', X(v)); dot.setAttribute('cy', Y(at(v)));
    onMove(e, v);
  });
  svg.addEventListener('pointerleave', (e) => {
    for (const el of [cross, dot]) el.setAttribute('visibility', 'hidden');
    onMove(e, null);
  });
  return svg;
}
