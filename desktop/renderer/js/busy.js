// 任务还在跑时又发了一条（D82 的规则，D86 起桌面端也有）：等你选的那条、网关里排着的、发出去还没显示的。
// 只管状态，不碰页面，规则和 TUI 一致（myagent/pa/tui.py 的 View）。

export class Busy {
  constructor() {
    this.choice = '';               // 等你选“排队还是打断”的那条
    this.queued = [];               // 网关里排着的，以网关告诉的为准
    this.unshown = new Map();       // 发出去了、还没显示成用户消息的：编号 → 原文
    this.unsaved = new Map();       // 发出去了、网关还没说存下来的：编号 → 原文
    this.seq = 0;
  }

  ask(text) { this.choice = this.choice ? `${this.choice}\n${text}` : text; }        // 还没选又写了一条：并到一起选

  take() {
    const text = this.choice;
    this.choice = '';
    return text;
  }

  // later：现在还轮不到它，先记着，等网关说开始处理了再显示
  message(text, mode, later = false) {
    const id = `d${++this.seq}`;
    if (later) this.unshown.set(id, text);
    this.unsaved.set(id, text);
    return { type: 'input', text, if_busy: mode, id };
  }

  received(id) { this.unsaved.delete(id); }        // 网关存下来了，断开也不会丢（D97）

  started(id) {                     // 轮到哪条了；发的时候已经显示过的返回 undefined
    const text = this.unshown.get(id);
    this.unshown.delete(id);
    return text;
  }

  returned(texts) {                 // 退回输入框的不会再轮到
    for (const [id, text] of this.unshown) if (texts.includes(text)) this.unshown.delete(id);
  }

  // 和网关断开了：哪几句要放回输入框，网关那边存着几句。keeps：网关收下的都存着，起来后会接着处理（D97）
  lost(keeps = false) {
    const back = [...(keeps ? this.unsaved.values() : this.queued), this.choice].filter(Boolean);
    const kept = keeps ? this.queued.length : 0;
    this.queued = [];
    this.choice = '';
    this.unshown.clear();
    this.unsaved.clear();
    return { back, kept };
  }
}
