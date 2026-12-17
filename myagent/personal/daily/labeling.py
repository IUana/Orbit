"""论文标注（D74 A3）：给“推荐修复到底有没有用”攒干净的证据。

为什么要单独标：早报按钮的反馈只落在线上排序选出来的那几篇上，天然偏向当时的排序；D63 之后每 3 天才有一个探索位。
这里从顶会池里一组抽 20 篇（只抽有摘要、没推过的）：
- 一半纯随机（先抽，这一半是候选集的无偏样本，报告里单独算一次）；
- 一半轮流取五种排序（keyword / 旧累加 lexical / 新 lexical / hybrid / vector）各自的前列，正例来得快，
  又不偏向任何一种排序（TREC 式 pooling）。
来源记在 paper_labels.origin，界面不显示、组内顺序打乱，免得用户被暗示。

标注**只进评测，不进画像**：排序代码永远不读这两张表；评测时这些论文后来如果被推送、点过按钮，那些按钮也从画像里剔掉。
有科研目标时可以顺手标“该打扰我 / 放周报 / 无关”，`goal_cases` 把它们拼成 G2 评测集的格式。
"""
import logging
import random

log = logging.getLogger("myagent.personal.labeling")

INTEREST = {"yes": "想读", "no": "不想读", "skip": "跳过"}
GOAL_LABELS = {"alert": "该打扰我", "digest": "放周报", "unrelated": "无关"}
POOL_MODES = ("keyword", "lexical_sum", "lexical", "hybrid", "vector")
MODE_LABELS = {"keyword": "只按关键词", "lexical_sum": "旧累加公式", "lexical": "新取平均公式",
               "hybrid": "新混合排序（线上）", "vector": "只用向量"}
EMBED_MODES = {"hybrid", "vector"}
BATCH_SIZE = 20
THRESHOLD = 40          # 正、负各 ≥ 40 条才下结论
BATCH_KEY = "label_batch"
NEGATIVE = {"not_interested", "useless"}


# ---------------- 候选与排序 ----------------
def candidates(store) -> list[dict]:
    """有摘要、没推过、没标过的论文。推过的不要：它们有按钮反馈，进了画像，拿来评测会泄漏。"""
    labeled = {r["key"] for r in store.db.execute("SELECT key FROM paper_labels")}
    return [dict(r) for r in store.db.execute(
        "SELECT * FROM venue_papers WHERE pushed_day IS NULL AND abstract IS NOT NULL AND abstract != '' ORDER BY key")
        if r["key"] not in labeled]


def _items(papers: list[dict]) -> list[dict]:
    """和 VenuePool.select_today 给排序的形状一样。"""
    return [{"id": None, "key": p["key"], "title": p["title"], "body": p["abstract"] or "", "quarantined_json": {},
             "extra": {}, "published": p.get("first_seen")} for p in papers]


def profile_feedback(store, exclude_keys=()) -> list[dict]:
    """和线上选篇同一份画像反馈：最近 200 条，去掉 arXiv 时期的负反馈。
    exclude_keys 里的论文后来如果被推送过、点过按钮，那些按钮不进画像（评测防泄漏）。"""
    excluded = set()
    if exclude_keys:
        keys = set(exclude_keys)
        excluded = {r["item_id"] for r in store.db.execute("SELECT key, item_id FROM venue_papers WHERE item_id IS NOT NULL")
                    if r["key"] in keys}
    return [f for f in store.list_feedback(limit=200)
            if not (f.get("source") == "arxiv" and f.get("action") in NEGATIVE) and f.get("item_id") not in excluded]


def available_modes(embedder) -> list[str]:
    return [m for m in POOL_MODES if embedder is not None or m not in EMBED_MODES]


