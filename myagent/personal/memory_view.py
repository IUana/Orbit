"""桌面端“记忆”页（D74 ④）：只读拼数据，按钮的执行在 gateway.memory_request（等同用户亲手敲 /memory）。

五栏：
- rules（规则，D89）：怎么做、场合、原话、记下以后又犯了几次；说过两次等你拿主意的、待搬的旧纠正也在这里；
- me（关于我）：核心块原文、待确认的 /dream 提案、归纳（= 它对你的推断，带依据）、否认过的推断；
- facts（事实）：带核对过的原话（D74 ⑤）、来自哪次对话；
- decisions（决定）：结论、理由、前提（都是原话）；
- episodes（经历）：事件层。
每条都给“最近被哪次对话参考”：从召回日志（recalls，D74 ⑦ 起带会话和轮次）倒着找。
轨道图（graph，D78）：同一批记忆按四层画成四条环带（D80），连线只用库里真实记着的依据，不推测。
默认两边都列出来，页面上可以按学习 / 生活 / 通用筛；改分类在这里改，下一句话的召回就按新的算（D79）。
"""
import json
from collections import Counter

from ..session import OUTSIDE
from . import rule_tidy, rule_watch, rules
from .history import NAME_RE
from .memory import decisions as dec
from .memory.core import SIDE_BLOCKS
from .memory.denials import list_denials
from .memory.dream import get_pending_dream
from .memory.scope import GLOBAL, LABEL, SPACES
from .origins import GONE

TABS = {"me": "关于我", "rules": "规则", "facts": "事实", "decisions": "决定", "episodes": "经历"}
KIND_OF = {"me": "reflection", "facts": "fact", "episodes": "episode"}
PAGE = 40
NOTES = {"guess": "这条记忆没记是哪几句，标亮的是按词找的，不一定准。", "whole": "这条是从标亮的这一小段整理出来的，没记具体是哪一句。"}
MISSING = {"none": "这条是早期的记忆，没记出自哪段对话。", "lost": "它出自的那段对话，日志已经不在了。", "edited": "这一版是你亲手改的，没有对应的对话。"}
RECALL_SCAN = 5000          # 只看最近这么多条召回日志，个人规模够用
BLOCK_LABELS = {"user_profile": "画像", "study_profile": "学习画像", "life_profile": "生活画像", "current_focus": "当前关注",
                "proactive_prefs": "主动消息偏好"}


def recall_index(store) -> dict[int, dict]:
    """记忆 id → {last: 最近一次被参考的 {ts, session, turn, via}, count: 被参考次数}。"""
    out: dict[int, dict] = {}
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(recalls)")}
    extra = ", session, turn, via" if "session" in cols else ""
    for r in store.db.execute(f"SELECT ts, results{extra} FROM recalls ORDER BY ts DESC, id DESC LIMIT ?", (RECALL_SCAN,)):
        try:
            hits = json.loads(r["results"] or "[]")
        except ValueError:
            continue
        for h in hits:
            mid = h.get("id")
            if not isinstance(mid, int):
                continue
            slot = out.setdefault(mid, {"count": 0, "last": None})
            slot["count"] += 1
            if slot["last"] is None:
                session = r["session"] if extra else None
                slot["last"] = {"ts": r["ts"], "session": session if session and NAME_RE.match(session) else None,
                                "turn": r["turn"] if extra else None, "via": (r["via"] if extra else None) or "recall"}
    return out


def refs_by_turn(store, session: str) -> dict[int, dict]:
    """这个会话里每一轮参考了几条（不重复的）记忆：自动召回 + 模型自己 memory_search 查到的。
    返回 {turn: {count, study, life, global}}（D79：看得到两边各出了多少），分类取记忆库里的现状。"""
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(recalls)")}
    if "session" not in cols or not session:
        return {}
    ids: dict[int, dict] = {}
    for r in store.db.execute("SELECT turn, results FROM recalls WHERE session = ? AND turn IS NOT NULL", (session,)):
        try:
            hits = json.loads(r["results"] or "[]")
        except ValueError:
            continue
        ids.setdefault(r["turn"], {}).update({h["id"]: h.get("space") for h in hits if isinstance(h.get("id"), int)})
    now = {r["id"]: r["space"] for r in store.db.execute("SELECT id, space FROM memories")} if ids else {}
    out = {}
    for t, seen in ids.items():
        if seen:
            by = Counter(now.get(i) or old or SPACES[0] for i, old in seen.items())
            out[t] = {"count": len(seen), **{s: by[s] for s in (*SPACES, GLOBAL) if by[s]}}
    return out


