// 输入框里按上下键，找回以前发过的话。只管状态和“这次按键该不该管”，不碰页面，有测试。
// 只放在内存里：以前的话本来就在会话日志中，要用时向网关取，不另存一份。

export class Recall {
  constructor() {
    this.items = [];          // 旧的在前
    this.back = 0;            // 往回翻了几条，0 = 没在翻
    this.draft = '';          // 开始翻之前正在打的
  }

  add(text) {                 // 刚发出去的。连着发两遍一样的只记一次
    if (this.items.at(-1) !== text) this.items.push(text);
    this.leave();
  }

  older(texts) {              // 更早的接在前面。back 是从新的往回数的，不受影响
    const all = [...texts, ...this.items];
    this.items = all.filter((t, i) => t !== all[i + 1]);
  }

  get end() { return this.back >= this.items.length; }       // 手上的翻完了，该去取更早的

  up(current) {
    if (this.end) return null;
    if (!this.back) this.draft = current;
    return this.items.at(-(++this.back));
  }

  down() {                    // 翻过最新的一条，就回到原来在打的
    if (!this.back) return null;
    this.back -= 1;
    return this.back ? this.items.at(-this.back) : this.draft;
  }

  leave() { this.back = 0; }  // 自己动手改了：之后算新的草稿
}

// 上下键在多行文字里本来是移动光标，只有光标没处可去时才用来翻。at / end：光标在哪、文字多长；oneLine：显示出来只有一行；
// 正在翻、光标还停在末尾（翻出来时放的位置），就一直翻下去，不然翻到一段长的就卡住了
export function wants(key, { at, end, selected, oneLine, browsing }) {
  if (selected) return false;
  if (key === 'ArrowUp') return oneLine || at === 0 || (browsing && at === end);
  return key === 'ArrowDown' && browsing && (oneLine || at === end);
}
