// 让用户从本机选一个文件，只拿它的路径：网关在同一台电脑上，自己去读。没选返回 null。
import { h } from './dom.js';

export function pickFile(accept) {
  return new Promise((resolve) => {
    const input = h('input', { type: 'file', accept });
    input.addEventListener('change', () => {
      const f = input.files[0];
      resolve(f ? { name: f.name, path: window.gw.pathOf(f) } : null);
    });
    input.addEventListener('cancel', () => resolve(null));
    input.click();
  });
}
