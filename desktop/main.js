// Orbit 桌面壳：Electron 主进程（D70 一期最简壳 → D71 界面改版 → D72 改名 Orbit）。
//
// 分工：Python 网关仍是唯一负责调度和写库的进程（D55）；这个壳只是又一个本机渠道客户端。
// 渲染进程不能开 TCP，所以由主进程连网关的本机渠道（127.0.0.1 + token，每行一条 JSON），
// 再经 preload 暴露的最小接口和页面互传消息。页面里没有 Node 能力（contextIsolation + sandbox）。
//
// 页面走自定义的 app:// 协议而不是 file://：ES modules 在 file:// 下是 null origin，加载不稳；
// app:// 注册成 standard + secure，CSP 的 'self' 就是它。哪个路径对应哪个文件见 files.js，越界一律 404。
//
// 开发时这样跑（General 环境）：
//   set MYAGENT_PYTHON=<你的 Python 环境>\python.exe
//   cd desktop && npm install && npm start
// 二期再用 PyInstaller 把网关打成 sidecar，这里改成启动打包好的 exe。
const { app, BrowserWindow, ipcMain, nativeTheme, protocol, shell, net: enet } = require('electron');
const { execFile } = require('child_process');
const fs = require('fs');
const net = require('net');
const path = require('path');
const { RENDERER, resolveFile, safeUrl } = require('./files.js');
const { pathToFileURL } = require('url');

const REPO = path.resolve(__dirname, '..');
const PYTHON = process.env.MYAGENT_PYTHON || 'python';
const TITLEBAR_H = 44;
// 标题栏叠加按钮的底色要和页面一致（页面 CSS 里 --bg 同值）
const OVERLAY = { light: { color: '#fdfefe', symbolColor: '#2a3440' }, dark: { color: '#111823', symbolColor: '#dbe3ec' } };

protocol.registerSchemesAsPrivileged([
  { scheme: 'app', privileges: { standard: true, secure: true, supportFetchAPI: true } },
]);

let win = null;
let sock = null;
let home = null;
let buffer = '';
let farewell = false;      // 网关自己说了再见（orbit stop）：不去等它回来
let waiting = 0;           // 正在等网关回来的是第几次；手动重启、重新连接时作废

function py(args, timeout = 60000) {
  // 在仓库根目录跑 python -m ...：网关、pa 命令都从这里找到 myagent 包
  return new Promise((resolve, reject) => {
    execFile(PYTHON, args, { cwd: REPO, timeout, windowsHide: true, env: { ...process.env, PYTHONIOENCODING: 'utf-8' } },
      (err, stdout, stderr) => (err ? reject(new Error((stderr || err.message).trim())) : resolve(stdout.trim())));
  });
}

async function resolveHome() {
  // PA_HOME 可能写在仓库 .env 里：让 Python 按网关同样的规则算出来，只取路径
  if (!home) home = await py(['-c', 'from myagent.personal.settings import load_env; print(load_env())']);
  return home;
}

function status(state, text = '') {
  if (win && !win.isDestroyed()) win.webContents.send('gw:status', { state, text });
}

function readState() {
  try {
    return JSON.parse(fs.readFileSync(path.join(home, 'gateway.json'), 'utf-8'));
  } catch {
    return null;
  }
}

function connectOnce(st) {
  return new Promise((resolve, reject) => {
    const s = net.createConnection({ host: '127.0.0.1', port: st.port }, () => {
      s.write(JSON.stringify({ type: 'hello', token: st.token, client: 'desktop', proto: 1 }) + '\n');
      resolve(s);
    });
    s.once('error', reject);
  });
}

async function connect() {
  waiting += 1;
  status('connecting', '正在连接网关…');
  await resolveHome();
  let st = readState();
  let s = null;
  if (st) s = await connectOnce(st).catch(() => null);
  if (!s) {
    status('connecting', '正在启动网关…');
    await py(['-m', 'myagent.pa', 'start']).catch((e) => status('error', `网关启动失败：${e.message}`));
    st = readState();
    if (!st) throw new Error('网关没有启动起来');
    s = await connectOnce(st);
  }
  attach(s);
}

// 网关意外停了，守护进程隔几秒会把它拉起来（D97）：等它，连上就接着用。不在这里启动它，免得和 orbit stop 对着干
async function comeBack() {
  const mine = ++waiting;
  status('disconnected', '和网关断开了，正在等它自己起来');
  for (let i = 0; i < 90; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    if (mine !== waiting) return;
    const st = readState();
    const s = st ? await connectOnce(st).catch(() => null) : null;
    if (mine !== waiting) { if (s) s.destroy(); return; }
    if (s) { attach(s); return; }
  }
  status('error', '网关一直没有起来。到设置里点“重启网关”，或者用 orbit status 看原因');
}