def turn_refs(store, session: str, turn: int) -> list[dict]:
    """某一轮参考了哪些记忆。文本取记忆库里的现状（不用召回日志里的快照）：改写过的标出来，
    被忘掉的只留一句“已忘掉”，停用的照样列出但标明。"""
    seen: dict[int, dict] = {}
    for r in store.db.execute("SELECT results, via FROM recalls WHERE session = ? AND turn = ? ORDER BY id",
                              (session, int(turn))):
        for h in json.loads(r["results"] or "[]"):
            mid = h.get("id")
            if not isinstance(mid, int):
                continue
            slot = seen.setdefault(mid, {"via": set()})
            slot["via"].add(r["via"] or "recall")
    idx, older = recall_index(store), earlier(store)
    out = []
    for mid, slot in seen.items():
        m = store.get(mid)
        via = sorted(slot["via"])
        if m is None or m["text"] == "[已遗忘]":
            out.append({"id": mid, "state": "forgotten", "text": None, "via": via})
            continue
        state = "active" if m["valid_to"] is None else ("superseded" if m["superseded_by"] else "disabled")
        out.append({**memory_item(store, m, idx, older), "state": state, "via": via, "superseded_by": m["superseded_by"]})
    return out


def _space(space) -> dict:
    s = space or "study"
    return {"space": s, "space_label": LABEL.get(s, s)}


def earlier(store) -> dict[int, int]:
    """记忆编号 → 它之前还有几版（彻底删除的不算）。没改过的不在里面。"""
    before: dict[int, list[int]] = {}
    for r in store.db.execute("SELECT id, superseded_by FROM memories WHERE superseded_by IS NOT NULL AND text != ?", (GONE,)):
        before.setdefault(r["superseded_by"], []).append(r["id"])

    def count(i):
        return sum(1 + count(j) for j in before.get(i, ()))
    return {i: count(i) for i in before}


def origin(talks, mid: int, current: str | None) -> dict:
    """一条记忆出自哪段对话的第几句（D101）：桌面端跳过去标亮；改过的，每一版都列出来，各自能跳。"""
    m = talks.memory.store.get(mid)
    if m is None or m["text"] == GONE:
        raise ValueError("这条记忆已经不在了。")
    if m["kind"] == "reflection":
        raise ValueError("归纳没有对应的对话，看它依据的那几条。")
    spot, versions = talks.origins.locate(m), talks.origins.versions(m)
    rows = []
    for v in versions if len(versions) > 1 else []:
        said, at = talks.said_then(v)
        src = v["source"]
        rows.append({"id": v["id"], "text": v["text"], "ts": v["valid_from"], "said": said, "can_open": bool(at), "now": v["valid_to"] is None,
                     "how": "退回到以前的一版" if src.get("back") else {"memory_edit": "你亲手改的", "memory_fix": "照原话改正的"}.get(src.get("via"), "")})
    return {"id": mid, "session": None if spot.session == current else spot.session, "at": spot.at, "note": NOTES.get(spot.how, ""),
            "missing": MISSING.get(spot.how) or ("" if spot.at else MISSING["none"]), "versions": rows}


def memory_item(store, m: dict, idx: dict, older: dict | None = None) -> dict:
    src = m.get("source") or {}
    session = src.get("session")
    out = {"id": m["id"], "kind": m["kind"], "text": m["text"], "importance": m["importance"],
           "created_at": m["created_at"], "valid_from": m["valid_from"], **_space(m.get("space")),
           "disabled": m["valid_to"] is not None, "quote": src.get("quote"),
           "session": session if session and NAME_RE.match(session) else None,
           "origin": src.get("origin"), "edited": src.get("via") == "memory_edit", "fixed": src.get("via") == "memory_fix",
           "changed": (older or {}).get(m["id"], 0), "until": src.get("until"),
           "outside": OUTSIDE if src.get("tainted") else None,
           "used": idx.get(m["id"], {"count": 0, "last": None})}
    if m["kind"] == "reflection":
        ev = []
        for eid in (m.get("evidence") or [])[:5]:
            e = store.get(eid)
            if e and e["text"] != "[已遗忘]":
                ev.append({"id": e["id"], "kind": e["kind"], "text": e["text"][:200]})
        out["evidence"] = ev
    return out


