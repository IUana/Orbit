"""/inspect：把记忆库导出成一个只读的静态 HTML，演示和调试用。不起服务，双击打开即可。

内容：运营指标（近 7 / 30 天 + 每周快照趋势，D46）· 核心记忆块 · 当前事实与版本链 · episodes ·
reflections（带证据）· 变更时间线 · 最近几次召回的打分 · 概念图谱。
"""
import html
import math
from datetime import datetime
from pathlib import Path

from .clock import sched_zone

CSS = """
:root { --bg:#f6f7f9; --card:#fff; --ink:#18202a; --muted:#5b6675; --rule:#d8dde4; --acc:#0e7268; --warn:#a93e28; }
@media (prefers-color-scheme: dark) { :root { --bg:#0f1318; --card:#161b22; --ink:#e3e8ee; --muted:#98a3b3;
  --rule:#2a323d; --acc:#52c2b4; --warn:#f08c74; } }
* { box-sizing: border-box; } body { margin:0; padding:24px 16px 64px; background:var(--bg); color:var(--ink);
  font:15px/1.6 "Microsoft YaHei","PingFang SC",system-ui,sans-serif; }
main { max-width: 1000px; margin: 0 auto; } h1 { font-size: 26px; margin: 0 0 4px; } h2 { font-size: 18px; margin: 32px 0 8px; }
.muted { color: var(--muted); font-size: 13px; } .card { background:var(--card); border:1px solid var(--rule); border-radius:8px; padding:12px 14px; margin:8px 0; overflow-x:auto; }
table { border-collapse: collapse; width: 100%; font-size: 13.5px; } th, td { text-align:left; vertical-align:top; padding:6px 8px; border-bottom:1px solid var(--rule); }
th { color: var(--muted); font-weight: 600; white-space: nowrap; } .old { color: var(--muted); text-decoration: line-through; }
.tag { font: 12px Consolas, monospace; color: var(--acc); } .op-DELETE, .op-FORGET, .op-ERROR, .op-BLOCKED, .op-CORE_BLOCKED { color: var(--warn); }
pre { white-space: pre-wrap; margin: 0; font: 13px/1.5 Consolas, monospace; } svg text { fill: var(--ink); font-size: 12px; }
"""


def _e(x) -> str:
    return html.escape(str(x if x is not None else ""))


def _t(ts) -> str:
    return datetime.fromtimestamp(ts, sched_zone()).strftime("%m-%d %H:%M") if ts else ""


def _graph_svg(nodes, edges) -> str:
    if not nodes:
        return "<p class='muted'>概念图谱还是空的。</p>"
    n, r, cx, cy = len(nodes), 200, 260, 240
    pos = {nd["name"]: (cx + r * math.cos(2 * math.pi * i / n), cy + r * math.sin(2 * math.pi * i / n))
           for i, nd in enumerate(nodes)}
    parts = [f'<svg viewBox="0 0 520 480" width="100%" role="img" aria-label="学习概念图谱">']
    for e in edges:
        (x1, y1), (x2, y2) = pos[e["src"]], pos[e["dst"]]
        dash = ' stroke-dasharray="4 3"' if e["rel"] == "related" else ""
        parts.append(f'<line x1="{x1:.0f}" y1="{y1:.0f}" x2="{x2:.0f}" y2="{y2:.0f}" stroke="currentColor" opacity=".35"{dash}/>')
    for nd in nodes:
        x, y = pos[nd["name"]]
        m = nd["mastery"]
        color = "#a93e28" if m < 0.4 else "#b8860b" if m < 0.7 else "#0e7268"
        parts.append(f'<circle cx="{x:.0f}" cy="{y:.0f}" r="{8 + 10 * m:.0f}" fill="{color}" opacity=".85"/>'
                     f'<text x="{x:.0f}" y="{y + 26:.0f}" text-anchor="middle">{_e(nd["name"])} {m:.2f}</text>')
    return "".join(parts) + "</svg><p class='muted'>颜色和大小表示掌握度；虚线是 related，实线是 part_of / prerequisite。</p>"


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def _tokens(m) -> str:
    tot = m.get("tokens_total")
    if tot is None:
        return "—"
    return " · ".join(f"{c} {v['prompt'] + v['completion']}" for c, v in sorted(tot.items())) or "0"


