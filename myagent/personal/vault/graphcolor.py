"""Obsidian graph.json 掌握度无损着色（W5 · D32 · 避坑 5）。

只替换由本系统生成的 Spots/ 掌握度分组条目，完整保留用户原有的其他 colorGroups、
力导向参数与过滤器；使用临时文件 + 原子替换写入，绝不修改任何 Markdown 笔记内容。
"""
import json
import time
from pathlib import Path

from .mastery import TARGET_R, retention

TIER_COLORS = {
    "weak": 0xE05252,       # 红：未掌握（level <= 1 或 R < 0.7）
    "learning": 0xE5A93C,   # 黄：学习中（level == 2 且 R >= 0.7）
    "mastered": 0x4CAF50,   # 绿：已掌握（level >= 3 且 R >= 0.7）
}


def classify_spot_tier(spot: dict, now: float) -> str:
    r_val = retention(spot.get("half_life_days", 1.0), spot.get("last_review"), now)
    lvl = int(spot.get("level") or 0)
    if lvl <= 1 or r_val < TARGET_R:
        return "weak"
    if lvl == 2:
        return "learning"
    return "mastered"


def _is_mastery_group(group: dict) -> bool:
    if not isinstance(group, dict):
        return False
    if group.get("myagent_mastery") in TIER_COLORS:
        return True
    q = str(group.get("query") or "")
    return q.startswith('file:"Spots/')


def update_obsidian_graph_colors(vault_root: Path, store, clock=None) -> dict:
    """按 spot 掌握度分档生成精确 file:\"Spots/...\" colorGroups，原子写回 .obsidian/graph.json。"""
    root = Path(vault_root)
    obs_dir = root / ".obsidian"
    obs_dir.mkdir(parents=True, exist_ok=True)
    graph_path = obs_dir / "graph.json"

    if graph_path.is_file():
        try:
            data = json.loads(graph_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
    else:
        data = {}

    existing_groups = data.get("colorGroups") if isinstance(data.get("colorGroups"), list) else []
    preserved = [g for g in existing_groups if not _is_mastery_group(g)]

    now = clock.time() if clock else time.time()
    spots = [dict(r) for r in store.db.execute("SELECT id, title, path, level, half_life_days, last_review FROM spots")]
    buckets: dict[str, list[str]] = {"weak": [], "learning": [], "mastered": []}
    for sp in spots:
        path = (sp.get("path") or "").replace("\\", "/")
        if not path.startswith("Spots/"):
            continue
        tier = classify_spot_tier(sp, now)
        buckets[tier].append(f'file:"{path}"')

    mastery_groups = []
    for tier in ("weak", "learning", "mastered"):
        queries = sorted(buckets[tier])
        if not queries:
            continue
        mastery_groups.append({
            "query": " OR ".join(queries),
            "color": {"a": 1, "rgb": TIER_COLORS[tier]},
            "myagent_mastery": tier,
        })

    data["colorGroups"] = preserved + mastery_groups
    tmp = graph_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(graph_path)
    return {
        "path": str(graph_path),
        "preserved_groups": len(preserved),
        "mastery_groups": len(mastery_groups),
        "counts": {k: len(v) for k, v in buckets.items()},
    }
