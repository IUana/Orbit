"""D79 / 不变量 11：一个对话，记忆分学习 / 生活 / 通用。分类后台标，召回每句话由代码判断主次：分主次，不隔断。"""
import asyncio
import sqlite3
from datetime import datetime

from helpers import Router, call, make_gateway, make_memory, say
from myagent.personal.clock import FakeClock
from myagent.personal.memory.scope import BOTH, label_of, lead_of, quota, space_of_tools
from myagent.personal.memory.store import MemoryStore


def _add(memory, text, space, kind="fact"):
    async def run():
        vec = (await memory.embedder.embed([text]))[0]
        return memory.store.add(kind, text, vec=vec, space=space)
    return asyncio.run(run())


def _study_and_life(memory, n=10):
    for i in range(n):
        _add(memory, f"用户的论文评测实验第{i}组用 Inspect AI", "study")
        _add(memory, f"用户的房租水电账单第{i}笔交给房东", "life")
    _add(memory, "用户希望回答先给结论", "global")


def test_lead_and_quota_rules():
    assert lead_of({"study": 0.7, "life": 0.4}, 0.3) == "study"
    assert lead_of({"study": 0.5, "life": 0.62}, 0.3) == "life"
    assert lead_of({"study": 0.5, "life": 0.52}, 0.3) == BOTH           # 差不多：两边都带
    assert lead_of({"study": 0.2, "life": 0.1}, 0.3) is None and lead_of({}, 0.0) is None
    assert quota("study", 8) == {"main": 6, "life": 2} and quota("life", 8) == {"main": 6, "study": 2}
    assert quota(BOTH, 8) == quota(None, 8) == {"study": 4, "life": 4, "global": 2}
    assert label_of("差旅") == "life" and label_of("学习") == "study"
    assert label_of(None) == label_of("不知道") == "global"             # 认不出就算通用：两边都带得到


def test_extension_tools_bring_their_own_side(tmp_path):
    """D83：哪个工具属于哪边由扩展登记，不写死在底座的表里。"""
    gw, _, memory, *_ = make_gateway(tmp_path, [])
    space = memory.tool_space
    assert space_of_tools({"ledger_add", "web_search"}, space) == "life" and space_of_tools({"quiz_grade"}, space) == "study"
    assert space_of_tools({"ledger_add", "quiz_grade"}, space) is None and space_of_tools(set(), space) is None
    assert space_of_tools({"travel_plan", "web_search"}, memory.tool_space) == "life"
    assert space_of_tools({"travel_plan", "quiz_grade"}, memory.tool_space) is None


def test_recall_picks_the_main_side_and_groups_by_side(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, [])
    _study_and_life(memory)
    block = asyncio.run(memory.recall("论文评测实验 Inspect AI"))
    rec = memory.store.recalls(1)[0]
    by = [h["space"] for h in rec["results"]]
    assert memory.last_lead == "study" and rec["space"] == "lead:study"
    assert by.count("life") <= 2 and by.count("study") >= 5 and len(by) <= 8
    assert "【学习记忆】" in block and "Inspect AI" in block and "space=" not in block
    asyncio.run(memory.recall("房租水电账单交给房东"))
    by = [h["space"] for h in memory.store.recalls(1)[0]["results"]]
    assert memory.last_lead == "life" and by.count("study") <= 2 and by.count("life") >= 5
    # 两边都提到：各带一些
    a, b = asyncio.run(memory.embedder.embed(["用户的论文评测实验第0组用 Inspect AI", "用户的房租水电账单第0笔交给房东"]))

    class Mixed:                                                         # 正好在两边中间的一句话
        async def embed(self, texts):
            m = a + b
            return [m / (m @ m) ** 0.5]
    memory.retriever.embedder = Mixed()
    block = asyncio.run(memory.recall("论文评测和房租"))
    assert memory.last_lead == BOTH and "【学习记忆】" in block and "【生活记忆】" in block
    assert not llm.seen                                                  # 不变量 6：判断主次不调模型


def test_changing_a_label_takes_effect_on_the_next_message(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, [])
    fid = _add(memory, "用户每周三下午开组会", "life")                      # 标错了
    asyncio.run(memory.recall("每周三下午开组会"))
    assert memory.last_lead == "life"
    assert "移到学习" in asyncio.run(gw.command(f"/memory space f{fid} 学习"))
    asyncio.run(memory.recall("每周三下午开组会"))
    assert memory.last_lead == "study"


def test_side_profile_follows_the_message_and_stays_out_of_system_prompt(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, ["好", "好"])
    _study_and_life(memory)
    memory.store.set_block("study_profile", "先给直觉再推公式", actor="test")
    memory.store.set_block("life_profile", "每月总花费控制在 2000 元", actor="test")
    asyncio.run(say(gw, "论文评测实验 Inspect AI"))
    asyncio.run(say(gw, "房租水电账单交给房东"))
    first, second = (next(m["content"] for m in reversed(seen) if m["role"] == "user") for seen in llm.seen)
    assert "先给直觉再推公式" in first and "2000 元" not in first
    assert "2000 元" in second and "先给直觉再推公式" not in second
    prompt = gw.system_prompt()                                         # 不变量 2：system prompt 不随这句话变
    assert "先给直觉再推公式" not in prompt and "2000 元" not in prompt and "study_profile" in prompt


