"""学习路径（D66 ③–⑤）：“要学会 X，按什么顺序学”。

分工：模型只在目标没有确认过的先修时，列一次先修概念（≤2 层、每层 ≤3 个）；
概念映射到已有 spot、拓扑排序、达标判定、进度都由代码算，进度在读取时现算、不存状态。
预览确认只能由用户做（卡片或 /路径 confirm），确认后存成 tasks(kind='path')：
推断的边写进 agent 拥有的 spot 的 frontmatter（用户改过的只留提议），库里没有的概念进候选概念收件箱，仍要 /沉淀。
"""
import logging
import uuid
from pathlib import Path

from ...llm import parse_json
from ..tasks import create_task, get_task, list_tasks
from .index import parse_frontmatter
from .prereqs import (MAX_PER_LAYER, add_inferred, closure, curated_edges, index_requires, norm, order_steps,
                      requires_of, spot_state, write_requires)
from .spots import push_spot_candidates

log = logging.getLogger("myagent.vault.paths")

PATH_TTL_DAYS = 30          # 路径任务 30 天后在晚间问一次“继续 / 改期 / 关闭”（D41）

PATH_PROMPT = """你是学习路径规划助手。用户想学会 <goal>。请列出学会它之前需要先掌握的概念。
要求：
1. prerequisites 是 <goal> 的直接先修，最多 3 个；每个的 requires 是它自己的先修，最多 3 个（总共最多两层）。
2. 只列真正必需的先修，不要列“相关”但不必须的概念；概念名用简短的名词短语。
3. <existing> 是用户已经沉淀过的概念：意思相同的一律用里面的原名。
只输出 JSON：{"prerequisites": [{"name": "...", "requires": ["..."]}]}"""


def spot_lookup(store, vault_root: Path | None = None) -> dict[str, str]:
    """标题 / 文件名 / 别名（读 frontmatter）→ spot id。别名只有给了 vault_root 才读。"""
    out: dict[str, str] = {}
    for r in store.db.execute("SELECT id, title, path FROM spots"):
        out.setdefault(norm(r["title"]), r["id"])
        if r["path"]:
            out.setdefault(norm(Path(r["path"]).stem), r["id"])
            if vault_root:
                fp = Path(vault_root) / r["path"]
                if fp.is_file():
                    meta, _ = parse_frontmatter(fp.read_text(encoding="utf-8", errors="replace"))
                    for a in meta.get("aliases") or []:
                        out.setdefault(norm(a), r["id"])
    return out


def match_spot(store, text: str, lookup: dict[str, str]) -> str | None:
    """先精确匹配标题 / 别名，再退到“互相包含”（标题至少 2 个字，免得单字乱配）。"""
    key = norm(text)
    if not key:
        return None
    if key in lookup:
        return lookup[key]
    for name, sid in lookup.items():
        if len(name) >= 2 and (name in key or key in name):
            return sid
    return None


async def infer_prereqs(llm, store, goal: str) -> list[dict]:
    existing = "\n".join(f"- {r['title']}" for r in store.db.execute("SELECT title FROM spots ORDER BY title LIMIT 200"))
    raw = await llm.complete([{"role": "system", "content": PATH_PROMPT},
                              {"role": "user", "content": f"<goal>{goal[:200]}</goal>\n<existing>\n{existing or '（无）'}\n</existing>"}],
                             json_mode=True)
    out = []
    for p in (parse_json(raw).get("prerequisites") or [])[:MAX_PER_LAYER]:
        if not isinstance(p, dict) or not str(p.get("name") or "").strip():
            continue
        reqs = [str(x).strip()[:80] for x in (p.get("requires") or []) if str(x).strip()][:MAX_PER_LAYER]
        out.append({"name": str(p["name"]).strip()[:80], "requires": reqs})
    return out


