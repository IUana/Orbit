// 对话区（D71 ④⑤⑥⑦）：历史与上翻加载、流式回复、工具过程折叠、对话内卡片与审批、飞书对话同步、“+”菜单。
import { $, dayKey, h, icon, when } from './dom.js';
import { on, request, send, state } from './gw.js';
import { parse, render } from './markdown.js';
import { focusMemory } from './memory.js';
import { CHIPS, EMPTY, PLACEHOLDER, homeItems, itemButton, onHome, sideCounts } from './home.js';

const list = $('#messages');
const scroller = $('#scroller');
const input = $('#input');
const sendBtn = $('#send');
const pendingBar = $('#pending');
const archiveBar = $('#archive-bar');

let running = false;
let turn = null;            // 正在进行的这一轮：{ el, status, tools: [], bubble, text }
let oldest = null;          // 已加载历史里最早一条的下标（上翻用）
let more = false;
let loadingMore = false;
let lastTs = null;          // 最后一条消息的时间（插时间分隔用）
let viewing = null;         // 正在看的归档会话名；null = 当前主会话
const pendingApprovals = new Set();

// ---------- 工具名 → 中文进度 ----------
const VERBS = [
  [/^(memory_search|recall)/, '查记忆'], [/^core_memory/, '更新对你的了解'], [/^kg_query|^spot_read|^learn_path|^path_/, '翻知识库'],
  [/^ledger_/, '记账'], [/^reminder_|^cron_/, '设提醒'], [/^task_/, '更新任务'], [/^travel_|^trip_/, '规划行程'],
  [/^quiz_/, '出题'], [/^review_|^playbook_/, '整理复盘'], [/^papers_|^arxiv_|^brief_/, '查论文'],
  [/^write_note|^note_/, '写笔记'], [/^read_|^list_|^search_notes|^grep/, '读笔记'], [/^config_/, '改设置'],
  [/^judgment_/, '整理判断'], [/^self_docs/, '查自己的说明书'], [/^delegate_coding/, '交给编程助手'], [/^skill_/, '加载技能'],
];
export function verb(name) {
  const hit = VERBS.find(([re]) => re.test(name || ''));
  return hit ? hit[1] : '调用工具';
}

const PROACTIVE = { morning: '早报', evening: '晚间消息', direct: '提醒', deadline: '截止提醒', judgment: '独立判断' };
export const proactiveLabel = (source) => PROACTIVE[source] || (source ? '提醒' : '主动消息');

// ---------- 基本块 ----------
function atBottom() { return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80; }
function toBottom(force = false) { if (force || atBottom()) scroller.scrollTop = scroller.scrollHeight; }

function md(text) {
  const box = h('div', { class: 'md' });
  box.append(render(parse(text)));
  return box;
}

function divider(ts) {
  return h('div', { class: 'divider', text: when(ts) });
}

function needsDivider(prev, ts) {
  return prev === null || dayKey(prev) !== dayKey(ts) || ts - prev > 30 * 60;
}

function tag(via) {
  return via === 'feishu' ? h('span', { class: 'via' }, icon('phone', 12), '飞书') : null;
}

function userBubble(text, via) {
  return h('div', { class: 'row user' }, h('div', { class: 'bubble user' }, text), tag(via));
}

function assistantBubble(text, { via, error } = {}) {
  const b = h('div', { class: `bubble ai${error ? ' error' : ''}` });
  b.append(md(text));
  return h('div', { class: 'row ai' }, b, tag(via));
}

function toolsFold(names, errors = new Set()) {
  if (!names.length) return null;
  const detail = h('div', { class: 'tools-detail', hidden: true },
    names.map((n, k) => h('div', { class: errors.has(k) ? 'bad' : '' }, icon(errors.has(k) ? 'x' : 'check', 13),
      `${verb(n)}`, h('code', { text: n }))));
  const head = h('button', { class: 'tools-head', onclick: () => { detail.hidden = !detail.hidden; head.classList.toggle('open'); } },
    icon('tool', 14), `用了 ${names.length} 个工具${errors.size ? `（${errors.size} 个出错）` : ''}`, icon('chevron', 14));
  return h('div', { class: `tools${errors.size ? ' has-error' : ''}` }, head, detail);
}

