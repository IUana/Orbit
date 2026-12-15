"""D63 顶会论文池的离线测试：官网解析器、按标题补摘要、入池门槛、新批次 / 存量 / 探索位选篇、
items 表迁移、早报接入、指标、/papers。页面都是按 2026-12 实测结构手写的小片段，不联网。"""
import asyncio
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from helpers import make_gateway, make_memory
from myagent.llm import FakeLLM
from myagent.personal.clock import FakeClock
from myagent.personal.config import Config
from myagent.personal.daily.brief import build_morning_brief
from myagent.personal.daily.rank import _standardize, score_paper
from myagent.personal.daily.sources.arxiv import match_abstract
from myagent.personal.daily.sources.venues import Edition, editions_for, norm_title, parse, parse_ndss_abstract
from myagent.personal.daily.venue_pool import INIT_KEY, VenuePool
from myagent.personal.memory.store import MemoryStore
from myagent.personal.metrics import compute_metrics

KW = ["jailbreak", "prompt injection", "membership inference"]
CAL = {"events": [], "free_hours": 4.0, "max_block_hours": 2.0}


# ---------------- 页面片段 ----------------
def miniconf(venue, year, rows):
    base = f"https://openreview.net/group?id={venue}.cc/{year}/"
    return json.dumps({"count": len(rows), "results": [
        {"name": t, "abstract": a, "sourceurl": base + track, "authors": [{"fullname": "A. Author"}],
         "paper_url": f"https://openreview.net/forum?id={i}", "virtualsite_url": f"/virtual/{year}/poster/{i}"}
        for i, (t, a, track) in enumerate(rows)]})


ACL = """<span class=d-block><strong><a class=align-middle href=/2025.acl-long.0/>Proceedings front matter</a></strong></span>
<strong><a class=align-middle href=/2025.acl-long.1/><span class=acl-fixed-case>J</span>ail<span class=acl-fixed-case>B</span>ench: A Jailbreak Benchmark</a></strong><br>
<div class="card bg-light mb-2 collapse abstract-collapse" id=abstract-2025--acl-long--1><div class="card-body p-3 small">We study jailbreak prompts.</div></div>
<strong><a class=align-middle href=/2025.acl-long.2/>Parsing Trees Quickly</a></strong>
<div class="card" id=abstract-2025--acl-long--2><div class="card-body">About parsing.</div></div>"""

USENIX = """<title>USENIX Security '25 Technical Sessions | USENIX</title>
<article id="node-1" class="node node-paper view-mode-schedule"><h2>
<a href="/conference/usenixsecurity25/presentation/a">Prompt Injection in the Wild</a></h2>
<div class="field field-name-field-paper-people-text"><div><div><p>Ann Lee, <em>MIT</em></p></div></div></div>
<div class="field field-name-field-paper-description-long field-type-text-long"><p>We measure prompt injection attacks.</p></div>
</article>"""

NDSS = """<title>NDSS Symposium 2025 Accepted Papers - NDSS Symposium</title><h1>NDSS Symposium 2025 Accepted Papers</h1>
<h2 class="pt-cv-title"><a href="https://www.ndss-symposium.org/ndss-paper/jb/" class="_self">Jailbreak Detection at Scale</a></h2>
<div class="pt-cv-ctf-display_authors"><div class="pt-cv-ctf-value"><p>Bo Chen (X University)</p></div></div>
<h2 class="pt-cv-title"><a href="https://www.ndss-symposium.org/ndss-paper/fw/" class="_self">Firmware Rehosting</a></h2>"""
NDSS_PAPER = """<div class="paper-data"> <p><strong> <p>Bo Chen (X University)</p> </strong></p>
<p><p>We detect jailbreak prompts at scale.</p></p></div>"""
NDSS_STALE = "<title>NDSS Symposium 2017 Accepted Papers</title><h1>NDSS Symposium 2017 Accepted Papers</h1>"

SP = """<title>IEEE Symposium on Security and Privacy 2025</title>
<div class="list-group-item"><b>Membership Inference on LLMs</b><br />Cara Diaz (Y Lab)</div>
<div class="list-group-item"><b>Kernel Fuzzing Revisited</b><br />Dan Eve (Z Univ)</div>"""