async def rank_keys(store, papers: list[dict], mode: str, *, keywords, embedder=None, feedback=None) -> list[str]:
    """按某种排序方式给论文排名，返回 key 列表。画像（current_focus、spots、偏好、来源权重）读当前的库。"""
    from .rank import _load_prefs_from_store, compute_interest_vector_scores, rank_papers_async
    items = _items(papers)
    fb = profile_feedback(store) if feedback is None else feedback
    if mode == "vector":
        if embedder is None:
            raise ValueError("vector 排序需要向量模型")
        block = store.block("current_focus")
        vs = await compute_interest_vector_scores(items, embedder=embedder, current_focus=block["value"] if block else "",
                                                  proactive_prefs=_load_prefs_from_store(store), feedback_rows=fb)
        return [items[k]["key"] for k in sorted(range(len(items)), key=lambda k: -vs[k])]
    if mode not in POOL_MODES:
        raise ValueError(f"不认识的排序方式：{mode}")
    ranked = await rank_papers_async(
        items, store=store, embedder=embedder if mode == "hybrid" else None, feedback_rows=fb,
        security_keywords=keywords, mode="lexical" if mode == "lexical_sum" else mode,
        feedback_agg="sum" if mode == "lexical_sum" else "mean")
    return [r["key"] for r in ranked]


