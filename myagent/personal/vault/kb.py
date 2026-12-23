"""内置知识库（D70 ⑤）：没有 Obsidian 也能用学习助理。

- 默认路径是“文档/MyAgent 知识库”（settings.FIELDS 里 PA_VAULT 的默认值）。格式和原来的 Vault 完全一样，
  用户随时可以用 Obsidian 打开这个文件夹；已经有 Vault 的用户把 PA_VAULT 指过去即可。
- 首启只建 agent 拥有的五个目录（不变量 8：agent 只写 Spots / Papers / Playbooks / MOC / Research），
  不写欢迎页、不建 .obsidian：已有 Vault 里原来的东西一律不碰，Obsidian 自己会建它的配置目录。
- 下面几个 kb_* 查询给桌面端“看知识点、掌握度和图谱”用：只读 memory.db（scan_vault 建好的索引），
  掌握度现算（R 用 mastery.retention），不往库里写。
"""
from pathlib import Path

from ..settings import default_kb_root as default_root  # noqa: F401  默认路径定义在 settings（字段表要用）
from .index import AGENT_DIRS
from .mastery import retention

MAX_SPOT_CHARS = 20_000


def ensure_knowledge_base(root: Path) -> dict:
    root = Path(root).expanduser()
    created = not root.exists()
    if root.exists() and not root.is_dir():
        raise NotADirectoryError(f"知识库路径不是文件夹：{root}")
    added = []
    for d in AGENT_DIRS:
        p = root / d
        if not p.is_dir():
            p.mkdir(parents=True, exist_ok=True)
            added.append(d)
    return {"root": str(root), "created": created, "added": added}


def _open_misconceptions(store) -> dict[str, int]:
    try:
        rows = store.db.execute("SELECT spot_id, COUNT(*) n FROM misconceptions"
                                " WHERE status IN ('suspected','active','repairing') GROUP BY spot_id").fetchall()
    except Exception:          # 旧库还没有 misconceptions 表（D68 之前）
        return {}
    return {r["spot_id"]: r["n"] for r in rows}


def overview(store, clock, root: Path | None) -> dict:
    now = clock.time()
    mis = _open_misconceptions(store)
    spots = []
    for r in store.db.execute("SELECT s.id, s.title, s.path, s.level, s.half_life_days, s.last_review, s.due,"
                              " n.owner FROM spots s LEFT JOIN notes n ON n.note_id = s.id"
                              " WHERE s.path IS NOT NULL ORDER BY s.title"):
        spots.append({"id": r["id"], "title": r["title"], "path": r["path"], "level": r["level"] or 0,
                      "retention": round(retention(r["half_life_days"] or 1.0, r["last_review"], now), 3),
                      "due": r["due"], "overdue": bool(r["due"] and r["due"] <= now), "owner": r["owner"] or "agent",
                      "misconceptions": mis.get(r["id"], 0)})
    counts = {kind: n for kind, n in store.db.execute("SELECT kind, COUNT(*) FROM notes GROUP BY kind")}
    return {"root": str(root) if root else None, "exists": bool(root and Path(root).is_dir()),
            "counts": counts, "spots": spots}


def spot_detail(store, clock, root: Path | None, spot_id: str) -> dict:
    r = store.db.execute("SELECT * FROM spots WHERE id = ? OR title = ?", (spot_id, spot_id)).fetchone()
    if r is None:
        raise KeyError(f"没有这个知识点：{spot_id}")
    text = ""
    if root and r["path"]:
        p = (Path(root) / r["path"]).resolve()
        if p.is_relative_to(Path(root).resolve()) and p.is_file():   # 路径来自索引，仍校验不出知识库
            text = p.read_text(encoding="utf-8", errors="replace")[:MAX_SPOT_CHARS]
    events = [dict(e) for e in store.db.execute(
        "SELECT ts, kind, grade, level_evidence, source FROM mastery_events WHERE spot_id = ? ORDER BY ts DESC LIMIT 20",
        (r["id"],))]
    return {"id": r["id"], "title": r["title"], "path": r["path"], "level": r["level"] or 0,
            "retention": round(retention(r["half_life_days"] or 1.0, r["last_review"], clock.time()), 3),
            "due": r["due"], "text": text, "events": events}


def graph(store) -> dict:
    """节点是知识点；边有两种：wikilink（只表示“相关”）和确认过的先修（D66，curated / active）。"""
    nodes = [{"id": r["id"], "title": r["title"], "level": r["level"] or 0}
             for r in store.db.execute("SELECT id, title, level FROM spots WHERE path IS NOT NULL")]
    ids = {n["id"] for n in nodes}
    edges, seen = [], set()
    for r in store.db.execute("SELECT src_id, dst_id FROM links WHERE dst_id IS NOT NULL"):
        key = ("related", r["src_id"], r["dst_id"])
        if r["src_id"] in ids and r["dst_id"] in ids and r["src_id"] != r["dst_id"] and key not in seen:
            seen.add(key)
            edges.append({"from": r["src_id"], "to": r["dst_id"], "type": "related"})
    try:
        rows = store.db.execute("SELECT src_id, dst_id FROM prereqs WHERE source = 'curated' AND status = 'active'"
                                " AND dst_id IS NOT NULL").fetchall()
    except Exception:
        rows = []
    for r in rows:
        if r["src_id"] in ids and r["dst_id"] in ids:
            edges.append({"from": r["dst_id"], "to": r["src_id"], "type": "requires"})   # 先修 → 后学
    return {"nodes": nodes, "edges": edges}
