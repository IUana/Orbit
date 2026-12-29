"""研究卡片和文献对照表：Vault `Research/` 里每个课题的两个文件（不变量 8 的第五个可写目录）。

- `Research/<课题>.md`：当前问题、假设、实验设计、已放弃的路线、相关决定。agent 只在三种时候写它：建目标时写骨架、
  访谈后用户确认了（interview.py）、用户点了“采纳”（fit.py）。用户一改，owner 就变 human，agent 只能提议。
- `Research/<课题> · 文献对照.md`：agent 自己的文件，按 `goal_papers`（每周跟踪）和 `paper_fits`（精读后的对照）两张表整份重写。
  分开放是因为卡片注定会被用户改，要是文献表也在卡片里，用户一改 agent 就再也追加不了。
"""
import re
from datetime import datetime

from ...personal.clock import sched_zone
from ...personal.goals import update_constraints
from ...personal.memory.text import squeeze
from ...personal.vault import parse_frontmatter, safe_name, safe_write_vault_file

CARD_SECTIONS = (("problem", "当前问题"), ("hypothesis", "假设"), ("design", "实验设计"), ("abandoned", "已放弃的路线"))
RELATIONS = {"overlap": "直接重合", "method": "方法可借鉴", "progress": "普通进展", "unrelated": "无关"}
SECTION, WHOLE = 600, 1500              # 一节：每周对照给模型看多少字、最多读多少字（采纳的都接在“实验设计”后面，会变长）
TODO = "（待补充：直接在 Obsidian 里写，或者跟我说）"
BORROWED = "- 借自"                     # 采纳进来的行都以它开头：改写这一节时留着，算“卡片变了没有”时不算
FITS = """CREATE TABLE IF NOT EXISTS paper_fits(
  id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id TEXT NOT NULL, paper_key TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
  short TEXT NOT NULL DEFAULT '', note_path TEXT, error TEXT NOT NULL DEFAULT '', relation TEXT, evidence TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '', fit_json TEXT NOT NULL DEFAULT '{}', adopted_json TEXT NOT NULL DEFAULT '{}', card TEXT NOT NULL DEFAULT '',
  seen_at REAL NOT NULL, written INTEGER NOT NULL DEFAULT 0, UNIQUE(goal_id, paper_key))"""


# ---------------- 研究卡片 ----------------
def card_paths(goal: dict) -> tuple[str, str]:
    c = goal["constraints"]
    if c.get("card") and c.get("table"):
        return c["card"], c["table"]
    name = safe_name(re.sub(r"[#^\[\]]", "_", goal["goal"]), "课题", 60)      # 这几个字符会弄断 [[双链]]
    return f"Research/{name}.md", f"Research/{name} · 文献对照.md"


def ensure_card(vault, store, clock, goal: dict) -> dict:
    """建科研目标时写研究卡片骨架和空的文献表。已有同名文件一律不碰（可能是用户自己的）。"""
    if not vault:
        return {"written": False, "reason": "no_vault"}
    card_rel, table_rel = card_paths(goal)
    out = {"card": card_rel, "table": table_rel, "written": False}
    if not (vault / card_rel).exists():
        lines = ["---", f"id: research:{goal['id']}", f"goal_id: {goal['id']}", f"title: {goal['goal']}", "---", "",
                 f"# {goal['goal']}", ""]
        for key, label in CARD_SECTIONS:
            lines += [f"## {label}", goal["goal"] if key == "problem" else TODO, ""]
        table_name = table_rel.rsplit("/", 1)[-1].removesuffix(".md")
        lines += ["## 相关决定", "（我记下的决定见 /决定；这里写你自己的备注）", "", "## 文献对照", f"[[{table_name}]]", ""]
        res = safe_write_vault_file(vault, store, card_rel, "\n".join(lines), note_id=f"research:{goal['id']}",
                                    kind="research", title=goal["goal"])
        out["written"] = res.get("written", False)
    if not (vault / table_rel).exists():
        safe_write_vault_file(vault, store, table_rel, render_table(goal, []), note_id=f"research-table:{goal['id']}",
                              kind="research", title=f"{goal['goal']} · 文献对照")
    update_constraints(store, clock, goal["id"], card=card_rel, table=table_rel)
    return out


def read_card(vault, goal: dict) -> dict:
    """读研究卡片的各节（用户的文件也能读，只是不能写）。读不到就只有“当前问题” = 目标标题。"""
    out = {key: "" for key, _ in CARD_SECTIONS}
    text = ""
    if vault:
        path = vault / card_paths(goal)[0]
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
    _, body = parse_frontmatter(text) if text else ({}, "")
    by_label = {label: key for key, label in CARD_SECTIONS}
    cur = None
    for line in body.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            cur = by_label.get(m.group(1))
            continue
        if cur and line.strip() and TODO not in line:
            out[cur] = (out[cur] + "\n" + line.strip()).strip()[:WHOLE]
    out["problem"] = out["problem"] or goal["goal"]
    return out


def card_text(card: dict, each: int = SECTION) -> str:
    return "\n".join(f"{label}：{card[key][:each]}" for key, label in CARD_SECTIONS if card.get(key))


def own_card(card: dict) -> dict:
    """只留用户自己的话，去掉从论文采纳进来的行：对照时“你卡片里写的”只认这些；给主模型看卡片也只给这些（不变量 7）。"""
    return {key: "\n".join(x for x in card.get(key, "").splitlines() if not x.startswith(BORROWED)) for key, _ in CARD_SECTIONS}


def own_text(card: dict) -> str:
    return "\n".join(text for text in own_card(card).values() if text)


