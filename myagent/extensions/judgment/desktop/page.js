// 判断页（D81 ⑭）：左边是判断过的事（还没开始和正在跑的卡片在最上面），右边是一条判断：结论、正反依据、改口记录、逐条标准。
// 这里不能改结论：不同意只记异议，有新情况去对话里说。原文摘录是外部文字，一律 textContent，网址也只当文字显示。
import { $, closeModal, confirmDialog, draftInChat, h, icon, on, openModal, openPage, request, state, when } from '/js/ui.js';

const FINDING = { ok: '过得去', bad: '过不去', unclear: '看不出' };
const RESULTS = [['right', '对'], ['wrong', '错'], ['unclear', '看不出来']];
const POLL = 4000;              // 有正在跑的判断时，隔多久看一次
let selected = null;            // 选中的判断编号
let version = null;             // 正在回看的旧版本；null = 现行的
let last = '';                  // 上次画出来的列表，没变就不重画（免得打断正在看的内容）
let timer = 0;

export const page = {
  id: 'judgments', title: '判断', icon: 'scale', order: 10, wide: true, load: loadJudgments,
  head: [h('span', { id: 'judgments-msg', class: 'flash', role: 'status' })],
  body: [h('div', { id: 'judgments-record' }), h('div', { class: 'split' }, h('div', { id: 'judgments-list' }),
    h('article', { id: 'judgments-detail' }, h('p', { class: 'empty', text: '加载中…' })))],
};

const visible = () => $('#page-judgments').classList.contains('active');

async function loadJudgments() {
  const res = await request({ type: 'judgments_overview' });
  await show(res);
}

async function show(res, force = true) {
  clearTimeout(timer);
  const busy = res.cards.some((c) => c.running) || res.judgments.some((d) => d.updating);
  if (busy) timer = setTimeout(poll, POLL);
  const now = JSON.stringify(res);
  if (!force && now === last) return;
  last = now;
  if (!res.judgments.some((d) => d.topic === selected)) [selected, version] = [res.judgments[0]?.topic ?? null, null];
  renderList(res);
  if (selected !== null) await open(selected, version);
  else $('#judgments-detail').replaceChildren(intro());
}

async function poll() {
  if (!visible() || !state.connected) return;
  try { await show(await request({ type: 'judgments_overview' }), false); } catch { timer = setTimeout(poll, POLL); }
}

function intro() {
  return h('div', { class: 'empty' },
    h('p', { text: '还没有判断过的事。科研选题或项目上拿不准的取舍，在对话里直接问，比如：' }),
    h('p', { class: 'muted', text: '“这学期要不要自己训一个 7B 模型？我只有一张 8G 的显卡，离开题六周。”' }),
    h('p', { text: '我会先列出问题、条件和标准给你看。你点“开始判断”后，我单独判断，看不到你的倾向；结果留在这一页。' }));
}

// ---------- 列表 ----------
function renderList(res) {
  $('#judgments-record').replaceChildren(...res.record.map(recordRow));
  $('#judgments-list').replaceChildren(
    ...res.due.length ? [dueBox(res)] : [],
    ...res.cards.map(cardRow),
    ...res.judgments.map((d) => h('button', { class: `jd${d.topic === selected ? ' active' : ''}`, dataset: { topic: d.topic }, onclick: () => pick(d.topic) },
      h('div', { class: 'title', text: d.question }),
      h('div', { class: 'spot-meta' },
        h('span', { class: 'pill', text: d.verdict_label }),
        d.updating ? h('span', { class: 'pill warn', text: '正在重新判断' }) : null,
        d.objections ? h('span', { class: 'pill', text: `你不同意 ${d.objections}` }) : null,
        h('span', { class: 'muted small', text: when(d.created_at) })))),
    ...(res.cards.length || res.judgments.length ? [] : [h('p', { class: 'empty', text: '暂无判断' })]));
}

// 成绩：一类一行。对错都是你标的；样本不够时后端不给比例。够好了才出现放权按钮，开了随时能关
function recordRow(r) {
  return h('div', { class: 'jd-record' }, h('span', { text: r.text }),
    r.auto || r.can_relax ? h('button', { class: 'btn small', text: r.auto ? '改回等我点' : '以后不用等我点', onclick: async () => {
      if (r.auto || await confirmDialog('以后直接开始判断', `「${r.label}」以后出了卡片就直接开始，不等你点。结论仍然只是建议，最近几条变差会自动改回来。`, '好')) act({ action: 'auto', category: r.category, on: !r.auto });
    } }) : null);
}

function dueBox(res) {
  return h('div', { class: 'jd-card jd-due' }, h('b', { text: '这些预测到期了，对不对？' }),
    res.due.map((p) => h('div', {}, h('div', { text: p.text }), h('div', { class: 'muted small', text: `#${p.topic} ${p.question}，${p.due} 到期` }), markRow(p))),
    h('div', { class: 'muted small', text: res.hint }));
}

