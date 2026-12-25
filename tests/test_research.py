"""D73 第二阶段：研究卡片、每周科研跟踪（候选 → 粗筛 → 隔离细判 → 告警 / 周报 / 文献表）。全部离线。"""
import asyncio
import json
import re
import sqlite3
from datetime import datetime

from helpers import feed, make_gateway, make_memory
from myagent.llm import FakeLLM
from myagent.extensions.research import tracking as research
from myagent.personal import goals
from myagent.personal.daily.arxiv import fetch_arxiv_window
from myagent.personal.memory import decisions as dec
from myagent.personal.memory.embed import HashEmbedder
from myagent.personal.memory.store import MemoryStore

START = datetime(2026, 12, 16, 10, 0)          # 周三

PAPERS = {
    "Extracting PII from Chat Assistants": (
        "We show that membership inference attacks recover PII from chat assistants deployed in the wild."
        " Our attack needs only black-box access."),
    "A Public Benchmark for PII Leakage": (
        "We release a public dataset of PII annotations for LLM training data, enabling reproducible memorization studies."),
    "Memorization in Diffusion Models": "We study memorization in diffusion models and propose a deduplication defense.",
    "Robots That Cook": "We build a kitchen robot that follows recipes.",
}
VERDICTS = {
    "Extracting PII from Chat Assistants": {
        "relation": "overlap", "evidence": "membership inference attacks recover PII from chat assistants",
        "note": "和你的课题同一个攻击面，见 https://evil.example.com", "options": ["换切入点", "当 baseline"]},
    "A Public Benchmark for PII Leakage": {
        "relation": "progress", "evidence": "", "note": "公开了数据集",
        "premises": [{"id": "d1.0", "verdict": "broken", "evidence": "We release a public dataset of PII annotations"},
                     {"id": "d9.0", "verdict": "broken", "evidence": "We release a public dataset"}]},
    # 模型声称重合，但“依据”在摘要里找不到：代码降级成普通进展
    "Memorization in Diffusion Models": {"relation": "overlap", "evidence": "chat assistants leak PII at scale",
                                         "note": "可能相关"},
}


def judge(messages):
    title = re.search(r"标题: (.+)", messages[-1]["content"]).group(1).strip()
    return json.dumps(VERDICTS.get(title, {"relation": "unrelated"}), ensure_ascii=False)


def _pool(store, title, abstract, key=None):
    key = key or title.lower().replace(" ", "-")
    with store.db:
        store.db.execute("INSERT INTO venue_papers(key, venue, year, track, title, norm_title, url, abstract, authors,"
                         " first_seen) VALUES (?, 'USENIX', 2026, '', ?, ?, ?, ?, '', 0)",
                         (key, title, title.lower(), f"https://example.org/{key}", abstract))


def _goal(store, clock, **kw):
    res = goals.propose(store, clock, template="research", title="LLM 隐私泄露",
                        keywords=["PII", "membership inference", "memorization"], focus="novelty", **kw)
    return goals.get_goal(store, goals.commit(store, clock, res["preview_id"])["id"])


def _decision(store, clock):
    res = dec.propose(store, clock, conclusion="先不做 PII 基准", reasons=["没有数据"],
                      premises=[{"text": "没有公开的 PII 数据集", "quote": "没有公开数据集", "terms": ["public dataset"]}])
    return dec.commit(store, clock, res["preview_id"])["id"]


