"""运营指标（D46）：从 memory.db 直接用 SQL 算，给 /inspect 指标页、每周快照和 eval/metrics.py 共用。

只接受一个 sqlite3 连接、只做 SELECT：eval/metrics.py 用 mode=ro 打开真实库也能算，不会改到数据。
没有数据的指标返回 None，而不是 0——0 会被误读成“做得很好”。

各指标的口径：
- paper_precision_at_5：每份早报推送的论文（arXiv 最多 5 篇、顶会论文 3 篇）里，被标为 待读 / 深读 / 有用 的比例；
  只统计用户至少对其中一篇点过按钮的早报（没看的那天不算 0 分）。
- venue_slots：顶会论文（D63）按推送位置 new / backlog / explore 分开的 正反馈 / 有反馈 / 推送 数。
- negative_feedback_rate：不感兴趣 + 无用 / 全部按钮反馈。Looping 的直接证据是它随周下降。
- funnel：推送论文 → 待读（含深读）→ 深读 → 深读笔记链接到已有 spot。
- memory_ops：memory_events 按操作计数（ADD / UPDATE / EDIT / DELETE / DISABLE / BLOCKED …）。
- recall_hit_rate：召回日志里有结果的占比（含主会话召回和 memory_search；/memory off 时不记日志）。
- tokens_by_day：按用户时区的日期和调用方汇总 llm_usage。
- skill_success_rate：skill_runs 里 ok=1 的占比。
- task_completion_rate：task_view 里窗口内出现的条目（任务、待读、提醒、疑问）已完成的占比，另给分来源明细。
- recall_sides / recall_mix（D79）：每句话以哪边为主各有多少次；带给模型的记忆里学习 / 生活 / 通用各多少条。
- side_fix_rate（D79）：自动标了分类的新记忆里，后来被用户改过分类的比例。它是自动分类错误率的下界：没人改不等于都对。
"""
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from .clock import sched_zone

POSITIVE = ("to_read", "deep_read", "useful")
NEGATIVE = ("not_interested", "useless")
SIDE_NAME = {"study": "学习", "life": "生活", "global": "通用", "both": "两边都有"}


def _rows(db, sql, args=()):
    try:
        return db.execute(sql, args).fetchall()
    except sqlite3.OperationalError:   # 老库还没有这张表（比如 llm_usage）
        return None


def _ratio(num, den):
    return round(num / den, 3) if den else None


def _day(ts, tz) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")


def _brief_papers(db, since, until, tz) -> list[tuple[str, list[int]]]:
    lo, hi = _day(since, tz), _day(until - 1e-3, tz)
    out = []
    for r in _rows(db, "SELECT date, items_json FROM briefs WHERE kind = 'morning' AND date >= ? AND date <= ?"
                       " ORDER BY date", (lo, hi)) or []:
        try:
            parsed = json.loads(r[1] or "[]")
        except json.JSONDecodeError:
            continue
        items = parsed.get("items", []) if isinstance(parsed, dict) else parsed
        papers = [int(i["id"]) for i in items
                  if isinstance(i, dict) and i.get("source") in ("arxiv", "venue") and "id" in i][:5]
        if papers:
            out.append((r[0], papers))
    return out


def _venue_slots(db, since, until, tz) -> dict[str, dict]:
    """D63：顶会论文按推送位置（new / backlog / explore）统计。探索位的反馈不受排序影响，留给以后做无偏评估。"""
    lo, hi = _day(since, tz), _day(until - 1e-3, tz)
    slots: dict[str, list[int]] = {}
    for r in _rows(db, "SELECT items_json FROM briefs WHERE kind = 'morning' AND date >= ? AND date <= ?",
                   (lo, hi)) or []:
        try:
            parsed = json.loads(r[0] or "[]")
        except json.JSONDecodeError:
            continue
        for i in parsed.get("items", []) if isinstance(parsed, dict) else parsed:
            if isinstance(i, dict) and i.get("source") == "venue" and "id" in i:
                slots.setdefault(str(i.get("slot") or "backlog"), []).append(int(i["id"]))
    acts = _actions_by_item(db, [i for ids in slots.values() for i in ids])
    return {s: {"pushed": len(ids), "labeled": sum(1 for i in ids if acts.get(i)),
                "positive": sum(1 for i in ids if acts.get(i, set()) & set(POSITIVE))} for s, ids in slots.items()}