// D74 ⑦：这一轮参考了哪些记忆（自动召回 + 它自己查的）。只说“参考了”，不声称一定用了；点开才去网关取，
// 文本是记忆库里的现状（改写过、停用、忘掉的都标出来），不是当时的快照。
function refsChip(session, turnNo, n) {
  const sides = sideCounts(n);
  const detail = h('div', { class: 'tools-detail refs-detail', hidden: true });
  let loaded = false;
  const head = h('button', { class: 'tools-head', onclick: async () => {
    detail.hidden = !detail.hidden;
    head.classList.toggle('open');
    if (loaded || detail.hidden) return;
    loaded = true;
    detail.replaceChildren(h('div', { class: 'muted', text: '加载中…' }));
    try {
      const res = await request({ type: 'memory_refs', session: session || undefined, turn: turnNo });
      detail.replaceChildren(...(res.items.length ? res.items.map(refRow) : [h('div', { class: 'muted', text: '这些记忆已经不在了。' })]));
      detail.scrollIntoView({ block: 'nearest' });
    } catch (e) {
      loaded = false;
      detail.replaceChildren(h('div', { class: 'bad', text: e.message }));
    }
  } }, icon('memory', 14), `本轮参考了 ${n.count} 条记忆${sides ? `（${sides}）` : ''}`, icon('chevron', 14));
  return h('div', { class: 'tools refs' }, head, detail);
}

function refRow(it) {
  if (it.state === 'forgotten') return h('div', { class: 'ref faint', text: '（这条记忆已经被你忘掉了）' });
  return h('div', { class: 'ref' },
    h('span', { class: 'pill', text: { fact: '事实', episode: '经历', reflection: '推断' }[it.kind] || it.kind }),
    h('span', { class: 'ref-text', text: it.text }),
    it.state !== 'active' ? h('span', { class: 'faint', text: it.state === 'superseded' ? '（后来改写过）' : '（已停用）' }) : null,
    it.via.includes('tool') && !it.via.includes('recall') ? h('span', { class: 'faint', text: '· 它主动查的' }) : null,
    h('button', { class: 'link', text: '在记忆页看', onclick: () => focusMemory(it) }));
}

function proactiveBubble(text, source, mirror) {
  const label = proactiveLabel(source);
  const b = h('div', { class: 'bubble ai proactive' },
    h('div', { class: 'label' }, icon('bell', 13), label, mirror ? h('span', { class: 'muted', text: ' · 飞书已发' }) : null));
  b.append(md(text));
  const topic = source === 'judgment' && /判断 #(\d+)/.exec(text)?.[1];
  const marking = source !== 'judgment' && text.includes('/判断 mark ');       // 到期的预测：桌面端不用敲命令，去页面上点
  if (topic || marking) {
    b.append(h('button', { class: 'btn ghost small', text: topic ? '在判断页看' : '去判断页标', onclick: () => document.dispatchEvent(new CustomEvent('open-judgment', { detail: topic ? Number(topic) : null })) }));
  }
  return h('div', { class: 'row ai' }, b);
}

function systemLine(text, error = false) {
  return h('div', { class: `sys${error ? ' error' : ''}`, text });
}

function addLive(node, ts = Date.now() / 1000) {
  if (viewing) return node;                      // 看归档时不往里插新消息（回到当前对话会重新加载）
  if (needsDivider(lastTs, ts)) list.append(divider(ts));
  lastTs = ts;
  list.append(node);
  toBottom(true);
  return node;
}

// 重启网关后会重新加载历史、清空对话区：要在重连之后才显示的提示先排队
const queued = [];
export function notifyAfterReload(text) { queued.push(text); }

export function sys(text, error = false) {
  if (viewing) return;
  list.append(systemLine(text, error));
  toBottom();
}