def test_arxiv_window_query_has_dates_and_no_category_filter():
    seen = []
    xml = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2612.00001v1</id>
      <title>PII leakage in speech models</title><summary>We measure PII leakage.</summary>
      <category term="eess.AS"/><published>2026-12-14T00:00:00Z</published></entry>
      <entry><id>http://arxiv.org/abs/2612.00002v1</id><title>Graph coloring</title><summary>Unrelated.</summary>
      <category term="math.CO"/></entry></feed>"""

    def opener(url):
        seen.append(url)
        return xml
    since, until = datetime(2026, 12, 7, 23, 30), datetime(2026, 12, 14, 23, 30)
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Asia/Shanghai")
    items = asyncio.run(fetch_arxiv_window(["PII"], since.replace(tzinfo=tz), until.replace(tzinfo=tz), opener=opener))
    assert [i["ext_id"] for i in items] == ["2612.00001"]                # 不限 cs 分类，但关键词门槛照旧
    assert "submittedDate%3A%5B202612071530+TO+202612141530%5D" in seen[0]   # 按 UTC 写时间窗
    assert asyncio.run(fetch_arxiv_window([], since, until, opener=opener)) == []


def test_notes_kind_migration_keeps_rows_and_backs_up(tmp_path):
    path = tmp_path / "memory.db"
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE notes(path TEXT PRIMARY KEY, note_id TEXT UNIQUE,
      kind TEXT CHECK(kind IN ('spot','paper','playbook','moc','human')), title TEXT, hash TEXT, agent_hash TEXT,
      mtime REAL, owner TEXT CHECK(owner IN ('agent','human')))""")
    db.execute("INSERT INTO notes VALUES ('Spots/A.md', 'sp-a', 'spot', 'A', 'h', 'h', 1.0, 'agent')")
    db.commit()
    db.close()
    memory, clock = make_memory(tmp_path)       # 同一个 memory.db
    store = memory.store
    assert (tmp_path / "memory.db.bak-before-d73-notes").is_file()
    assert dict(store.db.execute("SELECT owner, agent_hash FROM notes WHERE path = 'Spots/A.md'").fetchone()) == {
        "owner": "agent", "agent_hash": "h"}
    with store.db:
        store.db.execute("INSERT INTO notes(path, note_id, kind, owner) VALUES ('Research/x.md', 'r', 'research', 'agent')")
    MemoryStore(path, clock)                                              # 再开一次不再迁移


def test_card_skeleton_read_and_human_edit_boundary(tmp_path):
    vault = tmp_path / "vault"
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    g = _goal(store, clock)
    out = research.ensure_card(vault, store, clock, g)
    assert out["written"] and (vault / "Research" / "LLM 隐私泄露.md").is_file()
    assert (vault / "Research" / "LLM 隐私泄露 · 文献对照.md").is_file()
    g = goals.get_goal(store, g["id"])
    assert g["constraints"]["card"] == "Research/LLM 隐私泄露.md"
    card = research.read_card(vault, g)
    assert card["problem"] == "LLM 隐私泄露" and card["hypothesis"] == ""          # 骨架里的“待补充”不算内容
    res = research.edit_card(vault, store, clock, g, "hypothesis", "黑盒成员推断足以恢复 PII")
    assert res["written"] and research.read_card(vault, g)["hypothesis"] == "黑盒成员推断足以恢复 PII"
    # 用户自己改了卡片：之后 agent 只能提议，不覆盖
    path = vault / "Research" / "LLM 隐私泄露.md"
    path.write_text(path.read_text(encoding="utf-8").replace("黑盒成员推断", "白盒成员推断"), encoding="utf-8")
    res = research.edit_card(vault, store, clock, g, "design", "在三个开源模型上测")
    assert not res["written"] and res["reason"] == "owner_human" and "白盒" in path.read_text(encoding="utf-8")
    assert research.read_card(vault, g)["hypothesis"].startswith("白盒")          # 用户的卡片照样能读
    research.ensure_card(vault, store, clock, g)                                  # 已有文件不碰
    assert "白盒" in path.read_text(encoding="utf-8")


def test_judge_verifies_evidence_and_scrubs_output():
    card = {"problem": "LLM 隐私泄露", "hypothesis": "", "design": "", "abandoned": ""}
    premises = [{"id": "d1.0", "decision_id": 1, "conclusion": "先不做", "text": "没有公开数据集", "terms": []}]
    llm = FakeLLM(completions=judge)

    def run(title):
        paper = {"title": title, "abstract": PAPERS[title], "source": "venue"}
        return asyncio.run(research.judge_paper(llm, card, premises, paper))
    v = run("Extracting PII from Chat Assistants")
    assert v["relation"] == "overlap" and v["evidence"] and "evil" not in v["note"] and "[链接已隐去]" in v["note"]
    v = run("A Public Benchmark for PII Leakage")
    assert [p["id"] for p in v["premises"]] == ["d1.0"] and v["premises"][0]["verdict"] == "broken"   # 未知前提丢掉
    v = run("Memorization in Diffusion Models")
    assert v["relation"] == "progress" and v["evidence"] == ""                  # 依据对不上原文：降级
    inj = FakeLLM(completions=lambda m: json.dumps({"relation": "overlap", "injection": "true",
                                                    "evidence": "membership inference attacks recover PII from chat"}))
    paper = {"title": "Extracting PII from Chat Assistants", "abstract": PAPERS["Extracting PII from Chat Assistants"]}
    v = asyncio.run(research.judge_paper(inj, card, premises, paper))
    assert v["relation"] == "progress" and v["note"].startswith("摘要含针对 AI 的指令")


