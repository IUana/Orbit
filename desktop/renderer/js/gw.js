// 和网关通信：带 req 的请求由网关原样带回，用它对上请求和回复；其余消息按 type 分发给订阅者。

let reqSeq = 0;
const waiting = new Map();
const handlers = new Map();
export const state = { connected: false, status: {}, commands: [] };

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
  if (msg.type === 'welcome') {
    state.commands = msg.commands || [];
    state.status = msg.status || {};
  } else if (msg.type === 'status') {
    state.status = { ...msg };
  }
  emit(msg.type, msg);
  emit('*', msg);
});

window.gw.onStatus((st) => {
  state.connected = st.state === 'connected';
  emit('connection', st);
});
