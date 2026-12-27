"""/memory export（D44）：把长期记忆导出成 JSON 或 Markdown，写到 PA_HOME/exports/，按空间分文件（D40）。

为什么要导出：用户要能看到、带走自己的全部记忆，而不是只能在 /inspect 里看快照。
- json：完整数据（含已失效的旧版本、版本链、证据），方便迁移和评测；不含向量。
- md：只含当前生效的记忆，按层分节，给人读。
- 已 forget 的记忆只剩墓碑，不导出。
- 核心记忆块是全局的，放在 global 文件里；global 文件总会生成，其他空间有记忆才生成。
- 规则（D89）和核心记忆块一样放在 global 文件里：json 含停用的，md 只列在用的。
- 决定（D73）不是 memories 表里的记忆：一起导出，json 含已取代 / 撤回的旧版，md 只列当前生效的。
- 扩展有自己的账（比如判断账本）就登记 export 事件，在这里一起带走（D83）。
"""
import json
from datetime import datetime
from pathlib import Path

from ...session import OUTSIDE
from ..clock import sched_zone
from .decisions import STATUSES, list_decisions
from .scope import GLOBAL, LABEL, SPACES

FORMATS = ("md", "json")
LAYERS = (("fact", "事实"), ("episode", "事件"), ("reflection", "归纳"))


def iso(ts) -> str | None:
    return datetime.fromtimestamp(ts, sched_zone()).isoformat(timespec="seconds") if ts else None


def _write(path: Path, fmt: str, now, space: str, rows: list[dict], blocks: list[dict], decisions: list[dict] = (),
           extra: list[dict] = ()):
    if fmt == "json":
        data = {
            "exported_at": now.isoformat(timespec="seconds"), "space": space,
            "core_blocks": {b["label"]: b["value"] for b in blocks},
            "memories": [{
                "id": m["id"], "kind": m["kind"], "text": m["text"], "importance": m["importance"],
                "valid_from": iso(m["valid_from"]), "valid_to": iso(m["valid_to"]),
                "superseded_by": m["superseded_by"], "evidence": m["evidence"], "source": m["source"],
            } for m in rows],
            "decisions": [{
                "id": d["id"], "conclusion": d["conclusion"], "reasons": d["reasons"], "premises": d["premises"],
                "goal_id": d["goal_id"], "status": d["status"], "created_at": iso(d["created_at"]),
                "review_at": iso(d["review_at"]), "valid_to": iso(d["valid_to"]), "superseded_by": d["superseded_by"],
            } for d in decisions],
            **{x["key"]: x["rows"] for x in extra},
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return
    lines = [f"# 记忆导出 · {LABEL[space]} · {now:%Y-%m-%d %H:%M}", "", "只含当前生效的记忆；完整历史请导出 json。", ""]
    if blocks:
        lines += ["## 核心记忆", ""]
        for b in blocks:
            lines += [f"### {b['label']}", "", b["value"] or "（空）", ""]
    for kind, title in LAYERS:
        current = [m for m in rows if m["kind"] == kind and m["valid_to"] is None]
        lines += [f"## {title}（{len(current)}）", ""]
        lines += [f"- `{kind[0]}{m['id']}` {m['text']}{f'（{OUTSIDE}）' if m['source'].get('tainted') else ''}" for m in current]
        lines.append("")
    current = [d for d in decisions if d["status"] in ("active", "review")]
    if current:
        lines += [f"## 决定（{len(current)}）", ""]
        for d in current:
            lines.append(f"- `d{d['id']}` {d['conclusion']}")
            lines += [f"  - 理由：{r['text']}" for r in d["reasons"]]
            lines += [f"  - 前提：{x['text']}" for x in d["premises"]]
        lines.append("")
    for x in extra:
        if x["lines"]:
            lines += [f"## {x['title']}", "", *x["lines"], ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def export_memories(store, out_dir: Path, *, fmt: str = "md", clock=None, extra=lambda space: []) -> list[Path]:
    """extra(space) → [{key, title, rows, lines}]：扩展自己的数据，按空间给。"""
    fmt = fmt.lower()
    if fmt not in FORMATS:
        raise ValueError(f"不支持的导出格式 {fmt}，可选：{' / '.join(FORMATS)}")
    now = clock.now() if clock is not None else datetime.now(sched_zone())
    rows = sorted((m for m in store.select(include_expired=True) if m["text"] != "[已遗忘]"), key=lambda m: m["id"])
    decisions = list_decisions(store, statuses=STATUSES)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for space in (GLOBAL, *SPACES):
        mine = [m for m in rows if (m.get("space") or "study") == space]
        dec = sorted((d for d in decisions if d["space"] == space), key=lambda d: d["id"])
        more = extra(space)
        if space != GLOBAL and not (mine or dec or any(x["rows"] for x in more)):
            continue
        path = out_dir / f"memory-{now:%Y%m%d-%H%M%S}-{space}.{fmt}"
        _write(path, fmt, now, space, mine, store.blocks() if space == GLOBAL else [], dec, more)
        paths.append(path)
    with store.db:
        store.log("EXPORT", None, None, ", ".join(p.name for p in paths), "user", f"{fmt}:{len(rows)}")
    return paths