function attach(s) {
  sock = s;
  buffer = '';
  farewell = false;
  s.setEncoding('utf8');
  s.on('data', (chunk) => {
    buffer += chunk;
    let i;
    while ((i = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, i);
      buffer = buffer.slice(i + 1);
      if (!line.trim()) continue;
      try {
        const msg = JSON.parse(line);
        if (msg.type === 'bye') farewell = true;
        if (win && !win.isDestroyed()) win.webContents.send('gw:message', msg);
      } catch { /* 忽略坏行 */ }
    }
  });
  s.on('close', () => {
    if (sock !== s) return;
    sock = null;
    if (farewell) status('disconnected', '和网关的连接断开了');
    else comeBack();
  });
  status('connected', '');
}

function send(msg) {
  // 只转发对象、只认字符串 type：页面不能借这条通道写别的东西
  if (!msg || typeof msg !== 'object' || typeof msg.type !== 'string') throw new Error('bad message');
  if (!sock) throw new Error('没有连上网关');
  sock.write(JSON.stringify(msg) + '\n');
}

async function restart() {
  waiting += 1;              // 别再等它自己起来了，这里会重新连
  status('connecting', '正在重启网关…');
  if (sock) {
    sock.destroy();
    sock = null;
  }
  await py(['-m', 'myagent.pa', 'stop'], 60000).catch(() => {});
  await connect();
}

function applyOverlay() {
  if (!win || win.isDestroyed()) return;
  try {
    win.setTitleBarOverlay({ ...OVERLAY[nativeTheme.shouldUseDarkColors ? 'dark' : 'light'], height: TITLEBAR_H });
  } catch { /* 非 Windows / 不支持叠加时忽略 */ }
}

ipcMain.handle('gw:send', (_e, msg) => send(msg));
ipcMain.handle('gw:connect', () => connect().then(() => true, (e) => { status('error', e.message); return false; }));
ipcMain.handle('gw:restart', () => restart().then(() => true, (e) => { status('error', e.message); return false; }));
// 用系统浏览器打开来源（D84）：只有写着域名的“原文”按钮会用到，别处的链接照旧不可点
ipcMain.handle('gw:open', (_e, text) => {
  const url = safeUrl(text);
  return url ? shell.openExternal(url).then(() => true, () => false) : false;
});
// 外观（D71 ①）：system / light / dark。改 themeSource 会让页面的 prefers-color-scheme 跟着变
ipcMain.handle('gw:theme', (_e, mode) => {
  nativeTheme.themeSource = ['light', 'dark'].includes(mode) ? mode : 'system';
  applyOverlay();
  return nativeTheme.shouldUseDarkColors;
});
nativeTheme.on('updated', applyOverlay);

function serveRenderer() {
  protocol.handle('app', (req) => {
    const url = new URL(req.url);
    const file = url.host === 'local' ? resolveFile(url.pathname) : null;
    if (!file) return new Response('not found', { status: 404 });
    return enet.fetch(pathToFileURL(file).toString());
  });
}

function createWindow() {
  win = new BrowserWindow({
    width: 1240,
    height: 820,
    minWidth: 760,
    minHeight: 540,
    title: 'Orbit',
    show: false,                       // 第一帧画好再露面，欢迎页前不闪白屏（D78）
    icon: path.join(RENDERER, 'assets', 'icon.png'),
    backgroundColor: nativeTheme.shouldUseDarkColors ? OVERLAY.dark.color : OVERLAY.light.color,
    titleBarStyle: 'hidden',
    titleBarOverlay: { ...OVERLAY[nativeTheme.shouldUseDarkColors ? 'dark' : 'light'], height: TITLEBAR_H },
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  // 页面只能是本地这一份：不开新窗口、不跳转到外部网址
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  win.webContents.on('will-navigate', (e) => e.preventDefault());
  win.once('ready-to-show', () => win.show());
  win.loadURL('app://local/index.html');
}

app.whenReady().then(() => {
  serveRenderer();
  createWindow();
});
// 关窗口不停网关：提醒、早报照常由常驻网关负责（和 pa 一样）
app.on('window-all-closed', () => {
  if (sock) sock.destroy();
  app.quit();
});
