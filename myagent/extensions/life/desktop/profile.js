// 画像页里生活的部分：生活标签页、总览里“这几天晚上的空档”、今天的日程和提醒、生活里记得的事。只读，数据是 data.life。
import { btn, day, focusMemory, h, head, hhmm, link, muted, openPage, pct, request, tip, toMemory, when } from '/js/ui.js';

const WEEKDAY = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
let page = null;
let cal = null;                       // null = 还没取到；取到后是 {configured, days, error?}
const L = () => page.data.life;

export const part = {
  order: 20,
  tab: { id: 'life', title: '生活', render: life },
  load, today, phrases, brief,
  note: '账目和日历不会自动带进对话；你问到花销、早报算空闲时间时才会去查。',
};

// 日历要联网，后到：先画别的，取到了再补
async function load(p) {
  page = p;
  cal = p.data.calendar ? null : { configured: false, days: [] };
  if (cal) return;
  const mine = p.seq;
  let got;
  try {
    got = await request({ type: 'profile_calendar' }, 90000);
  } catch (e) {
    got = { configured: true, error: e.message, days: [] };
  }
  if (mine !== p.seq) return;
  cal = got;
  p.render('life');
}

function today() {
  const d = cal?.days?.[0];
  return { slot: d?.slot || null, busy: d?.busy || [],
    reminders: L().reminders.filter((r) => page.dateOf(r.at) === page.data.today).map((r) => ({ t: page.hourOf(r.at), name: r.name })) };
}

function phrases() {
  return { lead: '生活里，', max: 5, items: L().facts.map((f) => ({ id: `fact:${f.id}`, side: 'life', text: f.short, title: '生活里记得的事',
    full: f.text, quote: f.quote, source: `记于 ${when(f.created_at)}`, scope: '说到生活的事才会带上；聊学习时最多带两条很相关的。',
    act: [['去记忆页改', () => focusMemory({ ...f, state: 'active' })]] })) };
}

const minutes = (slot) => (slot ? Math.round((slot[1] - slot[0]) * 60) : 0);
const short = (m) => (!m ? '没空' : m < 60 ? `${m} 分` : `${+(m / 60).toFixed(1)} 小时`);

function brief() {
  const box = (...c) => h('section', {}, head('这几天晚上的空档', link('看一周', () => page.go('life'))), ...c);
  if (!cal) return box(muted('正在读日历…'));
  if (!cal.configured) return box(h('p', { class: 'muted', text: '没接日历，看不出哪天有空。' }), h('div', { class: 'pf-row' }, btn('去设置里接上', () => openPage('settings'))));
  if (cal.error) return box(h('p', { class: 'muted', text: '日历没取到，这里先不猜。过一会儿重新打开这个页面再试。' }));
  const max = Math.max(60, ...cal.days.map((d) => minutes(d.slot)));
  return box(h('div', { class: 'pf-evenings' }, cal.days.map((d, i) => h('div', { class: i ? '' : 'today' },
    h('span', { class: 'n', text: short(minutes(d.slot)) }),
    h('span', { class: 'track' }, h('i', { style: { height: `${(minutes(d.slot) / max) * 100}%` } })),
    h('span', { class: 'muted', text: i ? WEEKDAY[d.weekday] : '今天' })))),
  muted(`18:00 到${page.quietFrom() ? ` ${page.data.quiet[0]} ` : '半夜'}之间最长的一段。`));
}

function life() {
  const { facts, ledger: money, reminders: rows } = L();
  return [
    weekStrip(),
    h('div', { class: 'pf-two wide' },
      h('section', {}, head('生活里它记得的事', link('去记忆页', () => toMemory())),
        facts.length ? h('ul', { class: 'pf-facts' }, facts.slice(0, 12).map((f) => h('li', {},
          h('button', { onclick: () => focusMemory({ ...f, state: 'active' }), title: '去记忆页看或改' }, h('span', { text: f.text.replace(/^用户的?/, '') })),
          f.quote ? h('q', { text: f.quote }) : null, h('small', { class: 'muted', text: day(f.created_at) }))))
          : h('p', { class: 'muted', text: '还没有。聊到作息、饮食、习惯，会自动归到生活，记在这里。' })),
      h('section', {}, ...ledger(money), reminders(rows))),
  ];
}

