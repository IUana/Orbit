// 对话区（D71 ④⑤⑥⑦）：历史与上翻加载、流式回复、工具过程折叠、对话内卡片与审批、手机上的对话同步、“+”菜单。
import { $, dayKey, h, icon, when } from './dom.js';
import { parts } from './extensions.js';
import { label, on, request, send, sourceLabel, state, verb } from './gw.js';
import { parse, render } from './markdown.js';
import { focusMemory, openOrigin } from './memory.js';
import { Busy } from './busy.js';
import { Recall, wants } from './recall.js';
import { EMPTY, PLACEHOLDER, chips, homeItems, itemButton, onHome, sideCounts } from './home.js';

const list = $('#messages');
const scroller = $('#scroller');
const input = $('#input');
const sendBtn = $('#send');
const pendingBar = $('#pending');
const archiveBar = $('#archive-bar');

let running = false;
const recall = new Recall();        // 上下键找回以前发过的话
let past = null;            // 更早的话取到哪了：{ before, more, rest: 还没取的旧会话名, ts: 手上最早一条的时间 }
let fetching = false;
const busy = new Busy();    // 任务还在跑时又发的消息：等你选的那条、排着队的几条
let turn = null;            // 正在进行的这一轮：{ el, status, tools: [], bubble, text }
let oldest = null;          // 已加载历史里最早一条的下标（上翻用）
let more = false;
let loadingMore = false;
let lastTs = null;          // 最后一条消息的时间（插时间分隔用）
let viewing = null;         // 正在看的归档会话名；null = 当前主会话
const pendingApprovals = new Set();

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
  return via ? h('span', { class: 'via' }, icon('phone', 12), label(via) || via) : null;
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
    it.outside ? h('span', { class: 'faint', text: `· ${it.outside}` }) : null,
    it.via.includes('tool') && !it.via.includes('recall') ? h('span', { class: 'faint', text: '· 它主动查的' }) : null,
    it.changed ? h('span', { class: 'faint', text: `· 改过 ${it.changed} 次` }) : null,
    it.kind !== 'reflection' ? h('button', { class: 'link', text: '看当时的对话', onclick: (e) => openOrigin(it.id, (text) => e.target.replaceWith(h('span', { class: 'faint', text }))) }) : null,
    h('button', { class: 'link', text: '在记忆页看', onclick: () => focusMemory(it) }));
}

function proactiveBubble(text, source, via, missed) {       // via：已经发到这个渠道了，这里是副本；missed：那个渠道没发出去，先在这里弹
  const where = via ? `${label(via) || via}已发` : missed ? `${label(missed) || missed}没发出去，先在这里提醒你` : '';
  const b = h('div', { class: 'bubble ai proactive' },
    h('div', { class: 'label' }, icon('bell', 13), sourceLabel(source), where ? h('span', { class: 'muted', text: ` · ${where}` }) : null));
  b.append(md(text));
  b.append(...parts('message').map((p) => p.button({ text, source })).filter(Boolean));        // 扩展在自己那几条消息下面放的按钮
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

export function sys(text, error = false) {
  if (viewing) return;
  list.append(systemLine(text, error));
  toBottom();
}

// ---------- 历史 ----------
function historyNodes(items) {
  const out = [];
  let prev = null;
  const said = (it, node) => { node.dataset.at = it.at; out.push(node); };        // 第几个事件：从记忆跳过来时按它找（D101）
  for (const it of items) {
    if (needsDivider(prev, it.ts)) out.push(divider(it.ts));
    prev = it.ts;
    if (it.role === 'user') said(it, userBubble(it.text, it.via));
    else if (it.role === 'proactive') said(it, proactiveBubble(it.text, it.source));
    else {
      const fold = toolsFold(it.tools || []);
      if (fold) out.push(fold);
      said(it, assistantBubble(it.text, { via: it.via, error: it.text.startsWith('[出错了]') }));
      if (it.refs) out.push(refsChip(viewing, it.turn, it.refs));
    }
  }
  return { out, last: prev };
}

// spot（D101）：从一条记忆跳过来，{ at: 第几个事件, note }，滚到那几句并标亮
export async function loadHistory(session = null, spot = null) {
  viewing = session;
  archiveBar.hidden = !session;
  $('#composer').classList.toggle('disabled', !!session);
  input.disabled = !!session;
  const res = await request({ type: 'history', session: session || undefined, at: spot?.at[0] });
  list.replaceChildren();
  const { out, last } = historyNodes(res.items);
  if (!res.items.length && !session) list.append(welcomeBlock());
  list.append(...out);
  oldest = res.start;
  more = res.more;
  lastTs = last;
  if (!session && !past) {              // 只在刚打开时取一次：之后发的自己会记，重连、看完旧会话回来都不用重来
    past = { before: res.start, more: res.more, rest: null, ts: Infinity };
    keepPast(res.items);
  }
  if (session) archiveBar.querySelector('.when').textContent = res.items.length ? when(res.items[0].ts) : '';
  if (!session && turn) list.append(...[turn.bubble?.row, turn.status].filter(Boolean));      // 任务还在跑：接着显示进度和流式正文
  if (!session) for (const a of pendingApprovals) list.append(a);    // 切回来时没处理的审批还在
  if (!session) for (const c of cards.values()) if (!c.chosen && c.live) list.append(c.el);      // 没点的卡片也是
  requestAnimationFrame(() => { if (!spot || !showSpot(spot)) toBottom(true); });
}

function showSpot({ at, note }) {
  const hits = [...list.querySelectorAll('[data-at]')].filter((el) => at.includes(Number(el.dataset.at)));
  if (!hits.length) return false;
  for (const el of hits) el.classList.add('spot');
  if (note) hits[0].before(systemLine(note));
  hits[0].scrollIntoView({ block: hits[0].offsetHeight < scroller.clientHeight * 0.7 ? 'center' : 'start' });
  return true;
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
    h('div', { class: 'chips' }, chips().map((t) =>
      h('button', { class: 'chip-btn', text: t, onclick: () => { input.value = t; input.focus(); autosize(); } }))));
}