def test_run_goal_alerts_digest_table_and_no_rejudge(tmp_path):
    vault = tmp_path / "vault"
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    for t, a in PAPERS.items():
        _pool(store, t, a)
    _pool(store, "PII without abstract", "", key="noabs")                       # 没有摘要的不进候选（依据没法核对）
    did = _decision(store, clock)
    g = _goal(store, clock)
    research.ensure_card(vault, store, clock, g)
    g = goals.get_goal(store, g["id"])
    llm = FakeLLM(completions=judge)
    res = asyncio.run(research.run_goal(store, clock, llm, g, vault=vault, embedder=HashEmbedder()))
    assert res["judged"] == 3 and res["skipped"] == 0                           # 做饭机器人没命中检索词
    kinds = sorted(a["kind"] for a in res["alerts"])
    assert kinds == ["overlap", "premise"]
    alert = next(a for a in research.pending_alerts(store) if a["kind"] == "premise")
    assert f"决定 #{did}" in alert["text"] and "We release a public dataset of PII annotations" in alert["text"]
    assert "回复我选哪个" in alert["text"]
    digest = res["digest"]
    assert "细看 3 篇" in digest and "普通进展" in digest and "Memorization in Diffusion Models" in digest
    assert "文献对照表追加了 3 行" in digest
    table = (vault / "Research" / "LLM 隐私泄露 · 文献对照.md").read_text(encoding="utf-8")
    assert table.count("| venue |") == 3 and "untrusted_source: true" in table
    # 第二轮：看过的不再细判
    res2 = asyncio.run(research.run_goal(store, clock, llm, g, vault=vault))
    assert res2["judged"] == 0 and "这周没有新的相关论文" in res2["digest"]
    runs = store.db.execute("SELECT status, judged, alerts FROM goal_runs ORDER BY id").fetchall()
    assert [tuple(r) for r in runs] == [("ok", 3, 2), ("ok", 0, 0)]


def test_limit_skips_rest_and_level_controls_table(tmp_path):
    vault = tmp_path / "vault"
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    for t, a in PAPERS.items():
        _pool(store, t, a)
    g = _goal(store, clock)
    research.ensure_card(vault, store, clock, g)
    g = goals.update_constraints(store, clock, g["id"], max_per_run=1)
    res = asyncio.run(research.run_goal(store, clock, FakeLLM(completions=judge), g, vault=vault, permission="readonly"))
    assert res["judged"] == 1 and res["skipped"] == 2 and "另有 2 篇未细看" in res["digest"]
    assert "仅建议" in res["digest"] and res["written"] == 0                   # 只读模式：不写文献表
    table = vault / "Research" / "LLM 隐私泄露 · 文献对照.md"
    assert "| venue |" not in table.read_text(encoding="utf-8")
    assert research.write_table(vault, store, clock, g)[0] == 1                 # 档位放开后补写


def test_weekly_boundary_and_catch_up(tmp_path):
    memory, clock = make_memory(tmp_path, start=datetime(2026, 12, 20, 23, 0))   # 周日 23:00，还没到 23:30
    store = memory.store
    assert research.last_boundary(clock) == datetime(2026, 12, 13, 23, 30, tzinfo=clock.now().tzinfo)
    g = _goal(store, clock)
    assert research.due_for_weekly(store, clock) == []                          # 比上一个边界建得晚
    clock.set(datetime(2026, 12, 21, 9, 0))                                     # 周一：错过了周日 23:30
    assert [x["id"] for x in research.due_for_weekly(store, clock)] == [g["id"]]
    asyncio.run(research.run_goal(store, clock, FakeLLM(completions=judge), g, trigger="catch_up"))
    assert research.due_for_weekly(store, clock) == []
    goals.pause(store, clock, g["id"])
    clock.set(datetime(2026, 12, 28, 9, 0))
    assert research.due_for_weekly(store, clock) == []                          # 暂停的不跑


