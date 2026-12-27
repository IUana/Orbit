// 和网关通信：带 req 的请求由网关原样带回，用它对上请求和回复；其余消息按 type 分发给订阅者。

let reqSeq = 0;
const waiting = new Map();
const handlers = new Map();
export const state = { connected: false, status: {}, commands: [], names: {}, features: [] };

export function request(msg, timeout = 60000) {
  const req = `r${++reqSeq}`;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { waiting.delete(req); reject(new Error('网关没有回应。刚更新过 Orbit 的话，到设置里点“重启网关”')); }, timeout);
    waiting.set(req, { resolve, reject, timer });
    window.gw.send({ ...msg, req }).catch((e) => { clearTimeout(timer); waiting.delete(req); reject(e); });
  });
}

export function send(msg) {
  return window.gw.send(msg);
}

export function on(type, fn) {
  if (!handlers.has(type)) handlers.set(type, []);
  handlers.get(type).push(fn);
}

function emit(type, payload) {
  for (const fn of handlers.get(type) || []) {
    try { fn(payload); } catch (e) { console.error(e); }
  }
}

window.gw.onMessage((msg) => {
  if (msg.req) {
    const w = waiting.get(msg.req);
    if (w) {
      waiting.delete(msg.req);
      clearTimeout(w.timer);
      if (msg.type === 'error') w.reject(new Error(msg.text || '出错了'));
      else w.resolve(msg);
      return;
    }
  }
  if (msg.type === 'welcome' || msg.type === 'catalog') {      // catalog：开关了扩展
    state.commands = msg.commands || [];
    state.names = msg.names || {};
  }
  if (msg.type === 'welcome') {
    state.status = msg.status || {};
    state.features = msg.features || [];
  }
  else if (msg.type === 'status') {
    state.status = { ...msg };
  }
  emit(msg.type, msg);
  emit('*', msg);
});

// ---------- 内部名字 → 中文叫法：网关连上时给的一张表（personal/names.py 和各扩展清单的 [names]） ----------
export const label = (name) => state.names[name];
export const sourceLabel = (source) => label(source) || (source ? '提醒' : '主动消息');
// 工具在做什么：表里 "quiz_*" 管这个开头的全部工具，对得上几个时取最长的
export function verb(tool) {
  const hits = Object.keys(state.names).filter((k) => k.endsWith('*') && (tool || '').startsWith(k.slice(0, -1)));
  return hits.length ? state.names[hits.sort((a, b) => b.length - a.length)[0]] : '调用工具';
}

window.gw.onStatus((st) => {
  state.connected = st.state === 'connected';
  emit('connection', st);
});