input.placeholder = PLACEHOLDER;
onHome(() => list.querySelector('.welcome')?.replaceWith(welcomeBlock()));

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
  dropApprovals((a) => !a.dataset.aside);          // 后台的活问的还等着，和这一轮无关
}

function dropApprovals(which = () => true) {
  for (const a of [...pendingApprovals].filter(which)) expireApproval(a);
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
  busy.returned(msg.texts || []);
  putBack(msg.texts || []);
});
on('queued', (msg) => { busy.queued = msg.texts || []; renderBusy(); });
on('turn_started', (msg) => {          // 排队的那条轮到了：这时才显示成用户消息，对话区的先后才和实际一致
  const text = busy.started(msg.id);
  if (text !== undefined) said(text);
  setRunning(true);
  ensureTurn();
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
  settleChoice((msg.text || '').startsWith('[已停止]'));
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
  settleChoice(true);
});
on('compaction', () => sys('对话有点长了，正在把前面的内容压缩成摘要…'));
on('proactive', (msg) => addLive(proactiveBubble(msg.text || '', msg.source, msg.via, msg.missed)));
on('relay', (msg) => {
  if (msg.role === 'user') addLive(userBubble(msg.text || '', msg.via));
  else addLive(assistantBubble(msg.text || '', { via: msg.via, error: (msg.text || '').startsWith('[出错了]') }));
});
on('bye', () => { sys('网关关闭了连接。', true); endTurn(); dropApprovals(); setRunning(false); });
on('received', (msg) => busy.received(msg.id));
on('recovered', (msg) => {              // 重启前发的这句，现在接着处理
  said(msg.text || '');
  if (!(msg.text || '').startsWith('/')) { setRunning(true); ensureTurn(); }
});
on('connection', (st) => {
  if (st.state === 'connected') return;
  dropApprovals();
  if (running) { endTurn(); setRunning(false); }                    // 网关被直接结束时没有 bye，不收尾就会一直以为任务还在跑
  cards.clear();                       // 卡片的编号只在那条连接里有效；还等着批准的，重新连上时网关会再发
  const { back, kept } = busy.lost(state.features.includes('keeps'));
  if (back.length) putBack(back);
  else renderBusy();
  const what = [kept ? `排队的 ${kept} 条它都存着，起来后接着处理。` : '', back.length ? '没送到的消息放回输入框了。' : ''].join('');
  if (st.state === 'disconnected') sys(`${st.text || '和网关断开了'}${what ? `。${what}` : ''}`);
  else if (what) sys(what);
});

// ---------- 对话内卡片（建议、预览、撤销）----------
const cards = new Map();

function collapseCard(el, line) {
  el.querySelector('.card-actions')?.replaceWith(h('div', { class: 'card-done', text: line }));
}