def _matches(q: str, *texts) -> bool:
    return not q or any(q in str(t or "").lower() for t in texts)


def _memories(store, kind: str, *, space, q, show) -> list[dict]:
    """show=active 只看生效的；disabled 只看被停用 / 删除的（能恢复的那些：没被新版本取代、没被彻底遗忘）。"""
    rows = store.select((kind,), include_expired=(show == "disabled"), spaces=[space] if space else None)
    if show == "disabled":
        rows = [m for m in rows if m["valid_to"] is not None and not m["superseded_by"] and m["text"] != "[已遗忘]"]
    return [m for m in rows if _matches(q, m["text"], (m.get("source") or {}).get("quote"))]


def _decision_item(d: dict, tz_fmt=None) -> dict:
    return {"id": d["id"], "conclusion": d["conclusion"], "status": d["status"],
            "status_label": {"active": "生效", "review": "待重新评估", "superseded": "已被取代", "retracted": "已撤回"}[d["status"]],
            "reasons": d["reasons"], "premises": d["premises"], "quote": d["source"].get("conclusion_quote"),
            "goal_id": d.get("goal_id"), "review_at": d.get("review_at"), "created_at": d["created_at"],
            "superseded_by": d.get("superseded_by"), **_space(d.get("space"))}


def _rule_items(store, *, q, show) -> list[dict]:
    n = rule_watch.counts(store)
    rows = rules.current(store) if show == "active" else [r for r in rules.every(store) if r["valid_to"] is not None]
    return [{"id": r["id"], "text": r["text"], "occasion": r["occasion"], "occasion_label": rules.label(r["occasion"]), "words": r["words"],
             "source": rules.heard(r), "session": r["session"] if NAME_RE.match(r["session"] or "") else None, "created_at": r["created_at"],
             "disabled": r["valid_to"] is not None, "replaced_by": r["superseded_by"], "broken": n.get(r["id"]),
             "tally": rule_watch.tally(r, n.get(r["id"])), "by_code": bool(r["words"] or rule_watch.checks(r["text"])),
             "moves": {k: rules.label(k) for k in rules.fits_in(r)}}
            for r in rows if _matches(q, r["text"], r["quote"], *r["words"])]


def overview(store, *, tab: str = "facts", space: str | None = None, q: str = "", show: str = "active",
             offset: int = 0, limit: int = PAGE) -> dict:
    if tab not in TABS:
        raise ValueError(f"不认识的栏目：{tab}")
    if space and space not in LABEL:
        raise ValueError(f"不认识的空间：{space}")
    show = "disabled" if show == "disabled" else "active"
    q = (q or "").strip().lower()
    counts = {t: len(store.select((k,))) for t, k in KIND_OF.items()}
    counts["decisions"], counts["rules"] = len(dec.list_decisions(store)), len(rules.current(store))
    out = {"tab": tab, "tabs": TABS, "counts": counts, "space": space, "q": q, "show": show,
           "spaces": {k: v for k, v in LABEL.items()}}
    if tab == "decisions":
        statuses = dec.CURRENT if show == "active" else ("superseded", "retracted")
        rows = [d for d in dec.list_decisions(store, spaces=[space] if space else None, statuses=statuses)
                if _matches(q, d["conclusion"], *[r.get("text") for r in d["reasons"]],
                            *[p.get("text") for p in d["premises"]])]
        items = [_decision_item(d) for d in rows]
    elif tab == "rules":
        items = _rule_items(store, q=q, show=show)
        out["tidy"] = rule_tidy.view(store)
        out["asks"] = [{"id": h["id"], "text": h["text"], "occasion": rules.label(h["occasion"]), "quotes": [s["quote"] for s in h["seen"][-3:]]}
                       for h in rule_watch.waiting(store, store.clock)]
    else:
        idx, older = recall_index(store), earlier(store)
        items = [memory_item(store, m, idx, older) for m in _memories(store, KIND_OF[tab], space=space, q=q, show=show)]
    offset = max(0, int(offset or 0))
    out.update(total=len(items), offset=offset, more=offset + limit < len(items), items=items[offset:offset + limit])
    if tab == "me":
        out["blocks"] = [{"label": b["label"], "name": BLOCK_LABELS.get(b["label"], b["label"]),
                          "lines": [x for x in (b["value"] or "").splitlines() if x.strip()]}
                         for b in store.blocks() if b["label"] in BLOCK_LABELS]
        prop = get_pending_dream(store)
        out["dream"] = {"id": prop["id"], "date": prop.get("date"), "ops": [
            {"n": i, "op": op["op"], "block": BLOCK_LABELS.get(op["block"], op["block"]), "text": op.get("text"),
             "old_text": op.get("old_text"), "reason": op.get("reason")} for i, op in enumerate(prop["ops"], 1)],
            "left_out": [{**x, "block": BLOCK_LABELS.get(x["block"], x["block"])} for x in prop.get("left_out") or []]} if prop else None
        out["denials"] = [{"memory_id": d["memory_id"], "text": d["text"], "created_at": d["created_at"], "hits": d["hits"]}
                          for d in list_denials(store)]
    return out