METRIC_ROWS = [
    ("论文 precision@5", lambda m: _pct(m["paper_precision_at_5"]) + f" <span class='muted'>({m['paper_briefs']['labeled']}/{m['paper_briefs']['pushed']} 份早报有反馈)</span>"),
    ("推送 → 待读 → 深读 → spot", lambda m: " → ".join(str(m["funnel"][k]) for k in ("pushed", "to_read", "deep_read", "spot"))),
    ("主动消息负反馈率", lambda m: _pct(m["negative_feedback_rate"]) + f" <span class='muted'>({sum(m['feedback'].values())} 次反馈)</span>"),
    ("召回命中率", lambda m: _pct(m["recall_hit_rate"]) + f" <span class='muted'>({m['recall']['with_hits']}/{m['recall']['total']})</span>"),
    ("记忆写入", lambda m: _e(" ".join(f"{k} {v}" for k, v in m["memory_ops"].items()) or "无")),
    ("token（按调用方）", lambda m: _e(_tokens(m))),
    ("skill 成功率", lambda m: _pct(m["skill_success_rate"]) + f" <span class='muted'>({m['skill_runs']['ok']}/{m['skill_runs']['total']})</span>"),
    ("任务完成率", lambda m: _pct(m["task_completion_rate"])),
    ("空间泄漏率", lambda m: _pct(m["space_leak_rate"])),
]


def _metrics_html(windows: list[tuple[str, dict]], snapshots: list[dict]) -> str:
    out = ["<h2>运营指标</h2><div class='card'><table><tr><th>指标</th>"
           + "".join(f"<th>{_e(label)}</th>" for label, _ in windows) + "</tr>"]
    for name, fmt in METRIC_ROWS:
        out.append(f"<tr><td>{name}</td>" + "".join(f"<td>{fmt(m)}</td>" for _, m in windows) + "</tr>")
    out.append("</table><p class='muted'>— 表示还没有数据。空间泄漏率是探针：召回过滤在 SQL 里做，正常恒为 0。</p></div>")
    if snapshots:
        out.append("<h2>每周趋势</h2><div class='card'><table><tr><th>周</th><th>precision@5</th><th>负反馈率</th>"
                   "<th>漏斗</th><th>召回命中率</th><th>token</th><th>skill 成功率</th></tr>")
        for s in snapshots:
            f = s["funnel"]
            out.append(f"<tr><td>{_e(s.get('week'))}</td><td>{_pct(s['paper_precision_at_5'])}</td>"
                       f"<td>{_pct(s['negative_feedback_rate'])}</td>"
                       f"<td>{f['pushed']}→{f['to_read']}→{f['deep_read']}→{f['spot']}</td>"
                       f"<td>{_pct(s['recall_hit_rate'])}</td><td>{_e(_tokens(s))}</td>"
                       f"<td>{_pct(s['skill_success_rate'])}</td></tr>")
        out.append("</table></div>")
    else:
        out.append("<p class='muted'>还没有每周快照（每周一 03:50 写上一周的数据到 PA_HOME/metrics/）。</p>")
    return "".join(out)