// ---------- 历史 ----------
function historyNodes(items) {
  const out = [];
  let prev = null;
  for (const it of items) {
    if (needsDivider(prev, it.ts)) out.push(divider(it.ts));
    prev = it.ts;
    if (it.role === 'user') out.push(userBubble(it.text, it.via));
    else if (it.role === 'proactive') out.push(proactiveBubble(it.text, it.reminder && it.source !== 'judgment' ? 'direct' : it.source, false));
    else {
      const fold = toolsFold(it.tools || []);
      if (fold) out.push(fold);
      out.push(assistantBubble(it.text, { via: it.via, error: it.text.startsWith('[出错了]') }));
      if (it.refs) out.push(refsChip(viewing, it.turn, it.refs));
    }
  }
  return { out, last: prev };
}

export async function loadHistory(session = null) {
  viewing = session;
  archiveBar.hidden = !session;
  $('#composer').classList.toggle('disabled', !!session);
  input.disabled = !!session;
  const res = await request({ type: 'history', session: session || undefined });
  list.replaceChildren();
  const { out, last } = historyNodes(res.items);
  if (!res.items.length && !session) list.append(welcomeBlock());
  list.append(...out);
  oldest = res.start;
  more = res.more;
  lastTs = last;
  if (session) archiveBar.querySelector('.when').textContent = res.items.length ? when(res.items[0].ts) : '';
  if (!session && turn) list.append(...[turn.bubble?.row, turn.status].filter(Boolean));      // 任务还在跑：接着显示进度和流式正文
  if (!session) for (const a of pendingApprovals) list.append(a);    // 切回来时没处理的审批还在
  if (!session && queued.length) { for (const t of queued.splice(0)) list.append(systemLine(t)); }
  requestAnimationFrame(() => toBottom(true));
}

async function loadMore() {
  if (!more || loadingMore) return;
  loadingMore = true;
  try {
    const res = await request({ type: 'history', session: viewing || undefined, before: oldest });
    const { out } = historyNodes(res.items);
    const h0 = scroller.scrollHeight;
    list.prepend(...out);
    scroller.scrollTop += scroller.scrollHeight - h0;        // 保持当前看到的位置不跳
    oldest = res.start;
    more = res.more;
  } finally {
    loadingMore = false;
  }
}

scroller.addEventListener('scroll', () => {
  if (scroller.scrollTop < 120) loadMore().catch(() => {});
  $('#to-bottom').hidden = atBottom();
  updatePendingBar();
});
$('#to-bottom').addEventListener('click', () => toBottom(true));
archiveBar.querySelector('button').addEventListener('click', () => loadHistory(null));

// 空白对话页：标语、眼下的事（学习和生活放在一起）、几句可以直接说的话
function welcomeBlock() {
  const items = homeItems();
  return h('div', { class: 'welcome' },
    h('span', { class: 'welcome-logo mark', 'aria-hidden': 'true' }),
    h('h2', { text: '越久越懂你的判断标准，也始终由你掌握边界。' }),
    items?.length ? h('ul', { class: 'welcome-today' }, items.map((it) => h('li', {}, itemButton(it)))) : h('p', { text: items ? EMPTY : '' }),
    h('div', { class: 'chips' }, CHIPS.map((t) =>
      h('button', { class: 'chip-btn', text: t, onclick: () => { input.value = t; input.focus(); autosize(); } }))));
}

export function refreshWelcome() {
  list.querySelector('.welcome')?.replaceWith(welcomeBlock());
}
input.placeholder = PLACEHOLDER;
onHome(refreshWelcome);

// ---------- 进行中的一轮 ----------
function ensureTurn() {
  if (!turn) {
    const status = h('div', { class: 'thinking' }, h('span', { class: 'dots' }, h('i'), h('i'), h('i')), h('span', { class: 'what', text: '正在想…' }),
      h('span', { class: 'prog', hidden: true }, h('i')));
    turn = { status, tools: [], errors: new Set(), bubble: null, text: '', fold: null };
    addLive(status);
  }
  return turn;
}

