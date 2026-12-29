// 记忆页（D74 ④）：关于我 / 规则 / 事实 / 决定 / 经历。每条显示来源原话、形成时间、分类、最近被哪次对话参考；
// 按钮等同亲手敲 /memory、/dream、/决定（“忘掉”是物理删除，先弹确认）。记忆文本都是网关给的纯文本，一律 textContent。
import { $, h, icon, when } from './dom.js';
import { request } from './gw.js';
import { loadHistory } from './chat.js';
import { confirmDialog } from './modal.js';
import { closeGraph, renderGraph } from './memory-graph.js';
import { ruleCard, rulesHead } from './memory-rules.js';
import { openPage } from './sidebar.js';

const GRAPH = 'graph';        // 轨道图（D78）：第一个标签，数据走单独的 memory_graph 请求
const view = { tab: GRAPH, space: '', q: '', show: 'active' };
let fresh = 0;               // 快速切标签时，只认最后一次请求的结果
let data = null;
let editing = null;          // 正在改写的记忆 id
let focusId = null;          // 从对话里点“在记忆页看”过来：渲染完滚到这条、闪一下

export async function loadMemory() {
  await fetchView();
}

async function fetchView(extra = {}) {
  const mine = ++fresh;
  const graph = view.tab === GRAPH;
  const msg = { type: 'memory_overview', ...view, ...(graph ? { tab: 'facts', space: '', q: '' } : {}), ...extra };
  if (!msg.space) delete msg.space;
  const [res, orbit] = await Promise.all([request(msg), graph ? request({ type: 'memory_graph' }) : null]);
  if (mine !== fresh) return;
  if (orbit) showGraph(res, orbit);
  else render(res);
}

async function act(action, id, arg, more = {}) {
  try {
    const msg = { type: 'memory_action', action, id, ...view, ...more };
    if (!msg.space) delete msg.space;
    if (arg !== undefined) msg.arg = arg;
    const res = await request(msg);
    editing = null;
    render(res);
    flash(res.text);
  } catch (e) {
    flash(e.message, true);
  }
}

function flash(text, error = false) {
  const el = $('#memory-msg');
  el.className = error ? 'flash err' : 'flash';
  el.textContent = text || '';
  clearTimeout(flash.t);
  flash.t = setTimeout(() => { el.textContent = ''; }, 8000);
}

// 对话里点“在记忆页看”：切到对应的栏、按这条的开头搜一下（可能不在第一页），渲染完滚过去
export function focusMemory(it) {
  view.tab = { fact: 'facts', episode: 'episodes', reflection: 'me' }[it.kind] || 'facts';
  view.space = '';
  view.show = it.state === 'active' ? 'active' : 'disabled';
  view.q = (it.text || '').slice(0, 16);
  focusId = it.id;
  openPage('memory');
}

function showGraph(res, orbit) {
  data = { ...res, tab: GRAPH };
  $('#page-memory').classList.add('is-graph');
  $('#memory-tools').replaceChildren(...toolbar(data, orbit));
  drawGraph(orbit);
}

function drawGraph(orbit) {
  renderGraph($('#memory-body'), orbit, { query: view.q, onOpen: (n) => {
    if (n.layer === 'core') { view.tab = 'me'; view.q = ''; fetchView(); } else focusMemory({ id: n.mid, kind: n.layer, text: n.text, state: 'active' });
  } });
}

function render(res) {
  data = res;
  closeGraph();
  $('#page-memory').classList.remove('is-graph');
  $('#memory-tools').replaceChildren(...toolbar(res));
  const body = [];
  if (res.tab === 'me') body.push(...meHead(res));
  if (res.tab === 'rules' && view.show === 'active') body.push(...rulesHead(res, act));
  if (!res.items.length) {
    body.push(h('p', { class: 'empty', text: view.q ? '没有匹配的记忆。' : (view.show === 'disabled' ? '没有停用的记忆。' : emptyText(res.tab)) }));
  }
  for (const it of res.items) body.push(itemCard(it, res.tab));
  if (res.more) {
    body.push(h('button', { class: 'btn ghost small more', text: `再显示 ${Math.min(40, res.total - res.offset - res.items.length)} 条`,
      onclick: async () => {
        const next = await request({ type: 'memory_overview', ...view, space: view.space || undefined, offset: res.offset + res.items.length });
        $('#memory-body .more')?.remove();
        data = next;
        for (const it of next.items) $('#memory-body').append(itemCard(it, next.tab));
        if (next.more) $('#memory-body').append(h('p', { class: 'muted small', text: '还有更多，缩小筛选范围看看。' }));
      } }));
  }
  $('#memory-body').replaceChildren(...body);
  if (focusId !== null) {
    const card = $(`#memory-body [data-mid="${focusId}"]`);
    focusId = null;
    if (card) {
      card.scrollIntoView({ block: 'center' });
      card.classList.add('hl');
      setTimeout(() => card.classList.remove('hl'), 2000);
    }
  }
}