def filled(card: dict, goal: dict) -> bool:
    """填过没有：骨架里只有目标标题，拿它去对照等于没有依据。"""
    return any(line.strip() and line.strip() != goal["goal"] for line in own_text(card).splitlines())


def rewrite_card(vault, store, clock, goal: dict, change: dict) -> dict:
    """改卡片的几节：change = {节: fn(原来的文字) → 新的文字}。用户改过的卡片不写，只返回 owner_human。"""
    labels = dict(CARD_SECTIONS)
    if not vault:
        raise ValueError("没有配置知识库（PA_VAULT），研究卡片写不了。")
    card_rel, _ = card_paths(goal)
    path = vault / card_rel
    if not path.is_file():
        ensure_card(vault, store, clock, goal)
    new = path.read_text(encoding="utf-8", errors="replace")
    for section, fn in change.items():
        pat = re.compile(rf"(^##\s+{re.escape(labels[section])}\s*\n)(.*?)(?=^##\s|\Z)", re.S | re.M)
        m = pat.search(new)
        text = fn("" if m is None or TODO in m[2] else m[2].strip()) or TODO
        new = new[:m.end(1)] + text + "\n\n" + new[m.end():] if m else new.rstrip() + f"\n\n## {labels[section]}\n{text}\n"
    return safe_write_vault_file(vault, store, card_rel, new, note_id=f"research:{goal['id']}", kind="research", title=goal["goal"])


def replacing(text: str):
    """换掉一节里用户的话，采纳进来的那几行留着。"""
    return lambda old: "\n".join([text, *(line for line in old.splitlines() if line.startswith(BORROWED))])


def edit_card(vault, store, clock, goal: dict, section: str, text: str) -> dict:
    """改研究卡片的一节（D73 ⑩ 要确认：网关把它标成审批档）。用户改过的卡片只返回提议，不写。"""
    labels = dict(CARD_SECTIONS)
    if section not in labels:
        raise ValueError(f"section 只能是 {' / '.join(labels)}")
    text = " ".join(str(text).split())[:SECTION]
    return {**rewrite_card(vault, store, clock, goal, {section: replacing(text)}), "section": labels[section], "text": text}


# ---------------- 文献对照表 ----------------
def _cell(text) -> str:
    return " ".join(str(text or "").replace("|", "／").split())


def render_table(goal: dict, rows: list[dict]) -> str:
    lines = ["---", f"id: research-table:{goal['id']}", f"goal_id: {goal['id']}", "untrusted_source: true", "---", "",
             f"# {goal['goal']} · 文献对照", "",
             "> 由 Orbit 追加：每周跟踪只看摘要，来源写着“精读”的读过全文。关系和说明来自隔离分读器，依据是原文的摘录。你改过这个文件以后，它不再往里写。", "",
             "| 日期 | 论文 | 来源 | 关系 | 依据（原文） | 说明 |", "| --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        title = f"[{_cell(r['title'])}]({r['url']})" if r.get("url") else _cell(r["title"])
        day = datetime.fromtimestamp(r["seen_at"], _tz()).strftime("%Y-%m-%d")
        lines.append(f"| {day} | {title} | {r['source']} | {RELATIONS.get(r['relation'], '')} | "
                     f"{_cell(r.get('evidence'))} | {_cell(r.get('note'))} |")
    return "\n".join(lines) + "\n"


def _tz():
    return sched_zone()


def title_key(title) -> str:
    """同一篇论文两边的 key 不一样（顶会池、arXiv、贴的链接），按标题认。"""
    return squeeze(title)


def fits(store, goal_id: str) -> list[dict]:
    """精读之后对照过、对照成了的。表由科研扩展自己建，第一次用到时才建。"""
    store.db.execute(FITS)
    return [dict(r) for r in store.db.execute("SELECT * FROM paper_fits WHERE goal_id = ? AND relation IS NOT NULL ORDER BY seen_at, id", (goal_id,))]


def listed(store, goal_id: str) -> list[dict]:
    """文献对照表里该有的行，按时间排。同一篇既跟踪过又精读过，只留精读的：它读过全文。"""
    read = [{**r, "key": r["paper_key"], "source": "精读", "premises_json": "[]"} for r in fits(store, goal_id) if r["relation"] != "unrelated"]
    known = {title_key(r["title"]) for r in read}
    weekly = [dict(r) for r in store.db.execute("SELECT * FROM goal_papers WHERE goal_id = ? AND stage = 'judged'"
                                                " AND relation IN ('overlap','method','progress') ORDER BY seen_at, coarse", (goal_id,))]
    return sorted([r for r in weekly if title_key(r["title"]) not in known] + read, key=lambda r: r["seen_at"])


def write_table(vault, store, clock, goal: dict, *, again: bool = False) -> tuple[int, str]:
    """把还没写进文献表的行补进去（整份按表重写）。返回 (新写入几行, 没写的原因)。
    again：没有新的行也重写一遍，重新对照后变成“关系不大”的那一行才会消失。"""
    if not vault:
        return 0, "no_vault"
    rows = listed(store, goal["id"])
    pending = [r for r in rows if not r["written"]]
    if not pending and not again:
        return 0, ""
    _, table_rel = card_paths(goal)
    res = safe_write_vault_file(vault, store, table_rel, render_table(goal, rows), note_id=f"research-table:{goal['id']}",
                                kind="research", title=f"{goal['goal']} · 文献对照")
    if not res.get("written"):
        return 0, res.get("reason") or "unknown"
    with store.db:
        for r in pending:
            table, key = ("paper_fits", "paper_key") if r["source"] == "精读" else ("goal_papers", "key")
            store.db.execute(f"UPDATE {table} SET written = 1 WHERE goal_id = ? AND {key} = ?", (goal["id"], r["key"]))
    return len(pending), ""
