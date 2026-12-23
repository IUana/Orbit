"""先修边（D66）：spot 之间“学 A 之前要先会 B”的关系，和只表示“相关”的 wikilink 分开。

为什么放 frontmatter：Vault 是 spot 的真源（D22），先修写成 `requires: ["[[B]]"]`，用户在 Obsidian 里看得到、改得了；
scan_vault 每次从 frontmatter 全量重建 curated 边。模型推断的边置信度低（Inno RFC：不能单独拦住用户），
只以 model_inferred / proposed 存在库里，用户确认学习路径后才写进 agent 拥有的 spot（不变量 8）。

达标判定、拓扑排序、环检测都是确定性代码；这里不调模型。
"""
import logging
import re
from pathlib import Path

from .index import parse_frontmatter, render_frontmatter, safe_write_vault_file
from .mastery import TARGET_R, retention
from .misconceptions import BLOCKING, list_for_spot

log = logging.getLogger("myagent.vault.prereqs")

PASS_LEVEL = 2                   # 步骤达标：能用自己的话解释
MAX_DEPTH, MAX_PER_LAYER = 2, 3  # 最小先修包络：往上最多 2 层、每层最多 3 个
_LINK = re.compile(r"^\[\[(.+?)\]\]$")


def norm(title: str) -> str:
    return " ".join(str(title or "").split()).lower()


def parse_requires(meta: dict) -> list[str]:
    """frontmatter 的 requires 可以写成 ["[[B]]", "C"] 或多行列表；返回去重后的标题。"""
    raw = meta.get("requires")
    if isinstance(raw, str):
        raw = [raw] if raw.strip() else []
    out: list[str] = []
    for item in raw or []:
        s = str(item).strip()
        m = _LINK.match(s)
        if m:
            s = m.group(1)
        s = s.split("|", 1)[0].split("#", 1)[0].strip()
        if s and s not in out:
            out.append(s)
    return out


def rebuild_curated(store, clock, edges: list[tuple[str, str]], alias_to_id: dict[str, str]) -> int:
    """scan_vault 调用：按 frontmatter 全量重建 curated 边；顺带把推断边的悬空目标重新解析一遍。"""
    now = clock.time()
    with store.db:
        store.db.execute("DELETE FROM prereqs WHERE source = 'curated'")
        for src, title in edges:
            dst = alias_to_id.get(norm(title))
            if dst == src:
                continue
            store.db.execute("INSERT INTO prereqs(src_id, dst_id, dst_title, source, status, created_at)"
                             " VALUES (?, ?, ?, 'curated', 'active', ?)", (src, dst, title, now))
        for r in store.db.execute("SELECT rowid, dst_title FROM prereqs WHERE source = 'model_inferred' AND dst_id IS NULL"):
            dst = alias_to_id.get(norm(r["dst_title"]))
            if dst:
                store.db.execute("UPDATE prereqs SET dst_id = ? WHERE rowid = ?", (dst, r["rowid"]))
        # 已经写进 frontmatter 的推断边就是 curated 了，推断那条不再留
        store.db.execute("DELETE FROM prereqs WHERE source = 'model_inferred' AND EXISTS ("
                         "SELECT 1 FROM prereqs c WHERE c.source = 'curated' AND c.src_id = prereqs.src_id"
                         " AND c.dst_id = prereqs.dst_id)")
    cyc = cycle_edges(store)
    if cyc:
        log.warning("先修边里有环，这些边不参与排序：%s", "；".join(f"{a}→{b}" for a, b in sorted(cyc)))
    return len(edges)