CCS_JSON = json.dumps({"firstCycle": [{"title": "(#18) Jailbreak Defense via Shields", "authors": [{"name": "E F"}],
                                       "url": "https://dl.acm.org/doi/10.1145/1"}], "secondCycle": []})
CCS_TABLE = "<table><tr><th>Title</th><th>Author</th></tr><tr> <td>Prompt Injection Shields</td> <td>G H (U)</td> </tr></table>"
CCS_SCHED = """<li class="schedule-paper"><p class="schedule-paper-title"><span class="schedule-paper-id">(A#777)</span> Jailbreak Forensics</p>
<p class="schedule-authors">I J (V)</p></li>"""

ARXIV = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2501.00001v1</id>
<title>Membership Inference on
  LLMs</title><summary>We run membership inference attacks.</summary></entry></feed>"""


# ---------------- 解析器 ----------------
def test_miniconf_keeps_main_track_dedups_orals_and_drops_journal_tracks():
    text = miniconf("NeurIPS", 2025, [("Jailbreak A", "abs a", "Conference"), ("Jailbreak A", "abs a", "Conference"),
                                      ("Bench B", "abs b", "Datasets_and_Benchmarks_Track"), ("TMLR C", "c", "TMLR")])
    main = parse(Edition("NeurIPS", 2025, "", "miniconf"), text)
    db = parse(Edition("NeurIPS", 2025, "", "miniconf", track="datasets_benchmarks"), text)
    assert [p["title"] for p in main] == ["Jailbreak A"] and main[0]["abstract"] == "abs a"
    assert [p["title"] for p in db] == ["Bench B"]
    # NeurIPS 2026 把 D&B 改名为 Evaluations_and_Datasets_Track
    renamed = miniconf("NeurIPS", 2026, [("Eval Set", "e", "Evaluations_and_Datasets_Track")])
    assert [p["title"] for p in parse(Edition("NeurIPS", 2026, "", "miniconf", track="datasets_benchmarks"), renamed)] \
        == ["Eval Set"]


def test_missing_abstract_is_backfilled_when_site_adds_it(tmp_path):
    """2026 届官网 JSON 摘要先空着：先按标题入池，官网补上摘要后下次刷新更新进池子。"""
    clock = FakeClock(datetime(2026, 12, 10, 9, 0))
    store = MemoryStore(tmp_path / "m.db", clock)
    url = "https://neurips.cc/static/virtual/data/neurips-2026-orals-posters.json"
    filler = [(f"Vision Paper {i}", "", "Conference") for i in range(30)]
    web = FakeWeb({url: miniconf("NeurIPS", 2026, [("Jailbreak Agents", "", "Conference")] + filler)})

    async def no_arxiv(title):
        return None
    pool = VenuePool(store, clock, http=web, arxiv=no_arxiv, sleep=nosleep)
    asyncio.run(pool.refresh(KW))
    assert store.db.execute("SELECT abstract FROM venue_papers").fetchone()[0] == ""
    web.pages[url] = miniconf("NeurIPS", 2026, [("Jailbreak Agents", "We jailbreak agents.", "Conference")] + filler)
    asyncio.run(pool.refresh(KW))
    assert store.db.execute("SELECT abstract FROM venue_papers").fetchone()[0] == "We jailbreak agents."


def test_html_parsers_extract_titles_abstracts_and_links():
    acl = parse(Edition("ACL", 2025, "", "acl"), ACL)
    assert [p["title"] for p in acl] == ["JailBench: A Jailbreak Benchmark", "Parsing Trees Quickly"]   # 前言跳过、大小写标签不拆词
    assert acl[0]["abstract"] == "We study jailbreak prompts." and acl[0]["url"].endswith("/2025.acl-long.1/")
    us = parse(Edition("USENIX Security", 2025, "", "usenix", year_check=True), USENIX)
    assert us[0]["title"] == "Prompt Injection in the Wild" and "prompt injection" in us[0]["abstract"]
    assert us[0]["url"].startswith("https://www.usenix.org/conference/")
    nd = parse(Edition("NDSS", 2025, "", "ndss", year_check=True), NDSS)
    assert [p["title"] for p in nd] == ["Jailbreak Detection at Scale", "Firmware Rehosting"] and nd[0]["abstract"] == ""
    assert parse_ndss_abstract(NDSS_PAPER) == "We detect jailbreak prompts at scale."
    assert [p["title"] for p in parse(Edition("S&P", 2025, "", "sp", year_check=True), SP)] == [
        "Membership Inference on LLMs", "Kernel Fuzzing Revisited"]
    assert parse(Edition("CCS", 2025, "", "ccs_json"), CCS_JSON)[0]["title"] == "Jailbreak Defense via Shields"
    assert parse(Edition("CCS", 2024, "", "ccs_table"), CCS_TABLE)[0]["title"] == "Prompt Injection Shields"
    assert parse(Edition("CCS", 2026, "", "ccs_schedule"), CCS_SCHED)[0]["title"] == "Jailbreak Forensics"


def test_stale_page_with_wrong_year_is_rejected():
    try:
        parse(Edition("NDSS", 2027, "", "ndss", year_check=True), NDSS_STALE)
    except ValueError as e:
        assert "2027" in str(e)
    else:
        raise AssertionError("跳到 2017 年旧页面时必须拒绝")


def test_edition_table_covers_the_ten_chosen_venues():
    venues = {(e.venue, e.track) for group in editions_for(2026) for e in group}
    assert {v for v, _ in venues} == {"NeurIPS", "ICLR", "ICML", "ACL", "EMNLP", "NAACL", "USENIX Security", "NDSS",
                                      "S&P", "CCS"}
    assert ("NeurIPS", "datasets_benchmarks") in venues
    assert not any("findings" in e.url or "workshop" in e.url for group in editions_for(2026) for e in group)


def test_arxiv_abstract_only_matches_same_title():
    assert match_abstract(ARXIV, "Membership Inference on LLMs")[0] == "We run membership inference attacks."
    assert match_abstract(ARXIV, "Membership Inference on Diffusion Models") is None


# ---------------- 论文池 ----------------
class FakeWeb:
    """url -> 文本；没登记的网址抛错（模拟 404）。记录访问过的网址。"""
    def __init__(self, pages):
        self.pages, self.seen = dict(pages), []

    async def __call__(self, url):
        self.seen.append(url)
        if url not in self.pages:
            raise OSError(f"404 {url}")
        return self.pages[url]


def pad(text, n=25, fmt="sp"):
    """官网少于 MIN_PAPERS 篇时当作还没公布；测试页面补一些无关论文凑够数。"""
    if fmt == "sp":
        return text + "".join(f'<div class="list-group-item"><b>Unrelated Systems Paper {i}</b><br />X</div>'
                              for i in range(n))
    raise ValueError(fmt)


def web_2025():
    return FakeWeb({
        "https://neurips.cc/static/virtual/data/neurips-2025-orals-posters.json": miniconf("NeurIPS", 2025, [
            ("Jailbreak Attacks on Agents", "We jailbreak agents.", "Conference")]
            + [(f"Vision Paper {i}", "images", "Conference") for i in range(30)]),
        "https://sp2025.ieee-security.org/accepted-papers.html": pad(SP),
        "https://www.ndss-symposium.org/ndss2025/accepted-papers/": NDSS.replace("</h2>", "</h2>", 1)
        + "".join(f'<h2 class="pt-cv-title"><a href="https://x/{i}">Other Paper {i}</a></h2>' for i in range(25)),
        "https://www.ndss-symposium.org/ndss-paper/jb/": NDSS_PAPER,
    })


async def fake_arxiv(title):
    return ("Preprint abstract about membership inference.", "http://arxiv.org/abs/2501.00001") \
        if "Membership" in title else None


async def nosleep(_):
    pass


def pool_for(store, clock, web):
    return VenuePool(store, clock, http=web, arxiv=fake_arxiv, sleep=nosleep)


def test_refresh_gates_by_keywords_and_fills_missing_abstracts(tmp_path):
    clock = FakeClock(datetime(2025, 12, 10, 9, 0))
    store = MemoryStore(tmp_path / "m.db", clock)
    web = web_2025()
    res = asyncio.run(pool_for(store, clock, web).refresh(KW))
    rows = {r["title"]: dict(r) for r in store.db.execute("SELECT * FROM venue_papers")}
    assert set(rows) == {"Jailbreak Attacks on Agents", "Membership Inference on LLMs", "Jailbreak Detection at Scale"}
    assert rows["Membership Inference on LLMs"]["abstract"].startswith("Preprint")           # S&P 靠 arXiv 补
    assert rows["Membership Inference on LLMs"]["url"] == "http://arxiv.org/abs/2501.00001"
    assert rows["Jailbreak Detection at Scale"]["abstract"] == "We detect jailbreak prompts at scale."   # NDSS 单篇页
    assert store.kv_get(INIT_KEY) is not None
    eds = {e["id"]: e for e in res["editions"]}
    assert eds["NeurIPS:2025:main"]["status"] == "ok" and eds["NeurIPS:2025:main"]["matched"] == 1
    assert eds["ICLR:2025:main"]["status"].startswith("error")
    # 第二次刷新：往年（2024）成功过的不再取；今年的照常重取，已入池的不重复
    asyncio.run(pool_for(store, clock, web).refresh(KW))
    assert store.db.execute("SELECT COUNT(*) FROM venue_papers").fetchone()[0] == 3


def _seed(store, rows):
    with store.db:
        for key, venue, year, title, abstract, first_seen in rows:
            store.db.execute("INSERT INTO venue_papers(key, venue, year, track, title, norm_title, url, abstract,"
                             " authors, first_seen) VALUES (?, ?, ?, 'main', ?, ?, 'https://x', ?, '', ?)",
                             (key, venue, year, title, norm_title(title), abstract, first_seen))


def test_select_today_new_batch_first_then_backlog_and_stable_within_day(tmp_path):
    clock = FakeClock(datetime(2026, 12, 11, 7, 0))      # toordinal % 3 != 0：不是探索日
    assert clock.now().toordinal() % 3 != 0
    store = MemoryStore(tmp_path / "m.db", clock)
    now = clock.time()
    store.kv_set(INIT_KEY, now - 20 * 86400)
    _seed(store, [("a", "ICLR", 2024, "Old Jailbreak Study", "jailbreak", now - 40 * 86400),
                  ("b", "ACL", 2025, "Prompt Injection Benchmark", "prompt injection", now - 40 * 86400),
                  ("c", "NeurIPS", 2026, "New Jailbreak Attack", "jailbreak", now - 2 * 86400),
                  ("d", "NeurIPS", 2026, "New Prompt Injection Defense", "prompt injection", now - 2 * 86400),
                  ("e", "NeurIPS", 2026, "New Membership Inference", "membership inference", now - 2 * 86400),
                  ("f", "ICLR", 2026, "Stale New Jailbreak", "jailbreak", now - 45 * 86400)])   # 超过 30 天：算存量
    pool = VenuePool(store, clock)
    picks = asyncio.run(pool.select_today(keywords=KW, mode="keyword"))
    slots = [p["extra"]["slot"] for p in picks]
    assert len(picks) == 3 and slots.count("new") == 2 and slots[-1] == "backlog"
    assert all(p["extra"]["venue"] == "NeurIPS" for p in picks[:2])
    again = asyncio.run(pool.select_today(keywords=KW, mode="keyword"))
    assert [p["ext_id"] for p in again] == [p["ext_id"] for p in picks]      # 同一天重复生成早报，推同一批
    clock.advance(days=1)
    nxt = asyncio.run(pool.select_today(keywords=KW, mode="keyword"))
    assert not {p["ext_id"] for p in nxt} & {p["ext_id"] for p in picks}    # 推过的不再推


def test_initial_build_is_all_backlog_and_explore_day_uses_random_slot(tmp_path):
    clock = FakeClock(datetime(2026, 12, 12, 7, 0))
    assert clock.now().toordinal() % 3 == 0              # 探索日
    store = MemoryStore(tmp_path / "m.db", clock)
    now = clock.time()
    _seed(store, [(f"k{i}", "ICML", 2026, f"Jailbreak Paper {i}", "jailbreak", now) for i in range(10)])
    store.kv_set(INIT_KEY, now)                          # 初始化那一次入池的全部算存量
    picks = asyncio.run(VenuePool(store, clock).select_today(keywords=KW, mode="keyword"))
    assert [p["extra"]["slot"] for p in picks] == ["backlog", "backlog", "explore"]


def test_already_pushed_arxiv_preprint_is_not_pushed_again(tmp_path):
    clock = FakeClock(datetime(2026, 12, 11, 7, 0))
    store = MemoryStore(tmp_path / "m.db", clock)
    store.save_brief("2026-11-01", "morning", {"items": [{"id": 1, "source": "arxiv", "title": "JailBench: A Jailbreak Benchmark"}]}, "x")
    _seed(store, [("a", "ACL", 2025, "JailBench: a jailbreak benchmark", "jailbreak", 0.0),
                  ("b", "ACL", 2025, "Another Jailbreak Paper", "jailbreak", 0.0)])
    store.kv_set(INIT_KEY, 1.0)
    picks = asyncio.run(VenuePool(store, clock).select_today(keywords=KW, mode="keyword", explore_every=0))
    assert [p["title"] for p in picks] == ["Another Jailbreak Paper"]


def test_arxiv_negative_feedback_does_not_penalize_venue_papers(tmp_path):
    """arXiv 时期的“不感兴趣”不进画像（用户 12-10 决定）：和它话题相近的顶会论文不被压下去。"""
    clock = FakeClock(datetime(2026, 12, 11, 7, 0))
    store = MemoryStore(tmp_path / "m.db", clock)
    neg = store.upsert_item(source="arxiv", ext_id="2501.1", url="", title="graph neural chemistry molecules jailbreak",
                            published=0.0, fetched_at=0.0)
    store.record_feedback(neg, "not_interested")
    _seed(store, [("a", "ICML", 2025, "Jailbreak graph neural chemistry molecules", "", 2.0),
                  ("b", "ICML", 2025, "Unrelated Robotics Work", "", 1.0)])
    store.kv_set(INIT_KEY, 10.0)
    picks = asyncio.run(VenuePool(store, clock).select_today(keywords=KW, mode="lexical", per_day=1, explore_every=0))
    assert picks[0]["ext_id"] == "a"


# ---------------- 排序修复 ----------------
def test_feedback_term_is_averaged_and_vector_scores_standardized():
    item = {"id": None, "title": "prompt injection defense", "quarantined_json": {}, "body": ""}
    fb = [{"item_id": i, "action": "not_interested", "title": "prompt injection defense", "quarantined_json": {}}
          for i in range(200)]
    s = score_paper(item, feedback_rows=fb, security_keywords=[], mode="lexical")
    assert s["lexical_score"] >= -3.0          # 以前 200 条累加会到 −600
    z = _standardize([0.2, 0.3, 0.4])
    assert abs(sum(z)) < 1e-9 and abs(z[2] - 2.0 * 1.2247) < 1e-3
    assert _standardize([0.5]) == [0.0] and _standardize([0.3, 0.3]) == [0.0, 0.0]


# ---------------- 迁移 ----------------
def test_items_migration_adds_venue_and_keeps_ids_and_backup(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE items(id INTEGER PRIMARY KEY AUTOINCREMENT,
      source TEXT CHECK(source IN ('arxiv','x','podcast','blog','rss','mail','cal')),
      ext_id TEXT, url TEXT, title TEXT, published REAL, quarantined_json TEXT, fetched_at REAL, UNIQUE(source, ext_id));
      INSERT INTO items(id, source, ext_id, title) VALUES (7, 'arxiv', 'a', 'old paper');
      CREATE VIEW task_view AS SELECT id FROM items;""")
    db.commit()
    db.close()
    store = MemoryStore(path, FakeClock(datetime(2026, 12, 11, 7, 0)))
    assert store.get_item(7)["title"] == "old paper"
    new_id = store.upsert_item(source="venue", ext_id="NeurIPS:2026:x", url="", title="t", published=0.0, fetched_at=0.0)
    assert new_id == 8
    assert (tmp_path / "old.db.bak-before-d63").is_file()
    assert store.db.execute("SELECT COUNT(*) FROM task_view").fetchone()[0] >= 0
    store.db.close()
    again = MemoryStore(path, FakeClock(datetime(2026, 12, 11, 7, 0)))      # 第二次打开不再迁移
    assert again.get_item(8)["source"] == "venue"
    again.db.close()