async def plan_path(llm, store, clock, goal: str, *, vault_root: Path | None = None) -> dict:
    """生成路径预览（不落任务）。目标有 curated 先修就直接用，不调模型。"""
    goal = " ".join(str(goal or "").split())[:120]
    if not goal:
        raise ValueError("要说明想学什么，比如：/路径 RLHF")
    lookup = spot_lookup(store, vault_root)
    target = match_spot(store, goal, lookup)
    edges = curated_edges(store)
    inferred: list[tuple[str, str | None, str]] = []      # (src_id, dst_id, dst_title)
    missing: list[str] = []
    used_model = False
    if target and requires_of(store, target):
        nodes = [target] + closure(store, target, edges)
    else:
        used_model = True
        tree = await infer_prereqs(llm, store, goal)
        if target is None:
            missing.append(goal)
        nodes = [target] if target else []
        for p in tree:
            pid = match_spot(store, p["name"], lookup)
            if pid is None:
                missing.append(p["name"])
            else:
                nodes.append(pid)
                if target:
                    inferred.append((target, pid, p["name"]))
            for r in p["requires"]:
                rid = match_spot(store, r, lookup)
                if rid is None:
                    missing.append(r)
                    continue
                nodes.append(rid)
                if pid:
                    inferred.append((pid, rid, r))
        nodes += [d for n in list(nodes) for d in closure(store, n, edges)]
    all_edges = edges + [(a, b) for a, b, _ in inferred if b]
    steps = order_steps(store, clock, nodes, all_edges)
    for src, dst, title in inferred:
        add_inferred(store, clock, src, dst, title)
    pid = f"lpv-{uuid.uuid4().hex[:8]}"
    payload = {
        "preview_id": pid, "goal": goal, "target_id": target, "steps": [s["id"] for s in steps],
        "missing": list(dict.fromkeys(m for m in missing if m)),
        "inferred": [[a, b, t] for a, b, t in inferred if b], "used_model": used_model, "status": "pending",
    }
    store.kv_set(f"path_preview:{pid}", payload)
    markdown = render_preview(store, clock, payload, steps)
    card = {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"学习路径预览：{goal}"}},
        "elements": [
            {"tag": "markdown", "content": markdown},
            {"tag": "action", "actions": [
                {"tag": "button", "text": {"tag": "plain_text", "content": "确认路径"}, "type": "primary",
                 "value": {"kind": "path_preview", "preview_id": pid, "action": "accept"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "丢弃"}, "type": "default",
                 "value": {"kind": "path_preview", "preview_id": pid, "action": "discard"}},
            ]},
        ],
    }
    return {**payload, "markdown": markdown, "card": card}


def _owner(store, spot_id: str) -> str:
    row = store.db.execute("SELECT n.owner FROM spots s JOIN notes n ON n.path = s.path WHERE s.id = ?",
                           (spot_id,)).fetchone()
    return row["owner"] if row else "agent"


def _step_line(i: int, s: dict, note: str = "") -> str:
    mark = "✓ " if s["ok"] else ""
    extra = "，有未解决的误解" if s["blocking"] else ""
    return f"{i}. {mark}[[{s['title']}]]（level {s['level']}，R {s['R']:.2f}{extra}）{note}"


def render_preview(store, clock, payload: dict, steps: list[dict]) -> str:
    inferred_dst = {(a, b) for a, b, _ in payload["inferred"]}
    by_dst: dict[str, list[str]] = {}
    for a, b in inferred_dst:
        by_dst.setdefault(b, []).append(a)
    titles = {s["id"]: s["title"] for s in steps}
    lines = [f"**目标**：{payload['goal']}" + ("" if payload["target_id"] else "（还没沉淀成 Spot）")]
    if steps:
        lines.append("**顺序**（先修在前，✓ 是已达标：level ≥ 2、R > 0.7、没有未解决的误解）：")
        for i, s in enumerate(steps, 1):
            users = [titles.get(a, a) for a in by_dst.get(s["id"], [])]
            note = f" ← 推断为「{'、'.join(users)}」的先修" if users else ""
            lines.append(_step_line(i, s, note))
    else:
        lines.append("库里还没有相关的 Spot。")
    if payload["missing"]:
        lines.append("**尚未沉淀**：" + "、".join(payload["missing"])
                     + "（确认后放进候选概念收件箱，发 /沉淀 才会进复习）")
    human = sorted({titles.get(a, a) for a, _ in inferred_dst if _owner(store, a) == "human"})
    if human:
        lines.append("「" + "、".join(human) + "」是你改过的笔记：推断的先修只作提议，不写入文件。")
    if payload["used_model"] and payload["inferred"]:
        lines.append("标“推断”的先修由模型给出，确认路径时一并写进对应 Spot 的 frontmatter `requires`。")
    return "\n".join(lines)


