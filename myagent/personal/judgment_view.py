"""桌面端“判断”页的数据（D81 ⑭）：只读 memory.db，按固定字段拼好给前端。

列表是每件事现在的结论，加上还没点开始、正在判断的卡片；详情是某一版的正反依据、逐条标准、审阅，和整件事的改口记录
（判断、重判、你的异议按时间排在一起）。每条理由都拆成“说法 + 出处”，出处分四种：你说的 / 原文 / 推算 / 未核实，
页面上一眼能看出哪句有根据。按钮由网关转给账本里同一段代码，等同斜杠命令；页面不能改写结论（不变量 13）。
原文摘录是外部内容，前端一律用 textContent 显示。
"""
import json
from datetime import datetime

from . import judgment_record as rec
from . import judgments as jm

MAX_CARDS = 5
REVIEW = {"passed": "审阅没有异议", "revised": "审阅后改过结论", "held": "审阅有疑问，已答清楚", "disputed": "和审阅没谈拢", "failed": "没有审成"}


def _updating(store) -> set[int]:
    return set(jm.unfinished(store)[1])


def _cards(store) -> list[dict]:
    """等你点开始的和正在判断的卡片，新的在前。已经处理完的不出现。"""
    rows = store.db.execute("SELECT value FROM kv WHERE key LIKE 'judgment_preview:%' ORDER BY rowid DESC").fetchall()
    live = [p for r in rows if (p := json.loads(r["value"]))["status"] in ("pending", "running")]
    return [{"id": p["preview_id"], "running": p["status"] == "running", "question": p["question"], "action": p["action"],
             "category": jm.CATEGORIES[p["category"]], "facts": [f["text"] for f in p["facts"]],
             "criteria": [{"text": c["text"], "top": c["top"]} for c in p["criteria"]]} for p in live[:MAX_CARDS]]


def overview(store, clock) -> dict:
    busy = _updating(store)
    said = dict(store.db.execute("SELECT topic, COUNT(*) FROM judgment_objections GROUP BY topic").fetchall())
    marks = [{"id": r["id"], "topic": r["topic"], "text": r["text"], "due": r["due"], "question": r["question"]} for r in rec.due(store, clock)]
    record = [{"category": r["category"], "label": r["label"], "text": rec.record_line(r), "auto": r["auto"], "can_relax": r["can_relax"]}
              for r in rec.record(store, clock) if rec.has_record(r)]
    return {"cards": _cards(store), "due": marks, "record": record, "hint": rec.UNCLEAR_HINT, "judgments": [
        {"topic": d["topic"], "version": d["version"], "question": d["question"], "category": jm.CATEGORIES[d["category"]],
         "verdict": d["verdict"], "verdict_label": jm.VERDICTS[d["verdict"]], "confidence_label": jm.CONFIDENCE[d["confidence"]],
         "created_at": d["created_at"], "objections": said.get(d["topic"], 0), "updating": d["topic"] in busy}
        for d in jm.list_current(store)]}


def _timeline(store, rows: list[dict]) -> list[dict]:
    out = []
    for d in rows:
        ch = d["change"]
        item = {"kind": "version", "version": d["version"], "at": d["created_at"], "verdict": d["verdict"],
                "verdict_label": jm.VERDICTS[d["verdict"]], "summary": d["summary"]}
        if ch:
            item |= {"why": jm.KINDS[ch["kind"]], "quote": ch["quote"], "changed": ch["from"] != ch["to"], "held": bool(ch.get("held")),
                     "from_label": jm.VERDICTS[ch["from"]], "action": ch.get("action"),
                     "promise": next((jm.flip_text(a) for a in d["body"]["agreed"] if a["met"]), None)}
        out.append(item)
    out += [{"kind": "objection", "at": o["at"], "quote": o["quote"]} for o in jm.objections(store, rows[0]["topic"])]
    return sorted(out, key=lambda x: x["at"])


def detail(store, clock, topic, version=None) -> dict:
    """version 不填就是现行的那一版；填了可以回看改口之前是怎么说的。"""
    from .judgment_evidence import coverage_lines
    from .judgment_review import review_lines
    now = jm.need(store, topic)
    rows = jm.versions(store, now["topic"])
    d = now if version is None else next((r for r in rows if r["version"] == version), None)
    if d is None:
        raise ValueError(f"判断 #{now['topic']} 没有第 {version} 版。")
    b, today = d["body"], clock.now().strftime("%Y-%m-%d")
    reasons = lambda key: [{"text": r["text"], "sources": jm.source_items(b, r["refs"])} for r in b[key]]
    day = lambda ts: datetime.fromtimestamp(ts, clock.now().tzinfo).strftime("%Y-%m-%d")
    marks = rec.of_topic(store, now["topic"])

    def prediction(x):
        row = marks.get((x["text"], x["due"]))
        return {"id": row and row["id"], "text": x["text"], "due": x["due"], "result": row and row["result"], "label": rec.result_label(row, today),
                "open": bool(row and row["result"] != "void" and x["due"] <= today)}
    review, cover = b.get("review"), b.get("coverage")
    return {
        "topic": d["topic"], "version": d["version"], "current": d["id"] == now["id"], "versions": len(rows),
        "question": d["question"], "action": d["action"], "category": jm.CATEGORIES[d["category"]],
        "verdict": d["verdict"], "verdict_label": jm.VERDICTS[d["verdict"]], "confidence_label": jm.CONFIDENCE[d["confidence"]],
        "summary": d["summary"], "created_at": d["created_at"], "day": day(d["created_at"]), "updating": now["topic"] in _updating(store),
        "for": reasons("for"), "against": reasons("against"),
        "criteria": [{"text": c["text"], "top": c["top"], "finding": c["finding"], "why": c["why"]} for c in b["criteria"]],
        "facts": [{"text": f["text"], "quote": f["quote"], "added": jm.KINDS.get(f.get("kind"))} for f in b["facts"]],
        "unknowns": b["unknowns"], "flips": [{"when": x["when"], "to": jm.VERDICTS[x["to"]]} for x in b["flips"]],
        "predictions": [prediction(x) for x in b["predictions"]],
        "review": {"label": REVIEW[review["status"]], "status": review["status"], "lines": review_lines(b)} if review else None,
        "coverage": coverage_lines(cover) if cover else [],
        "papers": [{"title": s["title"], "url": s["url"]} for s in b.get("sources") or [] if s["url"]],
        "timeline": _timeline(store, rows),
    }