def _actions_by_item(db, ids) -> dict[int, set]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    acts: dict[int, set] = {}
    for item_id, action in _rows(db, f"SELECT item_id, action FROM feedback WHERE item_id IN ({marks})", list(ids)) or []:
        acts.setdefault(int(item_id), set()).add(action)
    return acts


def compute_metrics(db, *, since: float, until: float, tz=None) -> dict:
    tz = tz or sched_zone()
    m: dict = {"since": datetime.fromtimestamp(since, tz).isoformat(timespec="seconds"),
               "until": datetime.fromtimestamp(until, tz).isoformat(timespec="seconds")}

    # 论文 precision@5 与漏斗
    briefs = _brief_papers(db, since, until, tz)
    pushed = sorted({i for _, ids in briefs for i in ids})
    acts = _actions_by_item(db, pushed)
    per_brief = []
    for _, ids in briefs:
        if any(acts.get(i) for i in ids):
            per_brief.append(sum(1 for i in ids if acts.get(i, set()) & set(POSITIVE)) / len(ids))
    m["paper_precision_at_5"] = round(sum(per_brief) / len(per_brief), 3) if per_brief else None
    m["paper_briefs"] = {"pushed": len(briefs), "labeled": len(per_brief)}
    m["venue_slots"] = _venue_slots(db, since, until, tz)
    to_read = [i for i in pushed if acts.get(i, set()) & {"to_read", "deep_read"}]
    deep = [i for i in pushed if "deep_read" in acts.get(i, set())]
    spot_linked = 0
    if deep:
        marks = ",".join("?" * len(deep))
        r = _rows(db, "SELECT COUNT(DISTINCT rq.item_id) FROM reading_queue rq JOIN notes n ON n.path = rq.note_path"
                      " JOIN links l ON l.src_id = n.note_id JOIN spots s ON s.id = l.dst_id"
                      f" WHERE rq.item_id IN ({marks})", deep)
        spot_linked = r[0][0] if r else 0
    m["funnel"] = {"pushed": len(pushed), "to_read": len(to_read), "deep_read": len(deep), "spot": spot_linked}

    # 主动消息负反馈率（按反馈发生的时间）
    fb = _rows(db, "SELECT action, COUNT(*) FROM feedback WHERE ts >= ? AND ts < ? GROUP BY action", (since, until)) or []
    counts = {a: n for a, n in fb}
    total = sum(counts.values())
    m["feedback"] = counts
    m["negative_feedback_rate"] = _ratio(sum(counts.get(a, 0) for a in NEGATIVE), total)

    # 记忆写入分布
    m["memory_ops"] = {op: n for op, n in _rows(
        db, "SELECT op, COUNT(*) FROM memory_events WHERE ts >= ? AND ts < ? GROUP BY op ORDER BY op", (since, until)) or []}

    # 召回命中率
    rec = _rows(db, "SELECT results FROM recalls WHERE ts >= ? AND ts < ?", (since, until)) or []
    hits = sum(1 for (res,) in rec if res and res != "[]")
    m["recall"] = {"total": len(rec), "with_hits": hits}
    m["recall_hit_rate"] = _ratio(hits, len(rec))

    # token 成本
    usage = _rows(db, "SELECT ts, caller, prompt_tokens, completion_tokens, estimated FROM llm_usage"
                      " WHERE ts >= ? AND ts < ? ORDER BY ts", (since, until))
    if usage is None:
        m["tokens_by_day"], m["tokens_total"] = None, None
    else:
        by_day: dict[str, dict[str, dict]] = {}
        totals: dict[str, dict] = {}
        for ts, caller, pt, ct, est in usage:
            for bucket in (by_day.setdefault(_day(ts, tz), {}).setdefault(caller, {}), totals.setdefault(caller, {})):
                bucket["calls"] = bucket.get("calls", 0) + 1
                bucket["prompt"] = bucket.get("prompt", 0) + pt
                bucket["completion"] = bucket.get("completion", 0) + ct
                bucket["estimated"] = bucket.get("estimated", 0) + est
        m["tokens_by_day"], m["tokens_total"] = by_day, totals

    # skill 成功率
    sk = _rows(db, "SELECT COUNT(*), COALESCE(SUM(ok), 0) FROM skill_runs WHERE ts >= ? AND ts < ?", (since, until))
    runs, ok = (sk[0] if sk else (0, 0))
    m["skill_runs"] = {"total": runs, "ok": ok}
    m["skill_success_rate"] = _ratio(ok, runs)

    # 任务完成率（D41）
    tv = _rows(db, "SELECT source, status, COUNT(*) FROM task_view WHERE ts >= ? AND ts < ? GROUP BY source, status",
               (since, until))
    if tv is None:
        m["tasks"], m["task_completion_rate"] = None, None
    else:
        by_src: dict[str, dict[str, int]] = {}
        for src, status, n in tv:
            by_src.setdefault(src, {})[status] = n
        done = sum(v.get("done", 0) for v in by_src.values())
        m["tasks"] = by_src
        m["task_completion_rate"] = _ratio(done, sum(sum(v.values()) for v in by_src.values()))

    # D79 分主次召回：主边的分布、带给模型的各边条数、自动分类被用户改了多少
    sides, mix = {}, {}
    for lead, res in _rows(db, "SELECT space, results FROM recalls WHERE ts >= ? AND ts < ? AND space LIKE 'lead:%'",
                           (since, until)) or []:
        sides[lead[5:]] = sides.get(lead[5:], 0) + 1
        for h in json.loads(res or "[]"):
            mix[h.get("space")] = mix.get(h.get("space"), 0) + 1
    m["recall_sides"], m["recall_mix"] = sides, mix
    auto = _rows(db, "SELECT COUNT(*), COALESCE(SUM(EXISTS(SELECT 1 FROM memory_events e WHERE e.memory_id = m.id"
                     " AND e.op = 'MOVE' AND e.actor = 'user')), 0) FROM memories m WHERE m.created_at >= ?"
                     " AND m.created_at < ? AND m.source LIKE '%\"side\": \"auto\"%'", (since, until)) or [(0, 0)]
    m["side_labels"] = {"auto": auto[0][0], "fixed": auto[0][1]}
    m["side_fix_rate"] = _ratio(auto[0][1], auto[0][0])

    # D74 ⑧ 原话覆盖率：抽取时核对过原话（source.qv）的新事实里，带着核对通过的 quote 的比例
    srcs = _rows(db, "SELECT source FROM memories WHERE kind = 'fact' AND created_at >= ? AND created_at < ?",
                 (since, until)) or []
    checked_q = quoted = 0
    for (src,) in srcs:
        try:
            d = json.loads(src or "{}")
        except ValueError:
            continue
        if d.get("qv"):
            checked_q += 1
            quoted += bool(d.get("quote"))
    m["fact_quotes"] = {"checked": checked_q, "quoted": quoted}
    m["quote_coverage"] = _ratio(quoted, checked_q)

    # D74 ⑧ 否认：窗口内新增几条、之后挡住了几次换了说法的同类推断（DENIED 事件）
    den = _rows(db, "SELECT COUNT(*) FROM memory_denials WHERE created_at >= ? AND created_at < ?", (since, until))
    m["denials"] = {"new": den[0][0] if den else 0, "blocked": ops_count(m, "DENIED")}
    return m