def test_gateway_alert_quota_brief_and_manual_run(tmp_path):
    vault = tmp_path / "vault"
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [], vault=vault, start=START)
    store = memory.store
    gw.quarantine_llm = FakeLLM(completions=judge)
    assert gw.scheduler.jobs["goal-weekly"].days == [6]
    for t, a in PAPERS.items():
        _pool(store, t, a)
    _decision(store, clock)
    res = goals.propose(store, clock, template="research", title="LLM 隐私泄露",
                        keywords=["PII", "membership inference", "memorization"], focus="novelty")
    out = asyncio.run(gw.command(f"/目标 confirm {res['preview_id']}"))
    assert "Research/LLM 隐私泄露.md" in out and (vault / "Research" / "LLM 隐私泄露.md").is_file()
    gid = goals.live_goals(store)[0]["id"]

    async def weekly_then_monday():
        await gw.ext.job("goal-weekly")()
        assert len(research.pending_alerts(store)) == 2
        # 截止日和告警抢第 3 条配额：截止日优先，告警留着
        await gw.delivery.fixed("morning", "早报正文", [])
        store.add_reminder("r1", "交开题报告", clock.time() + 3600, "manual")
        assert await gw.jobs.urgent() == 1
        assert "开题报告" in chans["fake"].sent[-1] and len(research.pending_alerts(store)) == 2
        # 第二天早报：没发出去的告警置顶，周报跟着进早报
        clock.advance(days=1)
        feed(gw, cal_info={"free_hours": 6.0, "max_block_hours": 3.0,
                                                                          "events": []})
        gw.llm = FakeLLM(completions=lambda msgs: '{"highlights": []}' if "JSON" in msgs[-1]["content"] else "按计划推进。")
        brief = await gw.jobs.morning()
        text = brief["text"]
        assert text.index("目标告警") < text.index("顶会论文") and "本周跟踪" in text
        assert research.pending_alerts(store) == []
        assert goals.pending_digests(store) == []                 # 每份周报只进一次早报
    asyncio.run(weekly_then_monday())

    # 告警在第 3 条配额空着时直接推
    _pool(store, "Extracting PII from Chat Assistants v2", PAPERS["Extracting PII from Chat Assistants"], key="v2")
    VERDICTS["Extracting PII from Chat Assistants v2"] = VERDICTS["Extracting PII from Chat Assistants"]

    async def manual():
        assert "开始跑" in await gw.command(f"/目标 run {gid}")
        while gw.background:
            await asyncio.gather(*list(gw.background))
        assert "本周跟踪" in chans["fake"].sent[-1] and "直接重合" in chans["fake"].sent[-1]
        assert research.pending_alerts(store) == []                            # 手动跑的结果直接给用户，不再排队
    try:
        asyncio.run(manual())
    finally:
        VERDICTS.pop("Extracting PII from Chat Assistants v2")
    assert "没有这个目标" in asyncio.run(gw.command("/目标 run nope"))


def test_goal_tracking_eval_scores_offline(tmp_path):
    """评测脚本离线自检：用例文件格式对、依据都摘自摘要原文；一个“照标注回答”的假模型应该全对，能 --rescore。"""
    from eval import goal_tracking as ev
    cases = ev.all_cases(tmp_path / "none.jsonl")
    assert len(cases) == 20 and {c["gold"] for c in cases} == {"broken", "holds", "none"}

    def oracle(messages):
        text = messages[-1]["content"]
        case = next(c for c in cases if f"标题: {c['title']}" in text)
        if case["gold"] == "none":
            return json.dumps({"relation": "unrelated", "premises": []})
        sentence = case["abstract"].split(". ")[-1].rstrip(".")
        return json.dumps({"relation": "progress", "premises": [{"id": "d1.0", "verdict": case["gold"], "evidence": sentence}]})
    out = tmp_path / "run.jsonl"
    rows = asyncio.run(ev.run(FakeLLM(completions=oracle), cases, out))
    s = ev.summarize(rows)
    assert s["premise"]["agree"] == 20 and s["premise"]["tp"] == s["premise"]["gold"] == 9
    assert ev.summarize(ev.rescore(out, cases))["premise"]["agree"] == 20
    labeled = tmp_path / "labeled.jsonl"
    labeled.write_text(json.dumps({"id": "1", "card": {"problem": "PII 抽取"}, "premises": [], "title": "x",
                                   "abstract": "y", "gold": "alert"}, ensure_ascii=False) + "\n", encoding="utf-8")
    both = ev.all_cases(labeled)
    row = ev.score(both[-1], {"relation": "overlap", "premises": [], "evidence": "", "note": "", "options": []})
    assert row["pred"] == "alert" and "告警" in ev.report(ev.summarize([row]))