def export_inspect(memory, path: Path, *, metrics_dir: Path | None = None) -> Path:
    from .metrics import compute_metrics, load_snapshots
    store = memory.store
    out = [f"<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
           f"<title>记忆检查页</title><style>{CSS}</style></head><body><main>",
           f"<h1>记忆检查页</h1><p class='muted'>导出于 {datetime.now(sched_zone()):%Y-%m-%d %H:%M} · 只读快照</p>"]
    now = memory.clock.time()
    windows = [(f"近 {d} 天", compute_metrics(store.db, since=now - d * 86400, until=now + 1)) for d in (7, 30)]
    out.append(_metrics_html(windows, load_snapshots(metrics_dir) if metrics_dir else []))
    out.append("<h2>核心记忆</h2>")
    for b in store.blocks():
        out.append(f"<div class='card'><span class='tag'>{_e(b['label'])} · {len(b['value'])}/{b['limit_chars']}</span>"
                   f"<pre>{_e(b['value'] or '（空）')}</pre></div>")

    def table(title, rows, cols):
        out.append(f"<h2>{title}</h2><div class='card'><table><tr>" + "".join(f"<th>{c}</th>" for c, _ in cols) + "</tr>")
        for r in rows:
            cls = " class='old'" if r.get("valid_to") else ""
            out.append(f"<tr{cls} id='m{r['id']}'>" + "".join(f"<td>{f(r)}</td>" for _, f in cols) + "</tr>")
        out.append("</table></div>")

    base = [("id", lambda r: f"<span class='tag'>{r['kind'][0]}{r['id']}</span>"), ("内容", lambda r: _e(r["text"])),
            ("重要度", lambda r: f"{r['importance']:.0f}"), ("生效", lambda r: _t(r["valid_from"])),
            ("失效", lambda r: _t(r["valid_to"]) + (f" → f{r['superseded_by']}" if r.get("superseded_by") else ""))]
    table("事实（含已失效的旧版本）", store.select(("fact",), include_expired=True, limit=300), base)
    table("事件", store.select(("episode",), include_expired=True, limit=100), base)
    table("归纳（reflection）", store.select(("reflection",), include_expired=True, limit=100),
          base + [("证据", lambda r: " ".join(f"<a href='#m{i}'>#{i}</a>" for i in r["evidence"]))])
    out.append("<h2>变更时间线</h2><div class='card'><table><tr><th>时间</th><th>操作</th><th>记忆</th><th>旧</th><th>新</th><th>来自</th></tr>")
    for ev in store.events(150):
        out.append(f"<tr><td>{_t(ev['ts'])}</td><td class='op-{_e(ev['op'])}'>{_e(ev['op'])}</td><td>{_e(ev['memory_id'])}</td>"
                   f"<td class='old'>{_e(ev['old_text'])}</td><td>{_e(ev['new_text'])}</td><td>{_e(ev['actor'])}</td></tr>")
    out.append("</table></div><h2>最近的召回</h2>")
    for rc in store.recalls(10):
        rows = "".join(f"<tr><td class='tag'>{_e(h['kind'][0])}{h['id']}</td><td>{_e(h['text'])}</td><td>{h['score']}</td>"
                       f"<td>{h.get('relevance')}</td><td>{h.get('keyword')}</td><td>{h.get('recency')}</td><td>{h.get('importance')}</td></tr>"
                       for h in rc["results"])
        out.append(f"<div class='card'><div class='muted'>{_t(rc['ts'])} · 查询：{_e(rc['query'][:120])}</div>"
                   f"<table><tr><th>id</th><th>内容</th><th>总分</th><th>余弦</th><th>关键词</th><th>recency</th><th>重要度</th></tr>{rows}</table></div>")
    from .review_filter import filter_reviewable
    raw_nodes = memory.graph.nodes()
    key_field = "title" if raw_nodes and "title" in raw_nodes[0] else "name"
    clean_nodes = [
        {"name": n.get("name") or n.get("title", ""), "mastery": float(n.get("mastery", n.get("retention", 0.5)))}
        for n in filter_reviewable(raw_nodes, key=key_field)
    ]
    valid_names = {n["name"] for n in clean_nodes}
    clean_edges = [e for e in memory.graph.edges() if e.get("src") in valid_names and e.get("dst") in valid_names]
    out.append("<h2>学习概念图谱</h2><div class='card'>" + _graph_svg(clean_nodes, clean_edges) + "</div>")
    out.append("</main></body></html>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out), encoding="utf-8")
    return path