on('card', (msg) => {
  const buttons = (msg.buttons || []).map((label, index) => h('button', {
    class: index === msg.primary ? 'btn primary' : 'btn', text: label,
    onclick: async (e) => {
      e.currentTarget.closest('.card-actions').querySelectorAll('button').forEach((b) => { b.disabled = true; });
      cards.get(msg.id).chosen = label;
      await send({ type: 'card_action', card: msg.id, index }).catch((err) => sys(err.message, true));
    },
  }));
  const el = h('div', { class: 'card' },
    msg.title ? h('div', { class: 'card-title', text: msg.title }) : null,
    md(msg.text || msg.fallback || ''),
    msg.local ? parts('card').map((p) => p.render(msg.local)).filter(Boolean) : null,
    buttons.length ? h('div', { class: 'card-actions' }, buttons) : null);
  cards.set(msg.id, { el, chosen: null, live: buttons.length > 0 });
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
  const raw = lines.findIndex((l) => l.startsWith(`${msg.tool} {`));          // 从这行起是原样的参数，收进“详细内容”；前面的说明要直接看得到
  const notes = lines.slice(1, raw < 0 ? undefined : raw).join('\n').trim();
  const detail = raw > 0 ? lines.slice(raw).join('\n').trim() : '';
  const label = { ...CHOICE, ...msg.labels };
  const answer = (choice) => {
    send({ type: 'approval', id: msg.id, choice }).catch((e) => sys(e.message, true));
    el.classList.add('done');
    el.querySelector('.card-actions').replaceWith(h('div', { class: 'card-done', text: `你选择了「${label[choice]}」` }));
    pendingApprovals.delete(el);
    updatePendingBar();
  };
  const el = h('div', { class: 'card approval', dataset: { id: msg.id, ...(msg.aside ? { aside: '1' } : {}) } },
    h('div', { class: 'card-title' }, icon('shield', 15), '需要你确认'),
    h('div', { class: 'lead', text: lines[0] || msg.tool }),
    notes ? h('div', { class: 'notes', text: notes }) : null,
    detail ? h('details', {}, h('summary', { text: '详细内容' }), h('pre', { class: 'summary', text: detail })) : null,
    h('div', { class: 'card-actions' },
      h('button', { class: 'btn primary', text: label.once, onclick: () => answer('once') }),
      msg.allow_task_grant ? h('button', { class: 'btn', text: label.task, onclick: () => answer('task') }) : null,
      h('button', { class: 'btn ghost', text: label.deny, onclick: () => answer('deny') })));
  pendingApprovals.add(el);
  if (turn && !msg.aside) settleBubble(turn);        // 审批前说的话先定稿：拒绝后的新回复不能写回卡片上面的旧气泡
  const anchor = turn?.status;
  if (!viewing && anchor && anchor.isConnected) list.insertBefore(el, anchor);
  else if (!viewing) list.append(el);
  toBottom(true);
  updatePendingBar();
  if (document.hidden || !document.hasFocus()) {
    try { new Notification('Orbit 需要你确认', { body: lines[0] || msg.tool, silent: false }); } catch { /* 没有通知权限也无妨 */ }
  }
});

on('approval_closed', (msg) => {        // 等够时间了：这一轮先往下走，过后还能点的那张会跟在回复后面
  for (const el of [...pendingApprovals]) if (el.dataset.id === msg.id) expireApproval(el);
  updatePendingBar();
});

