// app://local/ 下的路径 → 磁盘上的文件。壳自己的页面在 renderer/；/ext/<名字>/… 是自带扩展的 desktop/ 目录（D83 ⑨）。
// 只认这两处，越界一律 null（主进程回 404）。用户自己写的扩展在 PA_HOME 下，映射不到，所以不能带桌面端脚本。
const path = require('path');

const RENDERER = path.join(__dirname, 'renderer');
const EXTENSIONS = path.resolve(__dirname, '..', 'myagent', 'extensions');

function resolveFile(pathname) {
  let rel;
  try { rel = decodeURIComponent(pathname).replace(/^\/+/, '') || 'index.html'; } catch { return null; }
  const ext = /^ext\/([a-z][a-z0-9_]{1,30})\/(.+)$/.exec(rel);
  const root = ext ? path.join(EXTENSIONS, ext[1], 'desktop') : RENDERER;
  const file = path.resolve(root, ext ? ext[2] : rel);
  return file.startsWith(root + path.sep) ? file : null;
}

module.exports = { RENDERER, EXTENSIONS, resolveFile };