function itemCard(it, tab) {
  if (tab === 'rules') return ruleCard(it, act, openSession);
  return tab === 'decisions' ? decisionCard(it) : memoryCard(it, tab);
}

function emptyText(tab) {
  return {
    rules: '还没有规则。在对话里说“以后……”“别再……”，就会记在这里。',
    me: '它还没有对你做出推断。聊得多了，每晚会从事实里归纳出一些规律放在这里。',
    facts: '还没有记住关于你的事实。',
    decisions: '还没有记下的决定。在对话里说“我决定……因为……”，确认后会出现在这里。',
    episodes: '还没有经历记录。',
  }[tab];
}

function toolbar(res, orbit = null) {
  const tabs = h('div', { class: 'segmented' }, ...Object.entries({ [GRAPH]: '轨道图', ...res.tabs }).map(([k, label]) => h('button', {
    class: k === res.tab ? 'on' : '', text: `${label} ${res.counts[k] ?? ''}`.trim(),
    onclick: () => { view.tab = k; editing = null; fetchView(); },
  })));
  if (orbit) {                 // 图上只留搜索：命中的亮着，其余变暗
    const find = h('input', { type: 'search', placeholder: '在图上找一条记忆', value: view.q });
    find.addEventListener('input', () => {
      clearTimeout(toolbar.t);
      toolbar.t = setTimeout(() => { view.q = find.value; drawGraph(orbit); }, 250);
    });
    return [tabs, h('div', { class: 'memory-filters' }, find)];
  }
  const space = h('select', { title: '按学习 / 生活 / 通用筛选', onchange: (e) => { view.space = e.target.value; fetchView(); } },
    h('option', { value: '', text: '全部', selected: !view.space }),
    ...Object.entries(res.spaces).map(([k, v]) => h('option', { value: k, text: v, selected: view.space === k })));
  const search = h('input', { type: 'search', placeholder: '搜索记忆或原话', value: view.q });
  search.addEventListener('input', () => {
    clearTimeout(toolbar.t);
    toolbar.t = setTimeout(() => { view.q = search.value; fetchView().then(() => $('#memory-tools input')?.focus()); }, 300);
  });
  const show = h('label', { class: 'check-label small' },
    h('input', { type: 'checkbox', checked: view.show === 'disabled',
      onchange: (e) => { view.show = e.target.checked ? 'disabled' : 'active'; fetchView(); } }),
    res.tab === 'decisions' ? '看撤回 / 被取代的' : '看已停用的');
  return [tabs, h('div', { class: 'memory-filters' }, res.tab === 'rules' ? null : space, search, show)];     // 规则按场合分，不分学习 / 生活
}

function meHead(res) {
  const out = [];
  const blocks = res.blocks.filter((b) => b.lines.length);
  if (blocks.length) {
    out.push(h('section', { class: 'mem-section' },
      h('h4', { text: '核心画像（学习画像和生活画像只在相关时带上，其余每次都带着）' }),
      ...blocks.map((b) => h('div', { class: 'mem-block' },
        h('div', { class: 'muted small', text: b.name }),
        h('ul', {}, ...b.lines.map((l) => h('li', { text: l }))))),
      h('p', { class: 'muted small', text: '改核心画像：在对话里直接说，或用 /profile。' })));
  }
  if (res.dream) {
    out.push(h('section', { class: 'mem-section dream' },
      h('h4', { text: `待确认的画像整理（${res.dream.date || ''}）` }),
      h('ol', {}, ...res.dream.ops.map((op) => h('li', {},
        h('span', { class: 'pill', text: `${{ add: '新增', replace: '替换', remove: '删除' }[op.op] || op.op} · ${op.block}` }), ' ',
        h('span', { text: op.text || op.old_text || '' }),
        op.reason ? h('div', { class: 'muted small', text: `原因：${op.reason}` }) : null))),
      res.dream.left_out.length ? h('div', { class: 'muted small' }, '放不下、没写进去的（先删几句旧的，再在对话里发 /dream run）：',
        h('ul', {}, ...res.dream.left_out.map((x) => h('li', { text: `${x.block}（${x.used} 字）：${x.text}` })))) : null,
      h('div', { class: 'btn-row' },
        res.dream.ops.length ? h('button', { class: 'btn primary small', text: '全部采纳', onclick: () => act('dream_accept') }) : null,
        h('button', { class: 'btn ghost small', text: res.dream.ops.length ? '忽略' : '知道了', onclick: () => act('dream_discard') }))));
  }
  out.push(h('h4', { class: 'mem-sub', text: '它对你的推断' }));
  if (res.denials.length) {
    out.push(h('details', { class: 'mem-denials' },
      h('summary', { text: `你否认过的推断 ${res.denials.length} 条（相似的结论不会再写进来）` }),
      h('ul', {}, ...res.denials.map((d) => h('li', {},
        h('span', { text: d.text }),
        h('span', { class: 'muted small', text: ` · ${when(d.created_at)}${d.hits ? ` · 挡住过 ${d.hits} 次` : ''}` }),
        h('button', { class: 'btn ghost small', text: '其实是对的', title: '恢复这条推断，撤掉否认',
          onclick: () => act('enable', d.memory_id) }))))));
  }
  return out;
}