def add_inferred(store, clock, src_id: str, dst_id: str | None, dst_title: str) -> None:
    """记一条模型推断的边（proposed）。已有同向的 curated 或推断边就不重复记。"""
    if dst_id == src_id:
        return
    exists = store.db.execute(
        "SELECT 1 FROM prereqs WHERE src_id = ? AND (dst_id = ? OR (dst_id IS NULL AND lower(dst_title) = lower(?)))"
        " AND status != 'rejected'", (src_id, dst_id, dst_title)).fetchone()
    if exists:
        return
    with store.db:
        store.db.execute("INSERT INTO prereqs(src_id, dst_id, dst_title, source, status, created_at)"
                         " VALUES (?, ?, ?, 'model_inferred', 'proposed', ?)", (src_id, dst_id, dst_title, clock.time()))


def curated_edges(store) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in store.db.execute(
        "SELECT src_id, dst_id FROM prereqs WHERE source = 'curated' AND status = 'active' AND dst_id IS NOT NULL")]


def requires_of(store, spot_id: str) -> list[str]:
    """spot 的 curated 先修（只有确认过的边参与提示和测验选题）。"""
    return [r[0] for r in store.db.execute(
        "SELECT dst_id FROM prereqs WHERE src_id = ? AND source = 'curated' AND status = 'active'"
        " AND dst_id IS NOT NULL", (spot_id,))]


def cycle_edges(store, edges: list[tuple[str, str]] | None = None) -> set[tuple[str, str]]:
    """返回落在环上的边（Tarjan 强连通分量：同一个分量内部的边都在环上）。"""
    edges = curated_edges(store) if edges is None else edges
    graph: dict[str, list[str]] = {}
    for a, b in edges:
        graph.setdefault(a, []).append(b)
        graph.setdefault(b, [])
    index, low, stack, on, comp, counter = {}, {}, [], set(), {}, [0]

    def strong(v):
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        for w in graph[v]:
            if w not in index:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            while True:
                w = stack.pop()
                on.discard(w)
                comp[w] = v
                if w == v:
                    break

    for v in list(graph):
        if v not in index:
            strong(v)
    return {(a, b) for a, b in edges if comp[a] == comp[b]}


def spot_state(store, clock, spot_id: str) -> dict | None:
    row = store.db.execute("SELECT * FROM spots WHERE id = ?", (spot_id,)).fetchone()
    if row is None:
        return None
    sp = dict(row)
    sp["R"] = retention(sp["half_life_days"], sp["last_review"], clock.time())
    sp["blocking"] = list_for_spot(store, spot_id, BLOCKING)
    sp["ok"] = int(sp["level"] or 0) >= PASS_LEVEL and sp["R"] > TARGET_R and not sp["blocking"]
    return sp


def unmet_prereqs(store, clock, spot_id: str, *, limit: int = 2) -> list[dict]:
    """召回块用（D66 ⑥）：curated 先修里还没达标的，掌握度低的在前。"""
    out = [s for s in (spot_state(store, clock, d) for d in requires_of(store, spot_id)) if s and not s["ok"]]
    out.sort(key=lambda s: (int(s["level"] or 0), s["R"]))
    return out[:limit]


def closure(store, target_id: str, edges: list[tuple[str, str]] | None = None) -> list[str]:
    """目标往上的最小先修包络：最多 MAX_DEPTH 层、每层每个节点最多 MAX_PER_LAYER 个先修。不含目标本身。"""
    edges = curated_edges(store) if edges is None else edges
    req: dict[str, list[str]] = {}
    for a, b in edges:
        req.setdefault(a, []).append(b)
    seen, layer = {target_id}, [target_id]
    out: list[str] = []
    for _ in range(MAX_DEPTH):
        nxt = []
        for node in layer:
            for d in req.get(node, [])[:MAX_PER_LAYER]:
                if d not in seen:
                    seen.add(d)
                    nxt.append(d)
                    out.append(d)
        layer = nxt
    return out