# ---------------- 早报、指标、/papers ----------------
def test_morning_brief_uses_venue_pool_and_quarantines_only_picks(tmp_path):
    async def scenario(tmp):
        memory, clock = make_memory(tmp, start=datetime(2026, 12, 11, 7, 30))
        store, cfg = memory.store, Config(home=Path(tmp) / "home")
        now = clock.time()
        store.kv_set(INIT_KEY, now - 20 * 86400)
        _seed(store, [(f"p{i}", "USENIX Security", 2025, f"Prompt Injection Study {i}", "prompt injection", now - 40 * 86400)
                      for i in range(6)]
              + [("n1", "NeurIPS", 2026, "Fresh Jailbreak Benchmark", "jailbreak", now - 86400)])
        calls = []

        def q(messages):
            calls.append(messages[0]["content"])
            return {"category": "paper", "action_needed": False, "due_date": None, "summary": "论文摘要"}
        brief = await build_morning_brief(cfg, store, FakeLLM(), FakeLLM(completions=q), clock, raw_items=[], cal_info=CAL)
        papers = [i for i in brief["items"] if i["source"] == "venue"]
        assert len(papers) == 3 and len(calls) == 3                   # 只有选中的 3 篇过分读器
        assert papers[0]["slot"] == "new" and papers[0]["venue"] == "NeurIPS"
        assert "顶会论文（3 篇）" in brief["text"] and "[NeurIPS 2026 · 新]" in brief["text"]
        assert "arXiv" not in brief["text"]
        card = json.dumps(brief["card"], ensure_ascii=False)
        assert "[NeurIPS 2026 · 新]" in card and "brief_feedback" in card
        store.save_brief(brief["date"], "morning", {"items": brief["items"]}, brief["text"])
        store.record_feedback(papers[0]["id"], "to_read")
        m = compute_metrics(store.db, since=now - 86400, until=now + 86400, tz=clock.now().tzinfo)
        assert m["venue_slots"]["new"] == {"pushed": 1, "labeled": 1, "positive": 1}
        assert m["paper_precision_at_5"] is not None
    asyncio.run(scenario(tmp_path))