function sourceLine(it) {
  if (it.kind === 'reflection') return null;
  if (it.edited) return h('div', { class: 'muted small', text: '你亲手改写的（旧版本留在历史里）' });
  if (it.quote) return h('div', {}, h('blockquote', { class: 'mem-quote', text: `“${it.quote}”` }), it.session ? h('div', { class: 'small' }, then(it.id)) : null);
  if (it.session) return h('div', { class: 'muted small' }, `来自 ${when(it.valid_from)} 的对话 `, then(it.id));
  return h('div', { class: 'faint small', text: it.origin === 'owner' ? '来自你的对话（早期记忆，没记原话）' : '' });
}

// D101：跳到当时那几句并标亮
const then = (id, text = '看当时的对话') => h('button', { class: 'link', text, onclick: () => openOrigin(id, (t) => flash(t, true)) });

// 改过几次的：点开才去取，按时间列出每一版和当时的原话，能退回去
function versionsOf(it) {
  if (!it.changed) return null;
  const box = h('ol', { class: 'mem-versions' });
  const el = h('details', { class: 'mem-evidence small' }, h('summary', { text: `改过 ${it.changed} 次` }), box);
  el.addEventListener('toggle', async () => {
    if (!el.open || box.childElementCount) return;
    try {
      const { versions } = await request({ type: 'memory_origin', id: it.id });
      box.replaceChildren(...versions.map((v) => h('li', { class: v.now ? 'now' : '' },
        h('div', {}, h('span', { class: 'muted', text: `${when(v.ts)} ` }), h('span', { text: v.text }), v.now ? h('span', { class: 'pill', text: '现在用的' }) : null),
        v.how ? h('span', { class: 'faint', text: `${v.how} ` }) : null, v.said ? h('span', { class: 'muted', text: `“${v.said}” ` }) : null,
        v.can_open ? then(v.id) : null, ' ',
        v.now || it.disabled ? null : h('button', { class: 'link', text: '改回这一版', title: '现在这版留在历史里，还能再改回来', onclick: () => act('back', v.id) }))));
    } catch (e) {
      box.replaceChildren(h('li', { class: 'faint', text: e.message }));
    }
  });
  return el;
}

function usedLine(it) {
  const u = it.used;
  if (!u || !u.count) return h('span', { class: 'faint', text: '还没被参考过' });
  const last = u.last;
  return h('span', {},
    `被参考 ${u.count} 次 · 最近 ${when(last.ts)}${last.via === 'tool' ? '（它主动查的）' : ''} `,
    last.session ? h('button', { class: 'link', text: '看那次对话', onclick: () => openSession(last.session) }) : null);
}

function memoryCard(it, tab) {
  const meta = h('div', { class: 'mem-meta small muted' },
    h('span', { class: 'pill', text: it.space_label }),
    h('span', { text: `记于 ${when(it.created_at)}` }),
    it.outside ? h('span', { text: it.outside, title: '那段对话里读过网页或论文，里面的说法可能来自它们，没有核实过' }) : null,
    it.until ? h('span', { text: it.disabled ? `${it.until} 的事` : `${it.until} 的事，过后一周自动停用` }) : null,
    usedLine(it));
  const body = editing === it.id ? editBox(it) : h('div', { class: 'mem-text', text: it.text });
  const evidence = it.evidence?.length ? h('details', { class: 'mem-evidence small' },
    h('summary', { text: `依据 ${it.evidence.length} 条` }),
    h('ul', {}, ...it.evidence.map((e) => h('li', {}, `${e.text} `, e.kind !== 'reflection' ? then(e.id) : null)))) : null;
  return h('article', { class: `mem-card${it.disabled ? ' dim' : ''}`, dataset: { mid: it.id } }, body, sourceLine(it), evidence, versionsOf(it), meta, actions(it, tab));
}