# ---------------- 一组标注 ----------------
async def make_batch(store, clock, *, keywords, embedder=None, size: int = BATCH_SIZE, rng=None) -> dict:
    """抽一组新的待标论文，存进 kv（标到一半关掉页面，下次接着标）。"""
    cands = candidates(store)
    rng = rng or random.Random()
    picked: dict[str, str] = {}
    # 先抽随机的那一半：这样随机半集是整个候选集的无偏样本，不会因为前列已被 pooling 拿走而偏
    for p in rng.sample(cands, min(size - size // 2, len(cands))):
        picked[p["key"]] = "random"
    orders = {}
    for mode in available_modes(embedder):
        try:
            orders[mode] = await rank_keys(store, cands, mode, keywords=keywords, embedder=embedder)
        except Exception as e:          # 向量服务挂了就少一种排序，不让整组抽不出来
            log.warning("label pooling: %s ranking failed: %r", mode, e)
    idx = dict.fromkeys(orders, 0)
    while len(picked) < size and any(idx[m] < len(orders[m]) for m in orders):
        for mode, order in orders.items():
            if len(picked) >= size:
                break
            while idx[mode] < len(order) and order[idx[mode]] in picked:
                idx[mode] += 1
            if idx[mode] < len(order):
                picked[order[idx[mode]]] = f"pool:{mode}"
                idx[mode] += 1
    keys = list(picked)
    rng.shuffle(keys)                   # 打乱：看顺序猜不出哪篇是哪种排序推上来的
    batch = {"id": clock.now().strftime("%Y%m%d-%H%M%S"), "items": [{"key": k, "origin": picked[k]} for k in keys]}
    store.kv_set(BATCH_KEY, batch)
    return batch


def _labeled(store) -> set[str]:
    return {r["key"] for r in store.db.execute("SELECT key FROM paper_labels")}


def _paper(store, key: str) -> dict | None:
    r = store.db.execute("SELECT key, venue, year, track, title, url, abstract FROM venue_papers WHERE key = ?",
                         (key,)).fetchone()
    return dict(r) if r else None


def current(store) -> dict:
    """当前这一组标到哪了：下一篇（没有就是 None）、第几篇、一共几篇。"""
    batch = store.kv_get(BATCH_KEY) or {"id": None, "items": []}
    done = _labeled(store)
    items = [it for it in batch["items"] if _paper(store, it["key"])]
    nxt = next((it for it in items if it["key"] not in done), None)
    return {"batch": batch["id"], "done": sum(1 for it in items if it["key"] in done), "total": len(items),
            "item": _paper(store, nxt["key"]) if nxt else None}


def label(store, clock, key: str, interest: str, *, goal_id: str | None = None, goal_label: str | None = None) -> None:
    if interest not in INTEREST:
        raise ValueError(f"兴趣只能是 {' / '.join(INTEREST)}")
    batch = store.kv_get(BATCH_KEY) or {"id": None, "items": []}
    origin = next((it["origin"] for it in batch["items"] if it["key"] == key), None)
    if origin is None:
        raise ValueError("这篇不在当前这组里，刷新一下页面")
    now = clock.time()
    with store.db:
        store.db.execute("INSERT OR REPLACE INTO paper_labels(key, interest, origin, batch, ts) VALUES (?, ?, ?, ?, ?)",
                         (key, interest, origin, batch["id"], now))
        if goal_id and goal_label:
            if goal_label not in GOAL_LABELS:
                raise ValueError(f"目标相关度只能是 {' / '.join(GOAL_LABELS)}")
            from .. import goals
            g = goals.get_goal(store, goal_id)
            if g["constraints"].get("template") != "research":
                raise ValueError("只有科研跟踪目标能标相关度")
            store.db.execute("INSERT OR REPLACE INTO paper_goal_labels(key, goal_id, label, ts) VALUES (?, ?, ?, ?)",
                             (key, goal_id, goal_label, now))


def undo_last(store) -> str | None:
    """撤回当前这组里最后标的一篇（标错了能改）。返回被撤回的 key。"""
    batch = store.kv_get(BATCH_KEY) or {"id": None, "items": []}
    keys = {it["key"] for it in batch["items"]}
    rows = [r for r in store.db.execute("SELECT key FROM paper_labels WHERE batch = ? ORDER BY ts DESC", (batch["id"],))
            if r["key"] in keys]
    if not rows:
        return None
    key = rows[0]["key"]
    with store.db:
        store.db.execute("DELETE FROM paper_labels WHERE key = ?", (key,))
        store.db.execute("DELETE FROM paper_goal_labels WHERE key = ?", (key,))
    return key


def stats(store) -> dict:
    rows = [dict(r) for r in store.db.execute("SELECT interest, origin FROM paper_labels")]
    def count(interest, random_only=False):
        return sum(1 for r in rows if r["interest"] == interest and (not random_only or r["origin"] == "random"))
    goal_rows = store.db.execute("SELECT goal_id, COUNT(*) AS n FROM paper_goal_labels GROUP BY goal_id").fetchall()
    yes, no = count("yes"), count("no")
    return {"yes": yes, "no": no, "skip": count("skip"), "random_yes": count("yes", True), "random_no": count("no", True),
            "threshold": THRESHOLD, "ready": yes >= THRESHOLD and no >= THRESHOLD,
            "goals": {r["goal_id"]: r["n"] for r in goal_rows}}


def overview(store) -> dict:
    """标注页要的全部数据。科研目标列出来给“相关度”那一行选。"""
    from .. import goals
    research = [{"id": g["id"], "title": g["goal"]} for g in goals.live_goals(store, "research")]
    return {**current(store), "stats": stats(store), "goals": research,
            "interest": INTEREST, "goal_labels": GOAL_LABELS, "pool": len(candidates(store))}


# ---------------- 评测 ----------------
def auc(pos: list[int], neg: list[int]) -> float | None:
    """名次越小越靠前。正例排在负例前面的对数比例；0.5 = 随机。"""
    pairs = len(pos) * len(neg)
    return sum(p < n for p in pos for n in neg) / pairs if pairs else None


def _boot(pos, neg, rng, n) -> tuple[float, float] | None:
    if not pos or not neg:
        return None
    vals = sorted(auc([rng.choice(pos) for _ in pos], [rng.choice(neg) for _ in neg]) for _ in range(n))
    return vals[int(0.025 * n)], vals[int(0.975 * n) - 1]


async def evaluate(store, *, keywords, embedder=None, boot: int = 1000, seed: int = 0) -> dict:
    """在标注集上比五种排序：用当前画像（剔掉标注论文自己的按钮）给所有标过想读 / 不想读的论文排名，
    算 AUC 和 bootstrap 95% 区间（正负例各自有放回重抽）；随机半集单独再算一次。"""
    labs = {r["key"]: dict(r) for r in store.db.execute(
        "SELECT key, interest, origin FROM paper_labels WHERE interest IN ('yes', 'no')")}
    papers = [p for p in (_paper(store, k) for k in sorted(labs)) if p and p["abstract"]]
    fb = profile_feedback(store, exclude_keys=labs)
    rng = random.Random(seed)
    out = {"n_yes": sum(1 for p in papers if labs[p["key"]]["interest"] == "yes"),
           "n_no": sum(1 for p in papers if labs[p["key"]]["interest"] == "no"), "feedback": len(fb), "modes": {}}
    rand = [p for p in papers if labs[p["key"]]["origin"] == "random"]
    out["random_yes"] = sum(1 for p in rand if labs[p["key"]]["interest"] == "yes")
    out["random_no"] = len(rand) - out["random_yes"]
    out["ready"] = out["n_yes"] >= THRESHOLD and out["n_no"] >= THRESHOLD
    if not papers:
        return out
    for mode in available_modes(embedder):
        order = await rank_keys(store, papers, mode, keywords=keywords, embedder=embedder, feedback=fb)
        rank = {k: i for i, k in enumerate(order)}
        res = {}
        for name, subset in (("all", papers), ("random", rand)):
            pos = [rank[p["key"]] for p in subset if labs[p["key"]]["interest"] == "yes"]
            neg = [rank[p["key"]] for p in subset if labs[p["key"]]["interest"] == "no"]
            res[name] = {"auc": auc(pos, neg), "ci": _boot(pos, neg, rng, boot)}
        out["modes"][mode] = res
    return out


def report(res: dict) -> str:
    def cell(x):
        if x["auc"] is None:
            return "—"
        return f"{x['auc']:.2f}" + (f" [{x['ci'][0]:.2f}, {x['ci'][1]:.2f}]" if x["ci"] else "")
    modes = [m for m in POOL_MODES if m in res["modes"]]
    lines = ["# 论文推荐：标注集评测（D74 A3）", "",
             f"- 标注：想读 {res['n_yes']} / 不想读 {res['n_no']}（随机半集 {res['random_yes']} / {res['random_no']}）",
             f"- 画像用的按钮反馈：{res['feedback']} 条（已剔掉 arXiv 时期的负反馈和标注论文自己的按钮）",
             f"- 样本门槛：正、负各 ≥ {THRESHOLD}。" + ("已达到。" if res["ready"] else "**样本不足，下面的数字只报告、不下结论。**")]
    if modes:
        lines += ["", "| 排序方式 | AUC（全部，95% 区间） | AUC（只用随机半集） |", "|---|---|---|"]
        lines += [f"| {MODE_LABELS[m]}（`{m}`） | {cell(res['modes'][m]['all'])} | {cell(res['modes'][m]['random'])} |"
                  for m in modes]
        lines += ["", "读表注意：AUC = 随便拿一篇想读的和一篇不想读的，前者排得更靠前的概率，0.5 = 随机。",
                  "全部标注里有一半是各排序的前列（pooling），会让“前列里的负例”更多，五列一视同仁；随机半集是候选池的无偏样本，"
                  "两列结论一致才算数。区间重叠就不能说谁更好。current_focus / spots / 偏好用的是现在的版本。"]
    return "\n".join(lines)


def goal_cases(store, vault) -> list[dict]:
    """把目标相关度标注拼成 eval/goal_tracking 的用例格式（同 goal_papers_template.jsonl）。
    研究卡片和前提读现在的版本；目标被删了的跳过。"""
    from .. import goals
    from ..research import goal_premises, read_card
    out = []
    for r in store.db.execute("SELECT key, goal_id, label FROM paper_goal_labels ORDER BY ts"):
        p = _paper(store, r["key"])
        try:
            g = goals.get_goal(store, r["goal_id"])
        except Exception:
            continue
        if not p:
            continue
        card = read_card(vault, g)
        out.append({"id": f"{r['goal_id']}-{r['key']}", "card": {k: card.get(k, "") for k in
                                                                 ("problem", "hypothesis", "design", "abandoned")},
                    "premises": [{"text": x["text"], "conclusion": x["conclusion"]} for x in goal_premises(store, g)],
                    "alert_on": g["constraints"].get("alert_on") or ["overlap", "premise"],
                    "title": p["title"], "abstract": p["abstract"], "gold": r["label"]})
    return out