def test_extraction_labels_each_fact_without_an_extra_call(tmp_path):
    router = Router(extract=[{"facts": [{"text": "用户每周六去超市采购", "space": "生活"},
                                        {"text": "用户在准备后端面试", "space": "学习"},
                                        {"text": "用户希望被叫做小林"}]}])
    gw, llm, memory, clock, _ = make_gateway(tmp_path, ["好的"], router)
    asyncio.run(say(gw, "我每周六去超市采购，最近在准备后端面试，叫我小林"))
    got = {f["text"]: f["space"] for f in memory.store.select(("fact",))}
    assert got == {"用户每周六去超市采购": "life", "用户在准备后端面试": "study", "用户希望被叫做小林": "global"}
    assert len(router.calls["extract"]) == 1


def test_tool_decides_the_side_of_that_turn(tmp_path):
    router = Router(extract=[{"facts": [{"text": "用户坐高铁喜欢靠窗", "space": "学习"}]}])
    gw, llm, memory, *_ = make_gateway(tmp_path, [], router)
    from myagent.personal.memory.facts import extract_facts
    asyncio.run(extract_facts(memory.llm, memory.store, memory.retriever, memory.embedder, memory.clock, context=[],
                              user_turns=[{"ts": 1, "text": "我坐高铁喜欢靠窗"}], source={}, space="life"))
    assert memory.store.select(("fact",))[0]["space"] == "life"          # 差旅工具那一轮：代码定，不听模型的


def test_memory_search_covers_both_sides_without_approval(tmp_path):
    script = [{"tool_calls": [call("c1", "memory_search", query="论文评测")]},
              {"tool_calls": [call("c2", "memory_search", query="论文评测", space="生活")]}, "完成"]
    gw, llm, memory, _, chans = make_gateway(tmp_path, script)
    _add(memory, "用户的论文评测用 Inspect AI", "study")
    _add(memory, "用户的房租每月 3000 元", "life")
    asyncio.run(say(gw, "查一下"))
    both, life = llm.seen[1][-1]["content"], llm.seen[2][-1]["content"]
    assert "Inspect AI" in both and "【学习记忆】" in both
    assert "Inspect AI" not in life and "3000" in life                   # 给了 space 就只看那一边
    assert chans["fake"].asked == []


def test_space_command_is_gone_but_answers_old_habits(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    assert "不用切换空间" in asyncio.run(gw.command("/space 生活"))
    assert "/space" not in {c["cmd"] for c in gw.command_catalog()}
    assert "space_switch" not in gw.tools and "space_status" not in gw.tools


def test_ledger_is_always_life(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, [])
    asyncio.run(gw.command("/记账 35 午饭"))
    asyncio.run(gw.command("/复盘"))
    asyncio.run(gw.command("/记账 60 打车"))
    assert [r[0] for r in memory.store.db.execute("SELECT space FROM ledger ORDER BY id")] == ["life", "life"]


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


def test_tone_rule_is_static(tmp_path):
    """D79：语气看这句话。规则写在 system prompt 里，两边一样，不按空间换。"""
    gw, llm, memory, *_ = make_gateway(tmp_path, ["好"])
    before = gw.system_prompt()
    asyncio.run(say(gw, "晚上吃什么"))
    assert "既是学习助理也是生活助理" in before and gw.system_prompt() == before


def test_travel_space_is_merged_into_life(tmp_path):
    """D78：老库里的差旅数据并进生活，先备份；行程关联、召回日志的空间标签一起改，重开不重复迁移。"""
    path = tmp_path / "memory.db"
    clock = FakeClock(datetime(2026, 12, 23, 9, 0))
    store = MemoryStore(path, clock)
    trip, study = store.add("fact", "用户坐高铁喜欢靠窗", space="travel"), store.add("fact", "用户在学 Redis", space="study")
    with store.db:
        store.db.execute("INSERT INTO ledger(ts, amount, currency, category, note, space, trip_id, created_at)"
                         " VALUES (1, 60, 'CNY', '交通', '打车', 'travel', 't1', 1)")
    store.log_recall("座位", [{"id": trip, "kind": "fact", "text": "x", "space": "travel"}], ("travel", "global"))
    store.db.close()

    store = MemoryStore(path, clock)
    assert store.get(trip)["space"] == "life" and store.get(study)["space"] == "study"
    assert tuple(store.db.execute("SELECT space, trip_id FROM ledger").fetchone()) == ("life", "t1")
    rec = store.recalls(1)[0]
    assert rec["space"] == "life,global" and rec["results"][0]["space"] == "life"
    bak = tmp_path / "memory.db.bak-before-d78"
    old = sqlite3.connect(bak)
    assert old.execute("SELECT space FROM memories WHERE id = ?", (trip,)).fetchone()[0] == "travel"
    old.close()
    stamp = bak.stat().st_mtime_ns
    store.db.close()
    MemoryStore(path, clock).db.close()
    assert bak.stat().st_mtime_ns == stamp