function editBox(it) {
  const ta = h('textarea', { rows: 2, class: 'mem-edit' });
  ta.value = it.text;
  setTimeout(() => ta.focus(), 0);
  return h('div', {}, ta, h('div', { class: 'btn-row' },
    h('button', { class: 'btn primary small', text: '保存（旧版本留底）', onclick: () => act('edit', it.id, ta.value.trim()) }),
    h('button', { class: 'btn ghost small', text: '取消', onclick: () => { editing = null; render(data); } })));
}

function actions(it, tab) {
  const btns = [];
  if (it.disabled) {
    btns.push(h('button', { class: 'btn ghost small', text: '恢复', onclick: () => act('enable', it.id) }));
  } else {
    if (tab === 'facts') btns.push(h('button', { class: 'btn ghost small', text: '改写', onclick: () => { editing = it.id; render(data); } }));
    if (tab === 'me') {
      btns.push(h('button', { class: 'btn ghost small', text: '不对', title: '否认这条推断：停用它，之后相似的结论也不再写进来',
        onclick: () => act('deny', it.id) }));
    }
    btns.push(spaceSelect(it));
    btns.push(h('button', { class: 'btn ghost small', text: '停用', title: '不再被召回，可以恢复', onclick: () => act('disable', it.id) }));
  }
  btns.push(h('button', { class: 'btn ghost small danger', text: '忘掉', onclick: async () => {
    const ok = await confirmDialog('彻底忘掉这条记忆？', `“${it.text.slice(0, 80)}”\n会从记忆库里物理删除，不能撤销。只想暂时不用请点“停用”。`, '忘掉');
    if (ok) act('forget', it.id);
  } }));
  return h('div', { class: 'btn-row mem-actions' }, ...btns);
}

function spaceSelect(it) {
  const sel = h('select', { class: 'small', title: '分错了？改完下一句话就生效',
    onchange: (e) => { if (e.target.value) act('space', it.id, e.target.value); } },
    h('option', { value: '', text: '改分类…' }),
    ...Object.entries(data.spaces).filter(([k]) => k !== it.space).map(([k, v]) => h('option', { value: k, text: v })));
  return sel;
}

function decisionCard(d) {
  const list = (title, rows) => (rows.length ? h('div', { class: 'small' },
    h('div', { class: 'muted', text: title }),
    h('ul', {}, ...rows.map((r) => h('li', {}, h('span', { text: r.text }),
      r.quote && r.quote !== r.text ? h('span', { class: 'faint', text: ` ——“${r.quote}”` }) : null)))) : null);
  return h('article', { class: `mem-card${d.status === 'active' || d.status === 'review' ? '' : ' dim'}` },
    h('div', { class: 'mem-text', text: d.conclusion }),
    d.quote ? h('blockquote', { class: 'mem-quote', text: `“${d.quote}”` }) : null,
    list('理由', d.reasons), list('前提（新证据动摇它们时会提醒你）', d.premises),
    h('div', { class: 'mem-meta small muted' },
      h('span', { class: `pill${d.status === 'review' ? ' warn' : ''}`, text: d.status_label }),
      h('span', { class: 'pill', text: d.space_label }),
      h('span', { text: `记于 ${when(d.created_at)}` }),
      d.review_at ? h('span', { text: `复盘 ${when(d.review_at)}` }) : null),
    d.status === 'active' || d.status === 'review' ? h('div', { class: 'btn-row mem-actions' },
      h('button', { class: 'btn ghost small', text: '撤回', onclick: async () => {
        if (await confirmDialog('撤回这条决定？', '历史还在，只是不再参与提醒。', '撤回')) act('decision_retract', d.id);
      } })) : null);
}

// 从一条记忆跳到当时那几句（记忆页和对话里“本轮参考了”共用）。翻不到就把原因交给 say 去显示
export async function openOrigin(id, say) {
  try {
    const got = await request({ type: 'memory_origin', id });
    if (got.missing) return say(got.missing);
    openPage('chat');
    await loadHistory(got.session, got);
  } catch (e) {
    say(e.message);
  }
}

async function openSession(name) {
  openPage('chat');
  try {
    await loadHistory(name === data?.current_session ? null : name);
  } catch (e) {
    flash(e.message, true);
  }
}
