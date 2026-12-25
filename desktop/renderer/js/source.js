// “原文”按钮（D84）：整个桌面端唯一能打开网页的地方。地址只能来自来源数据，不能是模型写的；
// 按钮上写的域名和真正打开的地址出自同一次解析，看到哪个域名就去哪个域名。只认 https，主进程还会再查一遍。
import { h, icon } from './dom.js';

export function parseSource(text) {
  let u;
  try { u = new URL(String(text)); } catch { return null; }
  // 带用户名的地址（https://apple.com@evil.example）和裸 IP 都是钓鱼的常见写法
  if (u.protocol !== 'https:' || u.username || u.password || !/\.[a-z][a-z0-9-]*$/i.test(u.hostname)) return null;
  return { url: u.href, host: u.hostname.replace(/^www\./, '') };
}

export function sourceButton(text, { label = '原文', onopen } = {}) {
  const s = parseSource(text);
  if (!s) return h('span', { class: 'muted small', text: '原文地址不是 https，打不开' });
  return h('button', { class: 'source-btn', title: `用浏览器打开 ${s.url}`, onclick: async () => {
    if (await window.gw.open(s.url)) onopen?.();
  } }, icon('external', 15), h('span', { text: label ? `${label} · ${s.host}` : s.host }));
}