def ops_count(m: dict, op: str) -> int:
    return int((m.get("memory_ops") or {}).get(op, 0))


def week_bounds(now: datetime) -> tuple[datetime, datetime, str]:
    """now 所在周的上一个完整 ISO 周：[上周一 00:00, 本周一 00:00)，以及 '2026-W49' 这样的标签。"""
    this_monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    start = this_monday - timedelta(days=7)
    year, week, _ = start.isocalendar()
    return start, this_monday, f"{year}-W{week:02d}"


def write_weekly_snapshot(db, out_dir: Path, now: datetime) -> Path | None:
    """每周一凌晨写上一周的快照；文件已存在就跳过（补跑、重启都不会覆盖）。"""
    start, end, label = week_bounds(now)
    path = Path(out_dir) / f"{label}.json"
    if path.exists():
        return None
    data = {"week": label, **compute_metrics(db, since=start.timestamp(), until=end.timestamp(), tz=now.tzinfo)}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_snapshots(out_dir: Path, limit: int = 12) -> list[dict]:
    files = sorted(Path(out_dir).glob("*-W*.json"))[-limit:]
    out = []
    for f in files:
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def format_metrics(m: dict) -> str:
    """给聊天渠道看的纯文本摘要。"""
    f = m["funnel"]
    tok = m.get("tokens_total") or {}
    tok_text = "；".join(f"{c} {v['calls']} 次 {v['prompt'] + v['completion']} tok" for c, v in sorted(tok.items())) or "无记录"
    ops = m["memory_ops"]
    return "\n".join([
        f"指标 {m['since'][:10]} → {m['until'][:10]}",
        f"- 论文 precision@5：{_pct(m['paper_precision_at_5'])}（有反馈的早报 {m['paper_briefs']['labeled']}/{m['paper_briefs']['pushed']}）",
        f"- 漏斗：推送 {f['pushed']} → 待读 {f['to_read']} → 深读 {f['deep_read']} → spot {f['spot']}",
        f"- 顶会论文（正反馈 / 有反馈 / 推送）：" + ("；".join(
            f"{ {'new': '新批次', 'backlog': '存量', 'explore': '探索'}.get(s, s)} {v['positive']}/{v['labeled']}/{v['pushed']}"
            for s, v in sorted(m.get("venue_slots", {}).items())) or "还没有推送"),
        f"- 负反馈率：{_pct(m['negative_feedback_rate'])}（反馈 {sum(m['feedback'].values())} 次）",
        f"- 召回命中率：{_pct(m['recall_hit_rate'])}（{m['recall']['with_hits']}/{m['recall']['total']}）",
        f"- 记忆写入：" + (" ".join(f"{k} {v}" for k, v in ops.items()) or "无"),
        f"- token：{tok_text}",
        f"- skill 成功率：{_pct(m['skill_success_rate'])}（{m['skill_runs']['ok']}/{m['skill_runs']['total']}）",
        f"- 任务完成率：{_pct(m['task_completion_rate'])}" + (
            "（" + "；".join(f"{s} {v.get('done', 0)}/{sum(v.values())}" for s, v in sorted(m['tasks'].items())) + "）"
            if m.get("tasks") else ""),
        f"- 召回主次：" + (" ".join(f"{SIDE_NAME.get(k, k)} {v} 次" for k, v in sorted(m['recall_sides'].items())) or "无")
        + "；带上的记忆：" + (" ".join(f"{SIDE_NAME.get(k, k)} {v} 条" for k, v in sorted(m['recall_mix'].items())) or "无"),
        f"- 分类被改率：{_pct(m['side_fix_rate'])}（自动分类 {m['side_labels']['auto']} 条，你改了 {m['side_labels']['fixed']} 条）",
        f"- 原话覆盖率：{_pct(m.get('quote_coverage'))}（新事实 {m.get('fact_quotes', {}).get('quoted', 0)}"
        f"/{m.get('fact_quotes', {}).get('checked', 0)} 条带核对过的原话）",
        f"- 否认：新增 {m.get('denials', {}).get('new', 0)} 条，挡住相似推断 {m.get('denials', {}).get('blocked', 0)} 次",
    ])