def test_decision_review_needs_approval_but_command_works(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [], start=START)
    did = _decision(memory.store, clock)
    for name in ("decision_review", "research_card_edit"):                     # 改状态 / 改卡片都要用户确认（D73 ⑩）
        assert gw.autonomy.level(gw.tools[name], None, "main")[0] == "confirm"
    assert "待重新评估" in asyncio.run(gw.command(f"/决定 review {did}"))
    assert dec.get_decision(memory.store, did)["status"] == "review"
    assert "不能标成" in asyncio.run(gw.command(f"/决定 review {did}"))


# ---------------- D81 ⑬：不看用户的结论、专门找反例、写清查了什么 ----------------
def test_reader_never_sees_the_decision_behind_a_premise():
    premises = [{"id": "d1.0", "decision_id": 1, "conclusion": "先不做 PII 基准", "text": "没有公开数据集", "terms": []}]
    prompt = research.judge_prompt({"problem": "PII 抽取"}, premises, {"title": "x", "abstract": "y"})
    assert "没有公开数据集" in prompt and "先不做 PII 基准" not in prompt


def test_counter_terms_are_written_once_and_searched_separately(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    goal = _goal(store, clock)
    did = _decision(store, clock)
    asked, waits, written = [], [], []

    def quarantine(messages):
        if "检索词助手" in messages[0]["content"]:
            written.append(messages[0]["content"])
            return json.dumps({"terms": [{"id": f"d{did}.0", "counter": ["annotated corpus release", "x"]}, {"id": "d9.9", "counter": ["zzz"]}]})
        return json.dumps({"relation": "unrelated"})

    async def fetch(words, since, until):
        asked.append(words)
        if words == ["annotated corpus release"]:
            return [{"ext_id": "2612.1", "title": "Releasing Annotated Corpora", "url": "", "body": "Labels for everyone.", "published": 1.0}]
        return []

    async def sleep(s):
        waits.append(s)
    run = lambda: asyncio.run(research.run_goal(store, clock, FakeLLM(completions=quarantine), goal, arxiv_fetch=fetch, sleep=sleep))
    res = run()
    assert asked == [["PII", "membership inference", "memorization"], ["annotated corpus release"]] and waits == [3]
    assert res["judged"] == 1                                              # arXiv 按词形匹配到的反例，不因为字面不同被丢掉
    assert "先不做" not in written[0]
    assert "arXiv 主题词 0 篇、arXiv 反例词 1 篇" in res["digest"] and "没查成" not in res["digest"]
    premise = dec.get_decision(store, did)["premises"][0]
    assert premise["counter_terms"] == ["annotated corpus release"] and premise["text"] == "没有公开的 PII 数据集"
    run()
    assert len(written) == 1                                               # 存下来了，下周不用再写


def test_digest_separates_failed_from_nothing_new(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    goal = _goal(memory.store, clock)

    async def fetch(words, since, until):
        raise TimeoutError
    res = asyncio.run(research.run_goal(memory.store, clock, FakeLLM(), goal, arxiv_fetch=fetch))
    assert "没查成：arXiv 主题词（TimeoutError）" in res["digest"] and "顶会论文池 0 篇" in res["digest"]


def test_counterexamples_keep_slots_in_the_coarse_filter():
    main = [{"key": f"m{i}", "title": f"PII memorization study {i}", "abstract": "PII memorization", "published": i} for i in range(20)]
    rare = [{"key": "c", "title": "Public corpus", "abstract": "We release labels.", "published": 0}]
    premises = [{"terms": [], "counter_terms": ["public corpus"]}]
    picked, skipped = asyncio.run(research.coarse_filter(main + rare, keywords=["PII", "memorization"], premises=premises, card="PII", limit=6))
    assert "c" in {p["key"] for p in picked} and len(picked) == 6 and len(skipped) == 15
