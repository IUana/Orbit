// 启动：页面切换、连接网关、首启向导、历史。各页面的逻辑在同目录的模块里。
import { $, setZone } from './dom.js';
import { onError, onExtensions, pages, syncExtensions } from './extensions.js';
import { on, send, state } from './gw.js';
import { closeMenus, loadHistory, renderPermission, sys } from './chat.js';
import { loadGoals } from './goals.js';
import { loadMemory } from './memory.js';
import { loadProfile, openProfile } from './profile.js';
import { applyTheme, loadSettings, savedTheme } from './settings.js';
import { draftInChat, initSidebar, markPage, openPage } from './sidebar.js';
import { initHomeBar, refreshHome } from './home.js';
import { loadTasks } from './tasks.js';
import { loadTrace } from './trace.js';
import { playWelcome, welcomeReady, welcomeStatus } from './welcome.js';
import { checkWizard } from './wizard.js';
import { icon } from './dom.js';

const own = { tasks: loadTasks, goals: loadGoals, profile: loadProfile, memory: loadMemory, trace: loadTrace, settings: loadSettings };
const loader = (name) => own[name] || pages().find((p) => p.id === name)?.load;
let current = 'chat';

function showPage(name) {
  current = name;
  closeMenus();
  markPage(name);
  for (const p of document.querySelectorAll('.page')) p.classList.toggle('active', p.id === `page-${name}`);
  if (state.connected) Promise.resolve(loader(name)?.()).catch((e) => sys(e.message, true));
}
onError((text) => sys(text, true));
// 正看着的页面所属的扩展关掉了：回到对话页
onExtensions(() => { if (current !== 'chat' && !loader(current)) showPage('chat'); });

applyTheme(savedTheme()).finally(playWelcome);
initSidebar(showPage);
initHomeBar((it) => {
  if (it.draft) draftInChat(it.draft);
  else if (it.page === 'profile') openProfile(it.tab);
  else openPage(it.page);
});
$('#plus').replaceChildren(icon('plus', 20));
$('#send').replaceChildren(icon('send', 18));
$('#to-bottom').replaceChildren(icon('down', 16));
$('#tasks-refresh').replaceChildren(icon('refresh', 15), '刷新');
$('#tasks-refresh').addEventListener('click', () => loadTasks().catch((e) => sys(e.message, true)));
$('#trace-refresh').replaceChildren(icon('refresh', 15), '刷新');
$('#trace-refresh').addEventListener('click', () => loadTrace().catch((e) => sys(e.message, true)));
markPage('chat');

on('welcome', async (msg) => {
  setZone(msg.status?.tz);
  renderPermission();
  await syncExtensions(msg.extensions);
  await checkWizard();
  await refreshHome();
  await loadHistory(null).catch((e) => sys(e.message, true));
  welcomeReady();                      // 内容画好了再散开欢迎页，露出来的就是能用的界面
  send({ type: 'ready' }).catch(() => {});      // 历史画完了，网关可以发等着批准的卡片、接着办重启前的事（D97）
  Promise.resolve(loader(current)?.()).catch(() => {});
});
on('status', (msg) => {
  setZone(msg.tz);
  renderPermission();
});
on('connection', (st) => {
  welcomeStatus(st.text);
  if (st.state === 'error' || st.state === 'disconnected') welcomeReady();
  if (st.state === 'error') sys(st.text, true);
});

window.gw.connect();