function expireApproval(el) {
  if (!pendingApprovals.has(el)) return;
  pendingApprovals.delete(el);
  el.classList.add('done');
  el.querySelector('.card-actions')?.replaceWith(h('div', { class: 'card-done', text: '没有点，先收起来了，没有执行' }));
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
input.addEventListener('input', () => { recall.leave(); autosize(); slashHint(); if (!input.value.trim()) $('#about').hidden = true; });

function said(text) {
  list.querySelector('.welcome')?.remove();
  state.lastInput = text;
  addLive(userBubble(text));
}

function clearInput() {
  input.value = '';
  $('#about').hidden = true;
  autosize();
  closeMenus();
}

function putBack(texts) {              // 放回输入框，不覆盖正在打的草稿
  const back = texts.filter(Boolean).join('\n');
  if (back) input.value = input.value ? `${back}\n${input.value}` : back;
  autosize();
  renderBusy();
}

const canChoose = () => state.features.includes('if_busy');        // 网关还没重启、不认识这个选项时，照旧等上一条结束

export function submit(text) {
  const typed = text === undefined;
  text = (text ?? input.value).trim();
  if (!text || viewing) return;
  const command = text.startsWith('/');
  if (running && !command && !canChoose()) { sys('上一条还在处理，等它结束再发（斜杠命令不受影响）'); return; }
  if (!state.connected) { sys('还没连上网关', true); return; }
  recall.add(text);
  if (running && !command) {           // 和 TUI 一样，先选打断还是排队（D82、D86）
    busy.ask(text);
    if (typed) clearInput();
    renderBusy();
    return;
  }
  said(text);
  clearInput();
  if (!command) { setRunning(true); ensureTurn(); }
  // 平时也说明“忙的话就排队”：万一这一刻网关其实在忙，宁可排队也不要悄悄插进正在跑的那一轮
  send(canChoose() ? busy.message(text, 'queue') : { type: 'input', text }).catch((err) => { sys(err.message, true); setRunning(false); });
}

// ---------- 任务还在跑时又发了一条：排队还是打断 ----------
function pick(mode) {
  const text = busy.take();
  renderBusy();
  if (!text) return;
  send(busy.message(text, mode, true)).catch((err) => { busy.returned([text]); putBack([text]); sys(err.message, true); });
  input.focus();
}

function cancelChoice() { putBack([busy.take()]); input.focus(); }

// 还没选，这一轮就结束了。正常跑完：两种选法结果一样，直接发；停下或出错的，用户可能改主意了，放回输入框
function settleChoice(stopped) {
  if (!busy.choice) return;
  if (stopped) { cancelChoice(); return; }
  if (busy.queued.length) { pick('queue'); return; }                // 前面还有排着的：照样等轮到
  const text = busy.take();
  renderBusy();
  said(text);
  setRunning(true);
  ensureTurn();
  send(busy.message(text, 'queue')).catch((err) => { sys(err.message, true); setRunning(false); });
}

function renderBusy() {
  const ask = $('#busy-choice');
  ask.hidden = !busy.choice;
  if (busy.choice) {
    ask.replaceChildren(
      h('div', { class: 'what', text: '任务还在跑，这条怎么办？' }),
      h('div', { class: 'said', text: busy.choice }),
      h('div', { class: 'row-actions' },
        h('button', { class: 'btn small primary', type: 'button', text: '排到下一轮', title: '等当前任务结束再处理', onclick: () => pick('queue') }),
        h('button', { class: 'btn small', type: 'button', text: '打断当前任务', title: '停下正在做的，马上处理这条', onclick: () => pick('interrupt') }),
        h('button', { class: 'btn small ghost', type: 'button', text: '放回输入框', onclick: cancelChoice }),
        h('span', { class: 'muted small', text: 'Enter 排队 · Esc 放回' })));
  }
  const waiting = $('#queued');
  waiting.hidden = !busy.queued.length;
  waiting.replaceChildren(...busy.queued.map((t) => h('div', { text: `排到下一轮：${t}` })));
}

$('#composer').addEventListener('submit', (e) => {
  e.preventDefault();
  if (input.value.trim() || !running) { submit(); return; }
  if (busy.choice && !e.submitter) { pick('queue'); return; }       // 空着按 Enter 是选默认那项；点停止按钮才是停
  send({ type: 'stop' }).catch(() => {});
});
input.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    const pick = $('#slash-pop:not([hidden]) .item.on');
    if (pick) { pick.click(); return; }
    $('#composer').requestSubmit();
  } else if (e.key === 'Escape') {
    if (busy.choice && plusMenu.hidden && slashPop.hidden) cancelChoice();
    closeMenus();
  } else if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && !$('#slash-pop').hidden) {
    e.preventDefault();
    const items = [...document.querySelectorAll('#slash-pop .item')];
    const i = items.findIndex((x) => x.classList.contains('on'));
    items[i]?.classList.remove('on');
    items[(i + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length]?.classList.add('on');
  } else if (!e.isComposing && !e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey && wants(e.key, caret())) {
    e.preventDefault();
    if (e.key === 'ArrowUp') recallUp().catch((err) => sys(err.message, true));
    else recalled(recall.down());
  }
});

// ---------- 上下键找回以前发过的话 ----------
function caret() {
  const css = getComputedStyle(input);
  const inner = input.scrollHeight - parseFloat(css.paddingTop) - parseFloat(css.paddingBottom);
  return { at: input.selectionStart, end: input.value.length, selected: input.selectionStart !== input.selectionEnd,
    oneLine: inner < 1.6 * parseFloat(css.lineHeight), browsing: recall.back > 0 };
}

function recalled(text) {
  if (text === null) return;
  input.value = text;                 // 不发 input 事件：那是自己动手改；也不弹斜杠菜单，不然上下键就被它接走了
  slashPop.hidden = true;
  autosize();
  input.setSelectionRange(text.length, text.length);
}

function keepPast(items) {            // 会话里的下标换会话就不作数了，按时间认哪些已经有了
  recall.older(items.filter((it) => it.role === 'user' && it.ts < past.ts).map((it) => it.text));
  if (items.length) past.ts = Math.min(past.ts, items[0].ts);
}

async function recallUp() {
  if (fetching) return;
  if (recall.end && past) {           // 手上的翻完了：先取今天更早的，再取前几天的
    fetching = true;
    try {
      while (recall.end) {
        let res;
        if (past.more) res = await request({ type: 'history', session: past.session, before: past.before });
        else {
          past.rest ??= (await request({ type: 'history_sessions' })).sessions.map((s) => s.name);
          if (!past.rest.length) break;
          past.session = past.rest.shift();
          res = await request({ type: 'history', session: past.session });
        }
        past.before = res.start;
        past.more = res.more;
        keepPast(res.items);
      }
    } finally { fetching = false; }
  }
  recalled(recall.up(input.value));
}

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
