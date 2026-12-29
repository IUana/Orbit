// 页面能用的全部能力就这几个：发一条消息给网关、收网关的消息和连接状态、重连、重启网关、切换浅色 / 深色、用浏览器打开一个 https 来源、
// 问用户亲手选的那个文件在哪（只对文件选择框给的 File 有效，页面拿不到别的路径）。
const { contextBridge, ipcRenderer, webUtils } = require('electron');

contextBridge.exposeInMainWorld('gw', {
  send: (msg) => ipcRenderer.invoke('gw:send', msg),
  connect: () => ipcRenderer.invoke('gw:connect'),
  restart: () => ipcRenderer.invoke('gw:restart'),
  open: (url) => ipcRenderer.invoke('gw:open', url),
  pathOf: (file) => webUtils.getPathForFile(file),
  setTheme: (mode) => ipcRenderer.invoke('gw:theme', mode),
  onMessage: (fn) => ipcRenderer.on('gw:message', (_e, msg) => fn(msg)),
  onStatus: (fn) => ipcRenderer.on('gw:status', (_e, st) => fn(st)),
});