const markRow = (p) => h('div', { class: 'btn-row' }, RESULTS.map(([id, label]) =>
  h('button', { class: `btn small${p.result === id ? ' primary' : ''}`, text: label, onclick: () => act({ action: 'mark', prediction: p.id, result: id }) })));

function prediction(p) {
  return h('li', {}, `${p.due}：${p.text}`, p.label ? h('span', { class: 'muted small', text: `（${p.label}）` }) : null, p.open ? markRow(p) : null);
}

function cardRow(c) {
  return h('div', { class: 'jd-card' },
    h('div', { text: c.question }),
    h('details', {}, h('summary', { text: `${c.facts.length} 条条件，${c.criteria.length} 条标准` }),
      h('ul', {}, c.facts.map((t) => h('li', { text: t }))),
      h('ul', {}, c.criteria.map((x) => h('li', { text: (x.top ? '★ ' : '') + x.text })))),
    c.running ? h('div', { class: 'muted small', text: '正在判断，大约两三分钟' })
      : h('div', { class: 'btn-row' },
        h('button', { class: 'btn primary small', text: '开始判断', onclick: () => act({ action: 'confirm', card: c.id }) }),
        h('button', { class: 'btn ghost small', text: '不用了', onclick: () => act({ action: 'discard', card: c.id }) })));
}

function pick(topic) {
  [selected, version] = [topic, null];
  for (const b of document.querySelectorAll('#judgments-list .jd')) b.classList.toggle('active', Number(b.dataset.topic) === topic);
  $('#judgments-detail').scrollTop = 0;
  return open(topic, null);
}

async function act(msg) {
  try {
    const res = await request({ type: 'judgment_action', ...msg });
    flash(res.text);
    await show(res);
  } catch (e) {
    flash(e.message, true);
  }
}

function flash(text, error = false) {
  const el = $('#judgments-msg');
  el.className = error ? 'flash err' : 'flash';
  el.textContent = text || '';
  clearTimeout(flash.t);
  flash.t = setTimeout(() => { el.textContent = ''; }, 8000);
}

// ---------- 详情 ----------
async function open(topic, ver) {
  const box = $('#judgments-detail');
  try {
    const d = await request({ type: 'judgment_detail', topic, ...(ver === null ? {} : { version: ver }) });
    if (selected !== topic || version !== ver) return;          // 等的时候又点了别的
    box.replaceChildren(...detail(d));
  } catch (e) {
    if (selected === topic) box.replaceChildren(h('p', { class: 'err', text: e.message }));
  }
}

function section(title, ic, ...children) {
  return h('section', { class: 'goal-sec' }, h('h4', {}, ic ? icon(ic, 15) : null, title), ...children);
}

const bullets = (rows) => h('ul', { class: 'jd-list' }, rows.map((t) => h('li', { text: t })));

function detail(d) {
  return [
    d.current ? null : h('div', { class: 'jd-old' }, h('span', { text: `这是第 ${d.version} 版（${when(d.created_at)}），后来重新判断过。` }),
      h('button', { class: 'btn small', text: '看现在的结论', onclick: () => goto(null) })),
    h('h2', { class: 'serif', text: d.question }),
    h('div', { class: 'meta' }, h('span', { class: 'pill', text: d.category }), h('span', { class: 'muted', text: `#${d.topic}，${when(d.created_at)}` }),
      d.updating ? h('span', { class: 'pill warn', text: '正在按你补充的内容重新判断' }) : null),
    h('div', { class: 'jd-verdict' },
      h('div', { class: 'word', text: d.verdict_label }),
      h('div', { class: 'what', text: `提议：${d.action}。把握：${d.confidence_label}${d.review ? `，${d.review.label}` : ''}` }),
      h('p', { text: d.summary })),
    d.current ? actions(d) : null,
    h('div', { class: 'jd-sides' }, side('支持这样做', d.for), side('反对这样做', d.against)),
    section('改口记录', 'clock', timeline(d)),
    section('逐条标准', 'check', h('div', { class: 'jd-crit' }, d.criteria.map((c) => [
      h('div', { class: `f-${c.finding}`, text: FINDING[c.finding] }),
      h('div', {}, h('div', { text: (c.top ? '★ ' : '') + c.text }), c.why ? h('div', { class: 'muted small', text: c.why }) : null)]))),
    d.flips.length ? section('什么会改变这个结论', 'refresh', bullets(d.flips.map((x) => `${x.when} → ${x.to}`))) : null,
    d.predictions.length ? section('到时候可以检验的预测', 'eye', h('ul', { class: 'jd-list' }, d.predictions.map(prediction))) : null,
    d.unknowns.length ? section('还不确定的', null, bullets(d.unknowns)) : null,
    d.review ? section('审阅', 'shield', bullets(d.review.lines)) : null,
    d.coverage.length ? section('查过哪里', 'book', bullets(d.coverage),
      d.papers.length ? h('p', { class: 'muted small', text: '用到的论文' }) : null,
      d.papers.length ? bullets(d.papers.map((p) => `《${p.title}》 ${p.url}`)) : null) : null,
    section('锁定的条件', 'person', d.facts.length ? h('ul', { class: 'jd-list' }, d.facts.map((f) => h('li', { title: `你的原话：${f.quote}` },
      f.text, f.added ? h('span', { class: 'muted small', text: `（后来补充：${f.added}）` }) : null))) : h('p', { class: 'empty', text: '没有给条件' })),
  ].filter(Boolean);
}