def test_empty_pool_brief_says_so_without_arxiv(tmp_path):
    async def scenario(tmp):
        memory, clock = make_memory(tmp, start=datetime(2026, 12, 11, 7, 30))
        cfg = Config(home=Path(tmp) / "home")
        brief = await build_morning_brief(cfg, memory.store, FakeLLM(), FakeLLM(), clock, raw_items=[], cal_info=CAL)
        assert "今天没有可推的顶会论文" in brief["text"] and "/papers" in brief["text"]
    asyncio.run(scenario(tmp_path))


def test_papers_command_status_and_refresh(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=datetime(2025, 12, 10, 9, 0))
    (gw.cfg.home / "sources.toml").write_text('[arxiv]\nkeywords = ["jailbreak", "membership inference"]\n',
                                              encoding="utf-8")
    out = asyncio.run(gw.actions.dispatch("/papers", "refresh"))
    assert "没有接顶会论文池" in out                            # 测试网关不传 factory：不联网
    web = web_2025()
    gw.venue_pool_factory = lambda store, clk: pool_for(store, clk, web)

    async def go():
        msg = await gw.actions.dispatch("/papers", "refresh")
        await gw._venue_refresh
        return msg, await gw.actions.dispatch("/papers", "")
    msg, status = asyncio.run(go())
    assert "后台刷新" in msg
    assert "顶会论文池：3 篇" in status and "NeurIPS 2025（1/31）" in status
    assert any(c == "/papers" for c, _ in __import__("myagent.personal.gateway", fromlist=["COMMANDS"]).COMMANDS)