function weekStrip() {
  const { hourOf, dateOf, data } = page;
  const A = 7;
  const W = (t) => `${((Math.max(A, t) - A) / (24 - A)) * 100}%`;
  const width = (a, b) => `calc(${((b - Math.max(A, a)) / (24 - A)) * 100}% - 2px)`;
  const block = (cls, a, b, name) => (b > A ? h('i', { class: `blk ${cls}`, style: { left: W(a), width: width(a, b) }, 'aria-label': `${hhmm(a)} 到 ${hhmm(b)}，${name}`, role: 'img',
    onpointermove: (e) => tip(e, `${name}，${hhmm(a)} 到 ${hhmm(b)}`), onpointerleave: (e) => tip(e, '') }) : null);
  const [y, m, d0] = data.today.split('-').map(Number);
  const q = page.quietFrom();
  const days = Array.from({ length: 7 }, (_, i) => {
    const d = new Date(Date.UTC(y, m - 1, d0 + i));
    const iso = d.toISOString().slice(0, 10);
    const c = cal?.days?.find((x) => x.date === iso);
    return h('div', { class: `day${i ? '' : ' today'}` },
      h('span', { class: 'name' }, i ? WEEKDAY[(d.getUTCDay() + 6) % 7] : '今天', h('small', { text: d.getUTCDate() })),
      h('div', { class: 'lane' }, q !== null ? block('quiet', q, 24, '不主动打扰') : null,
        c?.slot ? block('free', c.slot[0], c.slot[1], '晚上最长的空档') : null,
        (c?.busy || []).map(([a, b]) => block('busy', a, b, '日程')),
        c?.all_day ? h('span', { class: 'allday', text: `${c.all_day} 个全天日程` }) : null,
        L().reminders.filter((r) => dateOf(r.at) === iso && hourOf(r.at) >= A).map((r) => h('i', { class: 'pin', style: { left: W(hourOf(r.at)) }, role: 'img', 'aria-label': `${hhmm(hourOf(r.at))}，${r.name}`,
          onpointermove: (e) => tip(e, `${hhmm(hourOf(r.at))}，${r.name}`), onpointerleave: (e) => tip(e, '') })),
        i ? null : h('i', { class: 'now', style: { left: W(data.hour) } })));
  });
  const legend = [cal?.configured && !cal.error ? ['busy', '日程'] : null, cal?.configured && !cal.error ? ['free', '晚上的空档'] : null, ['pin', '提醒'], q !== null ? ['quiet', '不主动打扰'] : null].filter(Boolean);
  const note = !cal ? '正在读日历…' : !cal.configured ? null : cal.error ? '日历没取到，下面只有提醒和安静时段。' : null;
  return h('section', {}, head('接下来一周', h('div', { class: 'pf-legend' }, legend.map(([k, t]) => h('span', {}, h('i', { class: `sw ${k}` }), t)))),
    cal && !cal.configured ? h('p', { class: 'muted small' }, '没接日历，下面只有提醒和安静时段。 ', link('去设置里接上', () => openPage('settings'))) : null,
    note ? muted(note) : null,
    h('div', { class: 'pf-week' }, h('div', { class: 'hours' }, [8, 12, 16, 20, 24].map((t) => h('span', { style: { left: W(t) }, text: `${t}:00` }))), days));
}

function ledger(l) {
  if (!l) return [];
  const money = (v) => Math.round(v).toLocaleString('zh-CN');
  const cny = l.totals.CNY || 0;
  const total = l.budgets.find((b) => b.category === '总');
  const over = total && total.ratio >= 1;
  return [head(`${l.month} 月花销`, l.count ? h('span', { class: 'muted small', text: `${l.count} 笔` }) : null),
    l.count || total ? h('p', { class: 'pf-spend' }, h('span', { class: 'big', text: money(cny) }), h('span', { class: 'muted', text: total ? ` / ${money(total.cap)} 元` : ' 元' })) : muted('这个月还没有记账。说一句“午饭 25”就行。'),
    total ? h('div', { class: `pf-meter${over ? ' over' : ''}`, role: 'img', 'aria-label': `预算用了 ${pct(total.ratio)}` }, h('i', { style: { width: `${Math.min(100, total.ratio * 100)}%` } })) : null,
    over ? h('p', { class: 'small err', text: `超出 ${money(total.spent - total.cap)} 元` }) : null].filter(Boolean);
}

function reminders(rows) {
  return h('div', {}, head('接下来的提醒', link('去任务页', () => openPage('tasks'))),
    rows.length ? h('ul', { class: 'pf-reminders' }, rows.slice(0, 5).map((r) => h('li', {}, h('span', { text: r.name }), h('small', { class: 'muted', text: `${when(r.at)}${r.repeat ? '，重复' : ''}` }))))
      : muted('没有排着的提醒。'));
}