# ---------------- 轨道图（D78） ----------------
# 从里到外四条环带：越靠里越精炼，越靠外越接近原始经历
LAYERS = (("core", "核心画像"), ("reflection", "归纳"), ("fact", "事实"), ("episode", "经历"))
GRAPH_TEXT = 160


def _core_nodes(store) -> list[dict]:
    return [{"id": f"core:{b['label']}:{i}", "layer": "core", "text": ln.strip()[:GRAPH_TEXT],
             "space": {v: k for k, v in SIDE_BLOCKS.items()}.get(b["label"], GLOBAL),
             "group": BLOCK_LABELS[b["label"]], "ts": b["updated_at"], "used": None}
            for b in store.blocks() if b["label"] in BLOCK_LABELS
            for i, ln in enumerate((b["value"] or "").splitlines()) if ln.strip()]


def _core_links(store, nodes: list[dict], resolve) -> list[tuple]:
    """核心画像只有经 /dream 采纳的行记着依据：提案留在 kv 里，按文字对上现在还在的那一行。手写和对话里改的没有依据，不连。"""
    out = []
    for r in store.db.execute("SELECT value FROM kv WHERE key LIKE 'dream_proposal:%'"):
        try:
            prop = json.loads(r["value"])
        except (TypeError, ValueError):
            continue
        if not isinstance(prop, dict) or prop.get("status") != "applied":
            continue
        for op in prop.get("ops") or []:
            text = (op.get("text") or "").strip()[:80]
            node = next((n for n in nodes if text and text in n["text"]), None)
            if node:
                out += [(node["id"], f"m:{t}") for t in map(resolve, op.get("evidence") or []) if t is not None]
    return out


def graph(store) -> dict:
    """四层记忆的全部生效条目和它们之间的依据。

    links：a 由 b 得来（核心画像 ← 记忆、归纳 ← 事实 / 经历 / 更早的归纳）。依据后来改写过，就连到现在生效的新版本；
    停用或忘掉的不画。同一次对话产生的事实和经历用 session 编号表示（只给序号，不给文件名），前端悬停时一起亮。"""
    idx = recall_index(store)
    rows = store.select()
    alive = {m["id"] for m in rows}
    newer = {r["id"]: r["superseded_by"] for r in store.db.execute(
        "SELECT id, superseded_by FROM memories WHERE superseded_by IS NOT NULL")}

    def resolve(mid):
        seen = set()
        while isinstance(mid, int) and mid not in alive and mid in newer and mid not in seen:
            seen.add(mid)
            mid = newer[mid]
        return mid if mid in alive else None

    nodes, links, sessions = _core_nodes(store), [], {}
    for m in rows:
        src = m.get("source") or {}
        session = src.get("session")
        talk = sessions.setdefault(session, len(sessions)) if session and m["kind"] != "reflection" else None
        nodes.append({"id": f"m:{m['id']}", "mid": m["id"], "layer": m["kind"], "text": m["text"][:GRAPH_TEXT],
                      "space": m.get("space") or SPACES[0], "ts": m["valid_from"], "importance": m["importance"],
                      "used": idx.get(m["id"], {"count": 0})["count"], "talk": talk})
        if m["kind"] == "reflection":
            links += [(f"m:{m['id']}", f"m:{t}") for t in map(resolve, m.get("evidence") or []) if t is not None and t != m["id"]]
    links += _core_links(store, nodes, resolve)
    counts = {k: 0 for k, _ in LAYERS}
    for n in nodes:
        counts[n["layer"]] += 1
    return {"layers": [{"id": k, "name": name, "count": counts[k]} for k, name in LAYERS],
            "spaces": {s: LABEL[s] for s in (*SPACES, GLOBAL)},
            "nodes": nodes, "links": [list(x) for x in dict.fromkeys(links)]}
