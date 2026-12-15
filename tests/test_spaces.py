"""D40 / 不变量 11：学习 / 生活 / 差旅三个记忆空间。当前空间由代码从会话日志推导，召回只看当前空间 + global。"""
import asyncio
import sqlite3
from datetime import datetime

from helpers import Router, call, make_gateway, make_memory, say
from myagent.personal.clock import FakeClock
from myagent.personal.memory.store import MemoryStore


def _add(memory, text, space, kind="fact"):
    async def run():
        vec = (await memory.embedder.embed([text]))[0]
        return memory.store.add(kind, text, vec=vec, space=space)
    return asyncio.run(run())


def test_switch_is_logged_and_recall_is_isolated(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, [])
    s = _add(memory, "用户的论文评测用 Inspect AI", "study")
    life = _add(memory, "用户的房租每月 3000 元", "life")
    assert gw.current_space() == "study"
    assert "已切换到生活空间" in asyncio.run(gw.command("/space 生活"))
    ev = [e for e in gw.main_agent().session.events if e["type"] == "space_switch"]
    assert ev[-1]["space"] == "life" and ev[-1]["previous"] == "study"       # 切换写进会话日志
    assert memory.store.events(1)[0]["op"] == "SPACE_SWITCH"
    block = asyncio.run(memory.recall("用户的房租和论文评测"))
    assert 'space="生活"' in block and "3000" in block and "Inspect AI" not in block
    # 设成 global 之后各空间都可见
    asyncio.run(gw.command(f"/memory space f{s} global"))
    assert "Inspect AI" in asyncio.run(memory.recall("用户的房租和论文评测"))
    assert "已经在生活空间" in asyncio.run(gw.command("/space 生活"))
    assert "空间只有" in asyncio.run(gw.command("/space 私密"))
    assert "▶ 生活" in asyncio.run(gw.command("/space"))
    assert life


def test_extracted_facts_inherit_space_and_new_session_resets(tmp_path):
    router = Router(extract=[{"facts": [{"text": "用户每周六去超市采购"}]}])
    gw, llm, memory, clock, _ = make_gateway(tmp_path, ["好的"], router)
    asyncio.run(gw.command("/space 生活"))
    asyncio.run(say(gw, "我每周六去超市采购"))
    fact = memory.store.select(("fact",))[0]
    assert fact["text"] == "用户每周六去超市采购" and fact["space"] == "life"
    clock.advance(minutes=1)          # 新会话文件名按秒取时间
    asyncio.run(gw.command("/new"))
    asyncio.run(memory.drain())
    assert gw.current_space() == "study"
    eps = memory.store.select(("episode",))
    assert all(e["space"] == "life" for e in eps)      # 旧会话的 episode 留在它所在的空间


def test_cross_space_search_needs_approval(tmp_path):
    script = [
        {"tool_calls": [call("c1", "memory_search", query="论文评测")]},
        {"tool_calls": [call("c2", "memory_search", query="论文评测", space="学习")]},
        "完成",
        {"tool_calls": [call("c3", "memory_search", query="论文评测", space="学习")]},
        "完成",
    ]
    gw, llm, memory, *_ = make_gateway(tmp_path, script, approvals=["deny", "once"])
    _add(memory, "用户的论文评测用 Inspect AI", "study")
    asyncio.run(gw.command("/space 生活"))
    asyncio.run(say(gw, "查一下"))
    same_space, denied = llm.seen[1][-1]["content"], llm.seen[2][-1]["content"]
    assert "Inspect AI" not in same_space            # 默认只查当前空间
    assert "拒绝" in denied                           # 跨空间要审批
    asyncio.run(say(gw, "再查一下学习空间"))
    assert "Inspect AI" in llm.seen[4][-1]["content"]   # 批准之后能查到
    assert "跨空间检索" in asyncio.run(gw.command("/autonomy"))


def test_implied_switch_by_commands(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, [])
    asyncio.run(gw.command("/记账 35 午饭"))
    assert gw.current_space() == "life"
    asyncio.run(gw.command("/复盘"))
    assert gw.current_space() == "study"
    asyncio.run(gw.command("/space 差旅"))
    asyncio.run(gw.command("/记账 60 打车"))          # 差旅里记账保持差旅，账目归到差旅
    assert gw.current_space() == "travel"
    spaces = [r[0] for r in memory.store.db.execute("SELECT space FROM ledger ORDER BY id")]
    assert spaces == ["life", "travel"]


def test_reflection_goes_to_majority_evidence_space(tmp_path):
    router = Router(questions=[{"questions": ["用户的生活习惯？"]}],
                    insights=[{"insights": [{"text": "用户周末集中处理生活琐事", "evidence": [0, 1]}]}])
    memory, _ = make_memory(tmp_path, router)
    for i in range(5):
        _add(memory, f"用户周六在处理生活琐事{i}", "life")
    ids = asyncio.run(memory.reflect(force=True))
    assert memory.store.get(ids[0])["space"] == "life"


def test_old_db_is_migrated_to_study(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE memories(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, text TEXT NOT NULL,
      importance REAL NOT NULL DEFAULT 5, created_at REAL NOT NULL, last_access REAL NOT NULL, valid_from REAL NOT NULL,
      valid_to REAL, superseded_by INTEGER, source TEXT NOT NULL DEFAULT '{}', evidence TEXT NOT NULL DEFAULT '[]',
      embedding BLOB);
    CREATE TABLE recalls(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, query TEXT NOT NULL, results TEXT NOT NULL);
    CREATE TABLE reminders(id TEXT PRIMARY KEY, text TEXT, due_at REAL, origin TEXT, status TEXT);
    CREATE TABLE reading_queue(item_id INTEGER PRIMARY KEY, added_at REAL, status TEXT, note_path TEXT);
    INSERT INTO memories(kind, text, created_at, last_access, valid_from) VALUES ('fact', '老事实', 1, 1, 1);
    """)
    db.commit()
    db.close()
    store = MemoryStore(path, FakeClock(datetime(2026, 12, 7, 9, 0)))
    assert store.get(1)["space"] == "study"
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(reminders)")}
    assert "space" in cols
    assert store.db.execute("SELECT COUNT(*) FROM task_view").fetchone()[0] == 0
