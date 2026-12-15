"""夜间 MOC 主题索引页重建（W5 · D32）。

按标签与高连接度节点自动聚簇生成 PA_VAULT/MOC/<主题>.md；
若用户已在 Obsidian 中手动编辑过某个 MOC（owner='human' 或 agent_hash 校验不一致），自动跳过绝不覆盖。
"""
import re
import time
from collections import defaultdict
from pathlib import Path

from .index import parse_frontmatter, render_frontmatter, safe_write_vault_file

_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_topic(name: str) -> str:
    return _INVALID_NAME.sub("_", " ".join(name.split())).strip(". ")[:60] or "Topic"


def rebuild_mocs(vault_root: Path, store, clock=None) -> list[dict]:
    """根据笔记 tags 与高连接度中心节点重建 MOC/<主题>.md。"""
    root = Path(vault_root)
    if not root.exists():
        return []

    clusters: dict[str, dict[str, list[str]]] = defaultdict(lambda: {"spot": [], "paper": [], "playbook": []})
    rows = store.db.execute(
        "SELECT path, note_id, kind, title FROM notes WHERE kind IN ('spot', 'paper', 'playbook')"
    ).fetchall()

    for r in rows:
        fp = root / r["path"]
        if not fp.is_file():
            continue
        meta, _ = parse_frontmatter(fp.read_text(encoding="utf-8", errors="replace"))
        tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
        title = r["title"] or fp.stem
        for raw_tag in tags:
            tag = str(raw_tag).strip().lstrip("#")
            if not tag or tag.lower() == "playbook":
                continue
            if title not in clusters[tag][r["kind"]]:
                clusters[tag][r["kind"]].append(title)

        # 论文里关联的 spots 也并入对应主题或以高连接度概念作为备用主题
        if r["kind"] == "paper":
            linked_spots = meta.get("spots") if isinstance(meta.get("spots"), list) else []
            for sp_ref in linked_spots:
                clean = str(sp_ref).replace("[[", "").replace("]]", "").strip()
                if clean and clean in clusters and title not in clusters[clean]["paper"]:
                    clusters[clean]["paper"].append(title)

    # 对入链 >= 2 的核心 spot 补充建立枢纽 MOC（若尚无同名 tag 聚类）
    hubs = store.db.execute(
        "SELECT s.id, s.title, COUNT(l.src_id) AS deg FROM spots s"
        " JOIN links l ON l.dst_id = s.id GROUP BY s.id HAVING deg >= 2"
    ).fetchall()
    for h in hubs:
        t = h["title"]
        if t not in clusters:
            clusters[t]["spot"].append(t)
            linked_from = store.db.execute(
                "SELECT n.kind, n.title FROM links l JOIN notes n ON n.note_id = l.src_id"
                " WHERE l.dst_id = ? AND n.kind IN ('spot', 'paper', 'playbook')",
                (h["id"],),
            ).fetchall()
            for lf in linked_from:
                if lf["title"] not in clusters[t][lf["kind"]]:
                    clusters[t][lf["kind"]].append(lf["title"])

    today_str = time.strftime("%Y-%m-%d", time.localtime(clock.time() if clock else time.time()))
    results: list[dict] = []
    for topic, grouped in sorted(clusters.items()):
        safe_name = _safe_topic(topic)
        rel_path = f"MOC/{safe_name}.md"
        sections = [f"# MOC · {topic}\n\n> 本索引页由 `vault-nightly` 自动聚簇维护（{today_str}）。"]
        for label, key in (("核心概念（Spots）", "spot"), ("相关论文（Papers）", "paper"), ("操作经验（Playbooks）", "playbook")):
            items = sorted(grouped[key])
            if items:
                sections.append(f"## {label}\n" + "\n".join(f"- [[{it}]]" for it in items))
        md = render_frontmatter(
            {"id": f"moc:{safe_name}", "topic": topic, "updated": today_str},
            "\n\n".join(sections) + "\n",
        )
        res = safe_write_vault_file(
            root, store, rel_path, md, note_id=f"moc:{safe_name}", kind="moc", title=topic, clock=clock
        )
        results.append({"topic": topic, **res})
    return results
