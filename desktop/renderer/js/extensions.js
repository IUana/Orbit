// 扩展在桌面端登记的东西（D83 ⑨）。壳不认识任何具体功能：侧栏、任务页、目标页、画像页里属于扩展的部分都从这里取。
// 一个扩展 = myagent/extensions/<名字>/desktop/index.js，导出 register(ui)；要用的函数从 /js/ui.js 导入。
// 开着哪些由网关说了算（welcome 和 catalog 消息里的 extensions）；脚本加载过就留着，关掉时只是不再拿它登记的东西。
import { $, h, icon } from './dom.js';
import { on } from './gw.js';

const registered = new Map();        // 扩展名 → { pages, parts }；加载失败的是 null
let enabled = [];
const listeners = [];

class ExtensionUI {
  constructor(name) { Object.assign(this, { name, pages: [], parts: [] }); }

  // 侧栏里的一页。head：标题右边的东西；body：页面内容；load：每次打开时取数据、画出来；wide：左右两栏的宽版面
  page({ id, title, icon: ic, order = 100, wide = false, head = [], body = [], load }) {
    const again = h('button', { class: 'btn ghost small', onclick: () => run(load) }, icon('refresh', 15), '刷新');
    $('main').append(h('section', { id: `page-${id}`, class: 'page' }, h('div', { class: `page-inner${wide ? ' wide' : ''}` },
      h('header', { class: 'page-head' }, h('h1', { class: 'serif', text: title }), head, again), body)));
    this.pages.push({ id, title, icon: ic, order, load });
  }

  // 共用页面里自己的那一份。slot 有哪些、各要什么字段，见各页面顶上的说明（tasks / goals / profile），另有 chips（空白页上的示例）、message（主动消息下面的按钮），
  // card（对话里的卡片，render(local) → 元素；local 是网关那边放在卡片上的，不是自己的就返回 null），
  // paper（论文页的一篇笔记后面，render(n, { point, again }) → 元素；again(扩展名) 请论文扩展把这篇再交过来一次；切回论文页时元素会收到 shown 事件），settings（设置页里跟在自己设置项后面的一行，render() → 元素）和 wizard（首启向导最后一步的一块，render() → 元素）
  part(slot, part) { this.parts.push({ slot, order: 100, ext: this.name, ...part }); }

  css(file) { document.head.append(h('link', { rel: 'stylesheet', href: `/ext/${this.name}/${file}` })); }
}

let report = () => {};
export function onError(fn) { report = fn; }
const run = (load) => Promise.resolve().then(load).catch((e) => report(e.message));

const collect = (key) => enabled.flatMap((n) => registered.get(n)?.[key] || []).sort((a, b) => a.order - b.order);
export const pages = () => collect('pages');
export const parts = (slot) => collect('parts').filter((p) => p.slot === slot);
export function onExtensions(fn) { listeners.push(fn); }

async function load(name) {
  if (registered.has(name)) return;
  const ui = new ExtensionUI(name);
  registered.set(name, null);
  try {
    (await import(`/ext/${name}/index.js`)).register(ui);
    registered.set(name, ui);
  } catch (e) {                      // 一个扩展的页面坏了只少它自己的
    console.error(name, e);
    report(`「${name}」的页面没有加载成：${e.message}`);
  }
}

export async function syncExtensions(names = []) {
  await Promise.all(names.map(load));
  enabled = names;
  for (const fn of listeners) fn();
}
on('catalog', (msg) => syncExtensions(msg.extensions));