function ensureBubble(t) {
  if (!t.bubble) {
    const b = h('div', { class: 'bubble ai' });
    t.bubble = { row: h('div', { class: 'row ai' }, b), box: b };
    if (t.status.isConnected) list.insertBefore(t.bubble.row, t.status);      // 正在看旧会话时先不插，回来时由 loadHistory 接上
  }
  return t.bubble;
}

// 这一段话说完了（接下来是工具调用或审批卡片）：把还没画出来的尾巴补上，之后的文字另起一个气泡，排在卡片下面
function settleBubble(t) {
  if (!t.bubble) return;
  if (t.text) t.bubble.box.replaceChildren(md(t.text));
  else {
    if (t.firstBubble === t.bubble.row) t.firstBubble = null;
    t.bubble.row.remove();
  }
  t.bubble = null;
  t.text = '';
}

// 下载、git clone 的实时进度：有百分比就画进度条，没有就只写已下载多少
function setStatus(t, text, percent = null) {
  t.status.querySelector('.what').textContent = text;
  const bar = t.status.querySelector('.prog');
  bar.hidden = percent === null;
  if (percent !== null) bar.firstChild.style.width = `${Math.max(0, Math.min(100, percent))}%`;
}

let rafPending = false;
function paint() {
  if (rafPending) return;
  rafPending = true;
  requestAnimationFrame(() => {
    rafPending = false;
    if (turn?.bubble) turn.bubble.box.replaceChildren(md(turn.text));
    toBottom();
  });
}

function finalize(text) {
  const t = turn;
  if (!t) {
    if (text) addLive(assistantBubble(text, { error: text.startsWith('[出错了]') }));
    return;
  }
  if (text) {
    const stick = atBottom();          // 最终文字可能比流式的长（末尾附了判断的原结论）：原来在底部就跟着滚下去
    const b = ensureBubble(t);
    b.box.replaceChildren(md(text));
    toBottom(stick);
    b.box.classList.toggle('error', text.startsWith('[出错了]'));
  } else if (t.bubble && !t.text) {
    t.bubble.row.remove();
  }
  t.bubble = null;
  t.text = '';
}

function endTurn() {
  if (!turn) return;
  const t = turn;
  turn = null;
  const fold = toolsFold(t.tools, t.errors);
  if (fold) t.status.replaceWith(fold);
  else t.status.remove();
  // 回复里的气泡应该在工具折叠行下面：折叠行占的是“正在想”的位置，挪到这一轮第一个气泡之前
  if (fold && t.firstBubble && t.firstBubble.isConnected) list.insertBefore(fold, t.firstBubble);
  for (const a of [...pendingApprovals]) expireApproval(a);
  updatePendingBar();
}

function setRunning(on) {
  running = on;
  sendBtn.replaceChildren(icon(on ? 'stop' : 'send', 18));
  sendBtn.title = on ? '停止' : '发送';
  sendBtn.classList.toggle('stop', on);
}