def commit_path(vault_root: Path | None, store, clock, preview_id: str) -> dict:
    key = f"path_preview:{preview_id}"
    p = store.kv_get(key)
    if not p:
        raise ValueError(f"找不到学习路径预览 {preview_id}")
    if p.get("status") != "pending":
        return {"written": False, "reason": p.get("status")}
    now = clock.time()
    task = create_task(store, clock, kind="path", goal=p["goal"], space="study", steps=p["steps"],
                       constraints={"target_id": p["target_id"], "missing": p["missing"], "inferred": p["inferred"]},
                       status="active", expires_at=now + PATH_TTL_DAYS * 86400)
    written, proposed = 0, 0
    groups: dict[str, list[str]] = {}
    for a, b, t in p["inferred"]:
        row = store.db.execute("SELECT title FROM spots WHERE id = ?", (b,)).fetchone()
        groups.setdefault(a, []).append(row["title"] if row else t)
    for src, titles in groups.items():
        res = write_requires(vault_root, store, clock, src, titles) if vault_root else {"written": False}
        if res.get("written"):
            index_requires(store, clock, src, titles)
            written += len(titles)
        elif res.get("reason") != "unchanged":
            proposed += len(titles)
    cands = push_spot_candidates(store, p["missing"], limit=8) if p["missing"] else []
    p["status"] = "committed"
    p["task_id"] = task["id"]
    store.kv_set(key, p)
    return {"id": task["id"], "goal": p["goal"], "steps": len(p["steps"]), "written_edges": written,
            "proposed_edges": proposed, "candidates": [c for c in cands if c in p["missing"]]}


def discard_path(store, preview_id: str) -> bool:
    key = f"path_preview:{preview_id}"
    p = store.kv_get(key)
    if not p or p.get("status") != "pending":
        return False
    p["status"] = "discarded"
    store.kv_set(key, p)
    return True


def path_states(store, clock, task: dict) -> list[dict]:
    """路径进度在读取时现算（D66 ④）：每一步的掌握度、R 和误解都是当前值。已删除的 spot 跳过。"""
    return [s for s in (spot_state(store, clock, sid) for sid in task.get("steps") or []) if s]


def active_paths(store) -> list[dict]:
    return [t for t in list_tasks(store, statuses=("active",)) if t["kind"] == "path"]


def next_steps(store, clock) -> list[tuple[dict, dict]]:
    """每条进行中路径的第一个未达标步骤（给 D31 今日计划用）。"""
    out = []
    for t in active_paths(store):
        nxt = next((s for s in path_states(store, clock, t) if not s["ok"]), None)
        if nxt:
            out.append((t, nxt))
    return out


def find_path(store, text: str) -> dict | None:
    key = norm(text)
    if not key:
        return None
    for t in active_paths(store):
        g = norm(t["goal"])
        if key == g or (len(key) >= 2 and (key in g or g in key)) or key == norm(t["id"]):
            return t
    return None


def format_paths(store, clock, task_id: str = "") -> str:
    if task_id:
        t = get_task(store, task_id)
        if not t or t["kind"] != "path":
            raise ValueError(f"找不到学习路径 {task_id}")
        tasks = [t]
    else:
        tasks = active_paths(store)
    if not tasks:
        return "没有进行中的学习路径。发 /路径 <目标> 规划一条（比如：/路径 RLHF）。"
    out = []
    for t in tasks:
        states = path_states(store, clock, t)
        done = sum(1 for s in states if s["ok"])
        out.append(f"**{t['goal']}**（`{t['id']}`，{done}/{len(states)} 步达标）")
        out += [_step_line(i, s) for i, s in enumerate(states, 1)]
        missing = (t.get("constraints") or {}).get("missing") or []
        if missing:
            out.append("尚未沉淀：" + "、".join(missing))
    return "\n".join(out)
