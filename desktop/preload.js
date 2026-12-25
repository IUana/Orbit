// 页面能用的全部能力就这几个：发一条消息给网关、收网关的消息和连接状态、重连、重启网关、切换浅色 / 深色、用浏览器打开一个 https 来源。
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('gw', {
  send: (msg) => ipcRenderer.invoke('gw:send', msg),
  connect: () => ipcRenderer.invoke('gw:connect'),
  restart: () => ipcRenderer.invoke('gw:restart'),
  open: (url) => ipcRenderer.invoke('gw:open', url),
  setTheme: (mode) => ipcRenderer.invoke('gw:theme', mode),
  onMessage: (fn) => ipcRenderer.on('gw:message', (_e, msg) => fn(msg)),
  onStatus: (fn) => ipcRenderer.on('gw:status', (_e, st) => fn(st)),
});