on('delta', (msg) => {
  const t = ensureTurn();
  setRunning(true);
  if (msg.kind === 'thinking') { setStatus(t, '正在想…'); return; }
  const b = ensureBubble(t);
  if (!t.firstBubble) t.firstBubble = b.row;
  t.text += msg.text || '';
  paint();
});
on('tool_start', (msg) => {
  const t = ensureTurn();
  setRunning(true);
  settleBubble(t);
  t.tools.push(msg.name || '?');
  setStatus(t, `正在${verb(msg.name)}…`);
  if (!viewing) list.append(t.status);
  toBottom();
});
on('tool_end', (msg) => {
  if (!turn) return;
  if (msg.is_error) turn.errors.add(turn.tools.lastIndexOf(msg.name));
  setStatus(turn, '正在想…');
});
on('tool_progress', (msg) => {
  if (!turn) return;
  const p = Number.isFinite(msg.percent) ? msg.percent : null;
  setStatus(turn, `${msg.text || ''}${p === null ? '' : ` · ${p}%`}`, p);
});
on('input_returned', (msg) => {        // 中断时还没得到回应的插话：放回输入框，不覆盖正在打的草稿
  const back = (msg.texts || []).join('\n');
  if (!back) return;
  input.value = input.value ? `${back}\n${input.value}` : back;
  autosize();
});
on('interim', (msg) => {
  const t = ensureTurn();
  const b = ensureBubble(t);
  if (!t.firstBubble) t.firstBubble = b.row;
  finalize(msg.text || '');
});
on('reply', (msg) => {
  if (msg.running) { if (msg.text) addLive(assistantBubble(msg.text)); return; }     // 任务跑着时发的斜杠命令回话了，这一轮还没结束
  if (!msg.text && !turn) { setRunning(false); return; }
  if (turn && !turn.firstBubble && msg.text) {
    const b = ensureBubble(turn);
    turn.firstBubble = b.row;
  }
  finalize(msg.text || '');
  endTurn();
  setRunning(false);
});
on('refs', (msg) => {
  if (viewing || !msg.count) return;
  // 回复已经定稿：挂在最后一条助手回复（不是主动消息）下面
  const rows = [...list.querySelectorAll(':scope > .row.ai')].filter((r) => !r.querySelector('.proactive'));
  const row = rows[rows.length - 1];
  if (row) row.after(refsChip(null, msg.turn, msg));
  toBottom();
});
on('error', (msg) => {
  if (msg.req) return;
  finalize('');
  endTurn();
  sys(msg.text || '出错了', true);
  setRunning(false);
});
on('compaction', () => sys('对话有点长了，正在把前面的内容压缩成摘要…'));
on('notice', (msg) => sys(msg.text || ''));
on('proactive', (msg) => addLive(proactiveBubble(msg.text || '', msg.source, msg.mirror)));
on('relay', (msg) => {
  if (msg.role === 'user') addLive(userBubble(msg.text || '', msg.via));
  else addLive(assistantBubble(msg.text || '', { via: msg.via, error: (msg.text || '').startsWith('[出错了]') }));
});
on('bye', () => { sys('网关关闭了连接。', true); setRunning(false); });

// ---------- 对话内卡片（建议、预览、撤销）----------
const cards = new Map();

function collapseCard(el, line) {
  el.querySelector('.card-actions')?.replaceWith(h('div', { class: 'card-done', text: line }));
}

on('card', (msg) => {
  const buttons = (msg.buttons || []).map((label, index) => h('button', {
    class: index === 0 ? 'btn primary' : 'btn', text: label,
    onclick: async (e) => {
      e.currentTarget.closest('.card-actions').querySelectorAll('button').forEach((b) => { b.disabled = true; });
      cards.get(msg.id).chosen = label;
      await send({ type: 'card_action', card: msg.id, index }).catch((err) => sys(err.message, true));
    },
  }));
  const el = h('div', { class: 'card' },
    msg.title ? h('div', { class: 'card-title', text: msg.title }) : null,
    md(msg.text || msg.fallback || ''),
    buttons.length ? h('div', { class: 'card-actions' }, buttons) : null);
  cards.set(msg.id, { el, chosen: null });
  const anchor = turn?.status;
  if (anchor && anchor.isConnected) list.insertBefore(el, anchor);
  else addLive(el);
  toBottom();
});
on('card_result', (msg) => {
  const c = cards.get(msg.card);
  if (c) collapseCard(c.el, `${c.chosen ? `你选择了「${c.chosen}」 · ` : ''}${msg.text || ''}`);
  else sys(msg.text || '');
});

// ---------- 审批（D71 ⑥）：对话内卡片 + 输入框上方提醒 + 后台时系统通知 ----------
const CHOICE = { once: '允许一次', task: '本次任务都允许', deny: '拒绝' };