function side(title, rows) {
  return h('section', {}, h('h4', { text: title }), rows.map((r) => h('div', { class: 'jd-reason' }, h('div', { text: r.text }), r.sources.map(source))));
}

function source(s) {
  const body = h('button', { class: 'body', 'aria-expanded': 'false', title: '点一下看全文',
    onclick: () => body.setAttribute('aria-expanded', String(body.getAttribute('aria-expanded') !== 'true')) },
  s.kind === 'quote' ? `《${s.title}》：“${s.text}”` : s.text);
  return h('div', { class: `jd-src ${s.kind}` }, h('span', { class: 'tag', text: s.label }), body);
}

function timeline(d) {
  return h('ol', { class: 'jd-time' }, d.timeline.map((t) => {
    if (t.kind === 'objection') {
      return h('li', {}, h('div', { class: 'muted small', text: when(t.at) }), h('div', { text: `你不同意：“${t.quote}”` }),
        h('div', { class: 'muted small', text: '没有新内容，结论不变' }));
    }
    const shown = t.version === d.version;
    return h('li', { class: t.changed || t.version === 1 ? 'changed' : '' },
      h('div', { class: 'muted small' }, when(t.at), shown ? '，正在看这一版 ' : ' ',
        shown || d.versions === 1 ? null : h('button', { class: 'link', text: '看这一版', onclick: () => goto(t.version) })),
      t.version === 1 ? h('div', { text: `第一次判断：${t.verdict_label}` }) : [
        h('div', { text: `${t.why}：“${t.quote}”` }),
        t.action ? h('div', { class: 'small', text: `提议改成：${t.action}` }) : null,
        h('div', {}, h('b', { text: t.changed ? `「${t.from_label}」改成「${t.verdict_label}」` : `重新判断后还是「${t.verdict_label}」` }),
          t.held ? h('span', { class: 'muted small', text: '（没有理由用到新内容，不足以改结论）' }) : null),
        t.promise ? h('div', { class: 'small', text: `满足了之前写下的条件：${t.promise}` }) : null],
      t.changed ? h('div', { class: 'muted small', text: t.summary }) : null);
  }));
}

function goto(ver) {
  const now = version;
  version = ver;
  if (now !== ver) $('#judgments-detail').scrollTop = 0;
  return open(selected, ver);
}

function actions(d) {
  return h('div', { class: 'goal-actions' },
    h('button', { class: 'btn small', title: '去对话里说新的事实，我会重新判断', onclick: () => discuss(d) }, icon('chat', 14), '有新情况'),
    h('button', { class: 'btn small', text: '不同意', onclick: () => object(d) }),
    h('span', { class: 'grow' }),
    h('button', { class: 'btn ghost small', text: '删除', onclick: async () => {
      if (await confirmDialog('删除这条判断', `删除「${d.question}」的结论、改口记录和你的异议？删掉就找不回来了。`, '删除')) act({ action: 'delete', topic: d.topic });
    } }));
}

async function discuss(d) {
  try {
    await request({ type: 'judgment_action', action: 'discuss', topic: d.topic });
    draftInChat(`关于「${d.question}」，有新情况：`);
  } catch (e) { flash(e.message, true); }
}

function object(d) {
  const why = h('textarea', { rows: 3, 'aria-label': '不同意的理由', placeholder: '可以不写' });
  openModal([
    h('h3', { text: '不同意这个结论' }),
    h('p', { class: 'muted', text: '我会记下来，结论不会变。如果有我不知道的事实，用“有新情况”告诉我，我会重新判断。' }),
    why,
    h('div', { class: 'row-end' },
      h('button', { class: 'btn ghost', text: '算了', onclick: closeModal }),
      h('button', { class: 'btn primary', text: '记下不同意', onclick: () => { closeModal(); act({ action: 'object', topic: d.topic, quote: why.value.trim() }); } })),
  ]);
  why.focus();
}

// 对话里那条结果下面的“在判断页看”，和晚间消息里的“去判断页标”（没有编号，停在原来选中的那条）
export function messageButton({ text, source }) {
  const topic = source === 'judgment' && /判断 #(\d+)/.exec(text)?.[1];
  if (!topic && (source === 'judgment' || !text.includes('/判断 mark '))) return null;       // 到期的预测：桌面端不用敲命令，去页面上点
  return h('button', { class: 'btn ghost small', text: topic ? '在判断页看' : '去判断页标', onclick: () => {
    [selected, version] = [topic ? Number(topic) : selected, null];
    openPage('judgments');
  } });
}
on('proactive', (msg) => { if (msg.source === 'judgment' && visible()) loadJudgments().catch(() => {}); });