def order_steps(store, clock, nodes: list[str], edges: list[tuple[str, str]]) -> list[dict]:
    """拓扑排序（先修在前；同一批里掌握度低的在前）。环上的边不参与排序，被环卡住的节点排在最后。"""
    nodes = list(dict.fromkeys(nodes))
    inside = set(nodes)
    cyc = cycle_edges(store, edges)
    deps: dict[str, set[str]] = {n: set() for n in nodes}
    for a, b in edges:
        if a in inside and b in inside and (a, b) not in cyc and a != b:
            deps[a].add(b)
    states = {n: spot_state(store, clock, n) for n in nodes}
    states = {n: s for n, s in states.items() if s}
    deps = {n: {d for d in ds if d in states} for n, ds in deps.items() if n in states}
    out: list[dict] = []
    done: set[str] = set()
    while deps:
        ready = [n for n, ds in deps.items() if ds <= done]
        if not ready:      # 理论上不会发生（环边已剔除），兜底按原顺序放完
            ready = list(deps)
        ready.sort(key=lambda n: (int(states[n]["level"] or 0), states[n]["R"]))
        for n in ready:
            out.append(states[n])
            done.add(n)
            deps.pop(n)
    return out


def order_by_teaching(nodes: list[str], edges: list[tuple[str, str]]) -> list[str]:
    """D77 ⑤：保持给定的学习顺序，只把被依赖的往前提（环上的边不算）。nodes 可以是还没建行的步骤。"""
    inside = set(nodes)
    inner = [(a, b) for a, b in edges if a in inside and b in inside and a != b]
    cyc = cycle_edges(None, inner)
    deps: dict[str, list[str]] = {n: [] for n in nodes}
    for a, b in inner:
        if (a, b) not in cyc:
            deps[a].append(b)
    out: list[str] = []

    def visit(n: str):
        if n in out:
            return
        for d in sorted(deps[n], key=nodes.index):
            visit(d)
        out.append(n)
    for n in nodes:
        visit(n)
    return out


def write_requires(vault_root: Path, store, clock, spot_id: str, titles: list[str]) -> dict:
    """把先修合并进 spot 的 frontmatter。用户改过的 spot 写不进去（safe_write_vault_file 返回 owner_human）。"""
    row = store.db.execute("SELECT title, path FROM spots WHERE id = ?", (spot_id,)).fetchone()
    if row is None or not row["path"]:
        return {"written": False, "reason": "no_spot"}
    target = Path(vault_root) / row["path"]
    if not target.is_file():
        return {"written": False, "reason": "missing_file"}
    text = target.read_text(encoding="utf-8", errors="replace")
    meta, body = parse_frontmatter(text)
    cur = parse_requires(meta)
    merged = cur + [t for t in titles if norm(t) not in {norm(c) for c in cur}]
    if merged == cur:
        return {"written": False, "reason": "unchanged"}
    meta["requires"] = [f"[[{t}]]" for t in merged]
    return safe_write_vault_file(vault_root, store, row["path"], render_frontmatter(meta, body),
                                 note_id=spot_id, kind="spot", title=row["title"], clock=clock)


def index_requires(store, clock, spot_id: str, titles: list[str]) -> None:
    """刚写入的 spot 不必等夜间 scan_vault：把它 frontmatter 里的先修立即登记成 curated 边。"""
    lookup = {norm(r["title"]): r["id"] for r in store.db.execute("SELECT id, title FROM spots")}
    now = clock.time()
    with store.db:
        for t in titles:
            dst = lookup.get(norm(t))
            if dst == spot_id:
                continue
            exists = store.db.execute("SELECT 1 FROM prereqs WHERE src_id = ? AND source = 'curated'"
                                      " AND lower(dst_title) = lower(?)", (spot_id, t)).fetchone()
            if not exists:
                store.db.execute("INSERT INTO prereqs(src_id, dst_id, dst_title, source, status, created_at)"
                                 " VALUES (?, ?, ?, 'curated', 'active', ?)", (spot_id, dst, t, now))
            store.db.execute("DELETE FROM prereqs WHERE src_id = ? AND source = 'model_inferred' AND dst_id = ?",
                             (spot_id, dst))