on('approval_request', (msg) => {
  const lines = String(msg.summary || '').split('\n');
  const detail = lines.slice(1).join('\n').trim();
  const answer = (choice) => {
    send({ type: 'approval', id: msg.id, choice }).catch((e) => sys(e.message, true));
    el.classList.add('done');
    el.querySelector('.card-actions').replaceWith(h('div', { class: 'card-done', text: `你选择了「${CHOICE[choice]}」` }));
    pendingApprovals.delete(el);
    updatePendingBar();
  };
  const el = h('div', { class: 'card approval', dataset: { id: msg.id } },
    h('div', { class: 'card-title' }, icon('shield', 15), '需要你确认'),
    h('div', { class: 'lead', text: lines[0] || msg.tool }),
    detail ? h('details', {}, h('summary', { text: '详细内容' }), h('pre', { class: 'summary', text: detail })) : null,
    h('div', { class: 'card-actions' },
      h('button', { class: 'btn primary', text: CHOICE.once, onclick: () => answer('once') }),
      msg.allow_task_grant ? h('button', { class: 'btn', text: CHOICE.task, onclick: () => answer('task') }) : null,
      h('button', { class: 'btn ghost', text: CHOICE.deny, onclick: () => answer('deny') })));
  pendingApprovals.add(el);
  if (turn) settleBubble(turn);        // 审批前说的话先定稿：拒绝后的新回复不能写回卡片上面的旧气泡
  const anchor = turn?.status;
  if (!viewing && anchor && anchor.isConnected) list.insertBefore(el, anchor);
  else if (!viewing) list.append(el);
  toBottom(true);
  updatePendingBar();
  if (document.hidden || !document.hasFocus()) {
    try { new Notification('Orbit 需要你确认', { body: lines[0] || msg.tool, silent: false }); } catch { /* 没有通知权限也无妨 */ }
  }
});

function expireApproval(el) {
  // 这一轮已经结束还没点：网关那边已按超时拒绝处理
  if (!pendingApprovals.has(el)) return;
  pendingApprovals.delete(el);
  el.classList.add('done');
  el.querySelector('.card-actions')?.replaceWith(h('div', { class: 'card-done', text: '已超时或已取消，没有执行' }));
}

function visible(el) {
  const r = el.getBoundingClientRect();
  const s = scroller.getBoundingClientRect();
  return el.isConnected && r.bottom > s.top && r.top < s.bottom;
}

function updatePendingBar() {
  const hidden = [...pendingApprovals].filter((el) => !visible(el));
  pendingBar.hidden = !hidden.length;
  if (hidden.length) pendingBar.querySelector('.n').textContent = `有 ${pendingApprovals.size} 个操作等你确认`;
}
pendingBar.addEventListener('click', () => {
  const first = [...pendingApprovals][0];
  if (first) first.scrollIntoView({ behavior: 'smooth', block: 'center' });
});

// ---------- 输入框 ----------
function autosize() {
  input.style.height = 'auto';
  input.style.height = `${Math.min(input.scrollHeight, 220)}px`;
  input.style.overflowY = input.scrollHeight > 220 ? 'auto' : 'hidden';
}
input.addEventListener('input', () => { autosize(); slashHint(); });

export function submit(text) {
  text = (text ?? input.value).trim();
  if (!text || viewing) return;
  if (running && !text.startsWith('/')) { sys('上一条还在处理，等它结束再发（斜杠命令不受影响）'); return; }
  if (!state.connected) { sys('还没连上网关', true); return; }
  list.querySelector('.welcome')?.remove();
  state.lastInput = text;
  addLive(userBubble(text));
  input.value = '';
  autosize();
  closeMenus();
  if (!text.startsWith('/')) { setRunning(true); ensureTurn(); }
  send({ type: 'input', text }).catch((err) => { sys(err.message, true); setRunning(false); });
}

$('#composer').addEventListener('submit', (e) => {
  e.preventDefault();
  if (running && !input.value.trim()) { send({ type: 'stop' }).catch(() => {}); return; }
  submit();
});
input.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    const pick = $('#slash-pop:not([hidden]) .item.on');
    if (pick) { pick.click(); return; }
    $('#composer').requestSubmit();
  } else if (e.key === 'Escape') {
    closeMenus();
  } else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && !$('#slash-pop').hidden) {
    e.preventDefault();
    const items = [...document.querySelectorAll('#slash-pop .item')];
    const i = items.findIndex((x) => x.classList.contains('on'));
    items[i]?.classList.remove('on');
    items[(i + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length]?.classList.add('on');
  }
});

