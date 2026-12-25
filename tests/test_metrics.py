"""D46：运营指标。用构造好的离线数据核对每个口径，再验证 /inspect、每周快照和只读命令行。"""
import asyncio
import json
import sqlite3
from datetime import datetime

from helpers import make_gateway
from myagent.personal import commands
from myagent.personal.metrics import compute_metrics, week_bounds

MON = datetime(2026, 12, 7, 10, 0)   # 周一


def _seed(gw, memory, clock):
    store = memory.store
    ids = [store.upsert_item("arxiv", f"2612.{i:05d}", f"https://arxiv.org/abs/2612.{i:05d}", f"论文{i}", clock.time())
           for i in range(7)]
    news = store.upsert_item("blog", "b1", "https://example.com/b1", "博客", clock.time())
    day = clock.now().strftime("%Y-%m-%d")
    # 第一天推 5 篇论文 + 1 条博客；第二天推 2 篇，用户没点任何按钮（不算进 precision）
    store.save_brief(day, "morning", {"items": [{"id": i, "source": "arxiv"} for i in ids[:5]]
                                      + [{"id": news, "source": "blog"}], "plan": []}, "早报")
    store.save_brief("2026-12-06", "morning", [{"id": i, "source": "arxiv"} for i in ids[5:]], "早报")
    store.record_feedback(ids[0], "to_read")
    store.record_feedback(ids[1], "deep_read")
    store.record_feedback(ids[2], "not_interested")
    store.record_feedback(news, "useless")
    # 深读的论文笔记链接到一个已有 spot
    with store.db:
        store.db.execute("UPDATE reading_queue SET status = 'done', note_path = 'Papers/p1.md' WHERE item_id = ?", (ids[1],))
        store.db.execute("INSERT INTO notes(path, note_id, kind, title, owner) VALUES ('Papers/p1.md', 'n-p1', 'paper', '论文1', 'agent')")
        store.db.execute("INSERT INTO spots(id, title, path) VALUES ('s-rag', 'RAG 投毒', 'Spots/RAG 投毒.md')")
        store.db.execute("INSERT INTO links(src_id, dst_title, dst_id) VALUES ('n-p1', 'RAG 投毒', 's-rag')")
        store.db.execute("INSERT INTO skill_runs(skill, ts, ok, steps) VALUES ('a', ?, 1, 3), ('a', ?, 0, 2)",
                         (clock.time(), clock.time()))
    return ids


def test_metric_definitions(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=MON)
    _seed(gw, memory, clock)
    asyncio.run(memory.recall("没有任何记忆的时候"))           # 空召回
    vec = asyncio.run(memory.embedder.embed(["用户在做注入评测"]))[0]
    memory.store.add("fact", "用户在做注入评测", vec=vec)
    asyncio.run(memory.recall("注入评测"))
    asyncio.run(memory.llm.complete([{"role": "user", "content": "工作交接单"}]))
    now = clock.time()
    m = compute_metrics(memory.store.db, since=now - 7 * 86400, until=now + 1)
    assert m["paper_briefs"] == {"pushed": 2, "labeled": 1}
    assert m["paper_precision_at_5"] == 0.4                      # 5 篇里 2 篇正反馈
    assert m["funnel"] == {"pushed": 7, "to_read": 2, "deep_read": 1, "spot": 1}
    assert m["negative_feedback_rate"] == 0.5                    # 4 次反馈里 2 次负面
    assert m["recall"] == {"total": 2, "with_hits": 1} and m["recall_hit_rate"] == 0.5
    assert m["memory_ops"]["ADD"] == 1
    assert m["tokens_total"]["bg"]["calls"] == 1
    assert m["skill_success_rate"] == 0.5
    assert m["tasks"] == {"reading": {"open": 1, "done": 1}} and m["task_completion_rate"] == 0.5
    assert m["recall_sides"] == {"study": 1} and m["recall_mix"] == {"study": 1}
    assert m["side_labels"] == {"auto": 0, "fixed": 0} and m["side_fix_rate"] is None      # 没有自动分类的记忆就不算
    a, b = (memory.store.add("fact", t, source={"side": "auto"}) for t in ("甲", "乙"))
    memory.store.add("fact", "用户手动记的")
    asyncio.run(commands.memory(gw, f"space {a} 生活"))
    m = compute_metrics(memory.store.db, since=now - 7 * 86400, until=now + 1)
    assert m["side_labels"] == {"auto": 2, "fixed": 1} and m["side_fix_rate"] == 0.5


def test_inspect_page_and_text_summary(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=MON)
    _seed(gw, memory, clock)
    asyncio.run(gw.command("/inspect"))
    html = (gw.cfg.home / "inspect.html").read_text(encoding="utf-8")
    assert "运营指标" in html and "论文 precision@5" in html and "40%" in html
    text = asyncio.run(gw.command("/inspect metrics 30"))
    assert "precision@5：40%" in text and "推送 7 → 待读 2 → 深读 1 → spot 1" in text


def test_weekly_snapshot_is_written_once_for_last_week(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=datetime(2026, 12, 4, 9, 0))   # 上周五
    _seed(gw, memory, clock)
    clock.set(datetime(2026, 12, 7, 3, 50))
    start, end, label = week_bounds(clock.now())
    assert label == "2026-W49" and start.day == 30 and end.day == 7
    path = gw.jobs.metrics_snapshot()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["week"] == "2026-W49" and data["funnel"]["pushed"] == 7     # 12-04 和 12-06 两份早报都在 W49
    assert gw.jobs.metrics_snapshot() is None                               # 已有就不覆盖
    assert "metrics-weekly" in gw.scheduler.jobs
    html_cmd = asyncio.run(gw.command("/inspect"))
    assert "已导出" in html_cmd
    assert "2026-W49" in (gw.cfg.home / "inspect.html").read_text(encoding="utf-8")


def test_cli_reads_db_readonly(tmp_path, capsys):
    from eval.metrics import main, open_readonly
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=MON)
    _seed(gw, memory, clock)
    db_path = tmp_path / "memory.db"
    ro = open_readonly(db_path)
    try:
        ro.execute("INSERT INTO kv(key, value) VALUES ('x', '1')")
        raise AssertionError("只读连接不该能写")
    except sqlite3.OperationalError:
        pass
    main(["--db", str(db_path), "--days", "3650", "--json", str(tmp_path / "m.json")])
    assert "precision@5" in capsys.readouterr().out
    assert json.loads((tmp_path / "m.json").read_text(encoding="utf-8"))["funnel"]["deep_read"] == 1
