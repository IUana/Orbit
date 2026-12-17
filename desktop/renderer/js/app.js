// 启动：页面切换、连接网关、首启向导、历史。各页面的逻辑在同目录的模块里。
import { $, setZone } from './dom.js';
import { on, state } from './gw.js';
import { closeMenus, loadHistory, renderPermission, sys } from './chat.js';
import { loadGoals } from './goals.js';
import { loadKb } from './kb.js';
import { loadLabels } from './labels.js';
import { loadMemory } from './memory.js';
import { applyTheme, loadSettings, savedTheme } from './settings.js';
import { initSidebar, markPage } from './sidebar.js';
import { loadTasks } from './tasks.js';
import { checkWizard } from './wizard.js';
import { icon } from './dom.js';

const loaders = { tasks: loadTasks, goals: loadGoals, memory: loadMemory, labels: loadLabels, kb: loadKb, settings: loadSettings };
let current = 'chat';

// 启动页（D72）：第一次收到 welcome 就淡出；连不上（error / disconnected）也收起，不然错误提示被盖住
function hideSplash() {
  const el = $('#splash');
  if (!el || el.classList.contains('gone')) return;
  el.classList.add('gone');
  setTimeout(() => el.remove(), 450);
}

function showPage(name) {
  current = name;
  closeMenus();
  markPage(name);
  for (const p of document.querySelectorAll('.page')) p.classList.toggle('active', p.id === `page-${name}`);
  if (loaders[name] && state.connected) loaders[name]().catch((e) => sys(e.message, true));
}

applyTheme(savedTheme());
initSidebar(showPage);
$('#plus').replaceChildren(icon('plus', 20));
$('#send').replaceChildren(icon('send', 18));
$('#to-bottom').replaceChildren(icon('down', 16));
$('#tasks-refresh').replaceChildren(icon('refresh', 15), '刷新');
$('#tasks-refresh').addEventListener('click', () => loadTasks().catch((e) => sys(e.message, true)));
markPage('chat');

on('welcome', async (msg) => {
  hideSplash();
  setZone(msg.status?.tz);
  renderPermission();
  await checkWizard();
  await loadHistory(null).catch((e) => sys(e.message, true));
  if (loaders[current]) loaders[current]().catch(() => {});
});
on('status', (msg) => {
  setZone(msg.tz);
  renderPermission();
});
on('connection', (st) => {
  if (st.state === 'error' || st.state === 'disconnected') hideSplash();
  if (st.state === 'error') sys(st.text, true);
});

window.gw.connect();