// ---------- “+”菜单（D71 ⑦）与斜杠补全 ----------
const plusMenu = $('#plus-menu');
const slashPop = $('#slash-pop');

export function closeMenus() {
  plusMenu.hidden = true;
  slashPop.hidden = true;
}

function commandItems(filter = '') {
  return state.commands.filter((c) => c.cmd.startsWith(filter)).map((c, k) =>
    h('button', { class: `item${k === 0 ? ' on' : ''}`, type: 'button',
      onclick: () => { input.value = `${c.cmd} `; closeMenus(); input.focus(); autosize(); } },
      h('span', { class: 'cmd', text: c.cmd }), h('span', { class: 'desc', text: c.desc })));
}

function slashHint() {
  const v = input.value;
  if (!v.startsWith('/') || /\s/.test(v)) { slashPop.hidden = true; return; }
  const items = commandItems(v);
  slashPop.replaceChildren(...items);
  slashPop.hidden = !items.length;
}

const PERMS = [['standard', '标准', '只读和可撤销的操作自动执行，其他要你确认'],
  ['ask', '每步都问', '记账、设提醒、改设置也都先问你'],
  ['readonly', '只读', '只查不改，所有写操作都不执行']];

function permissionItems() {
  const cur = state.status.permission || 'standard';
  return PERMS.map(([id, label, desc]) => h('button', { class: `item perm${id === cur ? ' current' : ''}`, type: 'button',
    onclick: async () => {
      closeMenus();
      try {
        const res = await request({ type: 'permission_set', mode: id });
        state.status.permission = res.mode;
        state.status.permission_label = label;
        renderPermission();
        sys(res.text);
      } catch (e) { sys(e.message, true); }
    } }, h('span', { class: 'radio' }, id === cur ? icon('check', 14) : null),
  h('span', { class: 'cmd', text: label }), h('span', { class: 'desc', text: desc })));
}

function openSub(title, items) {
  plusMenu.replaceChildren(
    h('button', { class: 'item back', type: 'button', onclick: (e) => { e.stopPropagation(); openPlus(); } }, icon('chevron', 14), title),
    h('div', { class: 'scroll' }, items));
  plusMenu.hidden = false;
}

function openPlus() {
  plusMenu.replaceChildren(
    h('button', { class: 'item', type: 'button', disabled: true, title: '一期还不支持附件' },
      icon('clip', 17), h('span', { class: 'cmd', text: '添加文件或照片' }), h('span', { class: 'desc', text: '即将支持' })),
    h('button', { class: 'item', type: 'button', onclick: (e) => { e.stopPropagation(); openSub('斜杠命令', commandItems()); } },
      icon('slash', 17), h('span', { class: 'cmd', text: '斜杠命令' }), icon('right', 14)),
    h('button', { class: 'item', type: 'button', onclick: (e) => { e.stopPropagation(); openSub('权限模式', permissionItems()); } },
      icon('shield', 17), h('span', { class: 'cmd', text: '权限模式' }),
      h('span', { class: 'desc', text: state.status.permission_label || '标准' }), icon('right', 14)));
  plusMenu.hidden = false;
}

$('#plus').addEventListener('click', (e) => {
  e.stopPropagation();
  if (plusMenu.hidden) { slashPop.hidden = true; openPlus(); } else closeMenus();
});
document.addEventListener('click', (e) => {
  if (!plusMenu.contains(e.target) && !slashPop.contains(e.target)) closeMenus();
});

export function renderPermission() {
  const p = state.status.permission || 'standard';
  const chip = $('#perm-chip');
  chip.replaceChildren(icon('shield', 13), state.status.permission_label || '标准');
  chip.classList.toggle('warn', p !== 'standard');
  chip.onclick = (e) => { e.stopPropagation(); openSub('权限模式', permissionItems()); };
}

export function isViewingArchive() { return viewing; }
export { autosize };
