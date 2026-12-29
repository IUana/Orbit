// 编码一栏里不碰页面的几样算法，有测试（coding.test.mjs）。能做什么由网关给（actions），这里只定叫法和次序。
export const ACTIONS = {
  merge: { label: '合进来', main: true },
  go: { label: '接着做', main: true },
  diff: { label: '看改动' },
  say: { label: '补一句' },
  stop: { label: '停下' },
  undo: { label: '撤销' },
  drop: { label: '不要了' },
};

const TONES = { running: 'live', paused: 'warn', stopped: 'warn', ready: 'good' };
export const tone = (state) => TONES[state] || '';

// 等用户拿主意的有几件：做完等合的、停下来问的
export const waitingOn = (rows) => rows.filter((r) => ['paused', 'stopped', 'ready'].includes(r.state)).length;
export const working = (rows) => rows.some((r) => ['queued', 'running'].includes(r.state));

// 一行里突出的按钮只有一个：没做完的先突出“接着做”
export function buttons(actions) {
  const main = actions.includes('go') ? 'go' : 'merge';
  const order = main === 'go' ? ['go', ...actions.filter((a) => a !== 'go')] : actions;
  return order.map((a) => ({ action: a, label: ACTIONS[a].label, main: a === main }));
}

export function filesLine(r) {
  if (!r.count) return '';
  const plus = r.files.reduce((n, f) => n + (f.plus || 0), 0);
  const minus = r.files.reduce((n, f) => n + (f.minus || 0), 0);
  return `改了 ${r.count} 个文件${r.count > r.files.length ? '' : `（+${plus} −${minus}）`}`;
}

// 改动逐行上色：开头两行的 --- / +++ 是文件名，不算删和加
export function diffLines(text) {
  return text.split('\n').map((line) => ({
    text: line,
    kind: /^(---|\+\+\+) /.test(line) ? 'file' : line.startsWith('@@') ? 'at' : line.startsWith('+') ? 'add' : line.startsWith('-') ? 'del' : '',
  }));
}

export function mergeText(r) {
  const files = r.files.map((f) => f.path);
  const shown = files.slice(0, 8).join('、') + (r.count > 8 ? ` 等 ${r.count} 个文件` : '');
  return `把 ${shown} 写进 ${r.workspace}。写之前会存一份原来的，${r.days} 天内能撤销；不会提交 git。`
    + (r.runs.length ? `\n\n看清楚再合：${r.runs.join('、')} 合进来以后会自己运行，或者会被别的工具照着做。` : '');
}
