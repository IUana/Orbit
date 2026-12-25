"""D76 第一版：桌面端“我的画像”页（只读）。短语截取、学习状态、先练什么、日历空档、谁能看到、协议。全部离线。"""
import asyncio
import json
from datetime import datetime

from helpers import feed_calendar, make_gateway, make_memory, plan_candidates, profile_overview, select_daily_plan
from myagent.extensions.learning import profile as study
from myagent.extensions.life import week
from myagent.personal import profile_view as pv
from myagent.personal.memory.scope import quota
from myagent.extensions.learning import misconceptions as mis
from test_learning_goals import _pass, _setup, _spot

START = datetime(2026, 12, 16, 10, 0)          # 周三
DAY = 86400


def _ics(*events):
    body = "".join(f"BEGIN:VEVENT\nUID:{i}\nSUMMARY:{t}\nLOCATION:秘密地点\nDTSTART{a}\nDTEND{b}\nEND:VEVENT\n"
                   for i, (t, a, b) in enumerate(events))
    return "BEGIN:VCALENDAR\n" + body + "END:VCALENDAR\n"


def _at(day, hhmm):
    return f";TZID=Asia/Shanghai:202612{day}T{hhmm}00"


def test_gist_only_cuts_never_rewrites():
    g = pv.gist("用户是 AI Security 方向研究生（2026-11-02 告知学生身份），主要写 Python。")
    assert g == {"text": "是 AI Security 方向研究生", "date": "2026-11-02", "setup": False}
    assert pv.gist("- 2026-12-12 起重心移到面试八股，目标岗位后端")["text"] == "重心移到面试八股"
    assert pv.gist("2026-11-22 用户自述：近期研究聚焦 PII。其他")["text"] == "近期研究聚焦 PII"
    assert pv.gist("用户的代码在 C:\\Data\\X，用 git")["setup"] and pv.gist("PA_HOME 指向别处")["setup"]
    assert pv.gist("用户体验优先于性能")["text"] == "用户体验优先于性能"
    assert pv.gist("用户的语言分工：**后端用 `C++`**，前端另说")["text"] == "语言分工：后端用 C++"
    long = "讲" * 80
    assert pv.gist(long)["text"] == "讲" * pv.GIST_MAX + "…"
    assert pv.gist("用户设置了每月总预算 2000 元（仅总预算，无分类上限）")["text"] == "设置了每月总预算 2000 元"
    for line in ("用户", "，", "（2026-12-01）", "x"):                   # 截空了也要有东西显示
        assert pv.gist(line)["text"]


def test_core_order_focus_newest_first_setup_last(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    store.set_block("user_profile", "用户的环境变量 PA_HOME 在 D 盘\n用户叫小林\n用户喜欢先听结论", actor="test")
    store.set_block("current_focus", "2026-11-06 旧重心，不做了\n2026-12-12 起新重心，面试", actor="test")
    core = pv.core_lines(store)
    assert [r["text"] for r in core["user_profile"]] == ["叫小林", "喜欢先听结论", "环境变量 PA_HOME 在 D 盘"]
    assert [r["text"] for r in core["current_focus"]] == ["新重心", "旧重心"]
    assert core["user_profile"][0]["full"] == "用户叫小林" and core["user_profile"][0]["id"] == "user_profile:1"


def test_spot_states_and_no_percent_without_answers(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    _setup(store, clock)
    _pass(store, clock, "s0", "s1", "s2", "s3")
    now = clock.time()
    with store.db:
        store.db.execute("UPDATE spots SET last_review = ?, half_life_days = 1 WHERE id = 's1'", (now - 3 * DAY,))
        store.db.execute("UPDATE spots SET level = 1 WHERE id = 's2'")
    m = mis.add_misconception(store, clock, spot_id="s3", text="以为 PPO 不用裁剪", quote="PPO 不需要裁剪吧", source="quiz")
    mis.add_misconception(store, clock, spot_id="s0", text="闲聊里的猜测", quote="是不是这样", source="chat")
    spots = {s["id"]: s for s in profile_overview(store, clock)["study"]["groups"][0]["spots"]}
    assert spots["s3"]["misconceptions"][0]["short"] == "以为 PPO 不用裁剪"
    assert {k: v["state"] for k, v in spots.items()} == {"s0": "ok", "s1": "due", "s2": "learning", "s3": "wrong",
                                                         "s4": "new", "s5": "new"}
    assert spots["s4"]["retention"] is None and spots["s1"]["retention"] == 0.125
    assert spots["s0"]["misconceptions"][0]["status"] == "suspected"       # 闲聊里的只标待确认，不影响达标
    mis.set_status(store, clock, m["id"], "repairing")
    assert not study.spot_detail(store, clock, "s3")["misconceptions"][0]["ready"]
    clock.set(datetime(2026, 12, 17, 11, 0))
    d = study.spot_detail(store, clock, "s3")
    assert d["state"] == "verify" and d["misconceptions"][0]["ready"]


def test_suggestion_is_first_learning_item_of_the_brief(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    assert profile_overview(store, clock)["study"] == {"groups": [], "suggestion": None}
    _setup(store, clock)
    with store.db:                                                      # 截止日占满早报名额，也不影响画像页的建议
        for i in range(3):
            store.db.execute("INSERT INTO reminders(id, text, due_at, origin, status) VALUES (?, '交作业', ?, 'mail', 'open')",
                             (f"r{i}", clock.time() + 3600))
    assert {x["kind"] for x in select_daily_plan(store, clock)} == {"deadline"}
    first = next(c for c in plan_candidates(store, clock) if c["kind"] in study.LEARN_KINDS)
    s = profile_overview(store, clock, plan=plan_candidates(store, clock))["study"]["suggestion"]
    assert s["spot"] == first["ref_id"] == "s0" and s["kind"] == "learn" and s["command"].startswith("给我讲讲「线性代数」")
    assert [r["title"] for r in s["reasons"]] == ["还没学过", "是「弄懂 RLHF」的下一步"]
    _pass(store, clock, "s0")
    mis.add_misconception(store, clock, spot_id="s0", text="以为秩等于行数", quote="秩就是行数", source="quiz")
    s = profile_overview(store, clock, plan=plan_candidates(store, clock))["study"]["suggestion"]
    assert s["command"] == "/测验 线性代数" and s["reasons"][0] == {"title": "有一处误解没改掉", "text": "以为秩等于行数"}
    mis.set_status(store, clock, mis.list_open(store)[0]["id"], "resolved")
    _pass(store, clock, *[f"s{i}" for i in range(6)])
    s = profile_overview(store, clock, plan=plan_candidates(store, clock))["study"]["suggestion"]
    assert s["kind"] == "accept" and s["command"] == "/测验 弄懂 RLHF"


def test_groups_do_not_repeat_spots(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    path, g = _setup(store, clock)
    _spot(store, clock, "x1", "单独的知识点")
    groups = profile_overview(store, clock)["study"]["groups"]
    assert [(x["kind"], x["title"], len(x["spots"])) for x in groups] == [("goal", "弄懂 RLHF", 6), ("other", "其他知识点", 1)]
    assert profile_overview(store, clock, modules={"calendar"})["study"] is None   # 学习模块没开


def test_week_calendar_strips_titles_and_finds_evening_slot():
    now = datetime.fromisoformat("2026-12-22T18:10:00+08:00")
    texts = [_ics(("组会", _at(22, "0900"), _at(22, "1130")), ("约饭", _at(22, "1930"), _at(22, "2030")),
                  ("约饭二", _at(22, "2000"), _at(22, "2100")), ("跨夜", _at(23, "2200"), _at(24, "0200")),
                  ("生日", ";VALUE=DATE:20261224", ";VALUE=DATE:20261225"))]
    days = week.week_calendar(texts, now)
    assert len(days) == 7 and days[0]["busy"] == [[9.0, 11.5], [19.5, 21.0]]       # 重叠的合并
    assert days[0]["slot"] == [21.0, 23.0]                                         # 18:10–19:30 比它短
    assert days[1]["busy"] == [[22.0, 24.0]] and days[2]["busy"] == [[0.0, 2.0]]   # 跨夜的切在各自那天
    assert days[1]["slot"] == [18.0, 22.0] and days[2]["all_day"] == 1 and days[2]["slot"] == [18.0, 23.0]
    dump = json.dumps(days, ensure_ascii=False)
    assert not any(x in dump for x in ("组会", "约饭", "生日", "秘密地点"))
    late = datetime.fromisoformat("2026-12-22T23:20:00+08:00")
    assert week.week_calendar(texts, late)[0]["slot"] is None                         # 已经进安静时段，没有空档
    assert week.week_calendar([_ics()], now, quiet=("00:30", "08:00"))[0]["slot"] == [18.167, 24.0]


def test_longest_free_ignores_scraps():
    assert week.longest_free([[18.0, 22.9]], 18.0, 23.0) is None
    assert week.longest_free([[19.0, 20.0]], 18.0, 21.0) == [18.0, 19.0]              # 一样长取早的
    assert week.longest_free([[10.0, 19.0], [20.5, 23.5]], 18.0, 23.0) == [19.0, 20.5]


def test_visibility_matches_recall_rules(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    for i, sp in enumerate(("study", "life", "life", "global")):
        store.add("fact", f"事实{i}", space=sp)
    v = profile_overview(store, clock)["visibility"]
    rows = {r["name"]: r for r in v["rows"]}
    assert rows["生活记忆"] == {"name": "生活记忆", "count": 2, "how": {"study": "few", "life": "main"}}
    assert rows["通用记忆"]["how"] == {"study": "main", "life": "main"} and rows["通用画像"]["how"]["life"] == "always"
    assert rows["学习画像"]["how"] == {"study": "always", "life": "none"}
    assert rows["知识点和误解"]["how"] == {"study": "main", "life": "none"}
    q = quota("study", memory.recall_k)                                   # 页面写的名额和召回真实用的一致
    assert v["quota"] == {"main": q["main"], "few": q["life"]}


def test_protocol_is_read_only_and_hides_calendar_secrets(tmp_path):
    calls = []

    def fetch(url):
        calls.append(url)
        if len(calls) == 1:
            raise RuntimeError(f"timeout {url}")
        return _ics(("组会", _at(16, "1900"), _at(16, "2000")))
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=START, ext={"CAL_ICS_URLS": "https://cal.example/secret-token.ics"})
    feed_calendar(gw, fetch)
    store = memory.store
    path, g = _setup(store, clock)
    before = store.db.total_changes
    req = lambda **m: asyncio.run(gw.request(m))
    ov = req(type="profile_overview", req=5)
    assert ov["req"] == 5 and ov["calendar"] is True and ov["hour"] == 10.0 and ov["quiet"] == ["23:00", "08:00"]
    json.dumps(ov)                                                                 # 能直接发给前端
    assert req(type="profile_spot", id="s1")["title"] == "概率论"
    assert req(type="profile_spot", id="nope")["type"] == "error" and req(type="profile_x")["type"] == "error"
    bad = req(type="profile_calendar")
    assert bad["error"] == "RuntimeError" and "secret" not in json.dumps(bad) and bad["days"] == []
    ok = req(type="profile_calendar")
    assert ok["days"][0]["busy"] == [[19.0, 20.0]] and "组会" not in json.dumps(ok, ensure_ascii=False)
    req(type="profile_calendar")
    assert len(calls) == 2                                                         # 10 分钟内用缓存；失败不缓存
    clock.advance(seconds=601)
    req(type="profile_calendar")
    assert len(calls) == 3
    assert store.db.total_changes == before and not llm.seen
    gw.cfg.ext["CAL_ICS_URLS"] = ""
    assert req(type="profile_calendar") == {"type": "profile_calendar", "configured": False, "days": []}


def test_slow_calendar_does_not_block_the_connection(tmp_path):
    """日历在下载时，同一条连接上的别的请求照常回；断线后下载任务跟着取消。"""
    from myagent.pa.client import connect
    from test_local_channel import boot, next_of, shutdown

    async def main():
        gw, llm, home, task = await boot(tmp_path, ext={"CAL_ICS_URLS": "https://cal.example/x.ics"})
        gate, started = asyncio.Event(), asyncio.Event()

        async def fetch(url):
            started.set()
            await gate.wait()
            return _ics()
        feed_calendar(gw, fetch)
        c = await connect(home, client="desktop")
        await c.send({"type": "profile_calendar", "req": "a"})
        await asyncio.wait_for(started.wait(), 5)
        await c.send({"type": "someday_new", "req": "n"})                          # 页面比网关新：马上说清楚，不让页面干等
        err = await next_of(c, "error")
        assert err["req"] == "n" and "重启网关" in err["text"]
        await c.send({"type": "profile_overview", "req": "b"})
        assert (await next_of(c, "profile_overview"))["req"] == "b"                 # 日历还没回，它先回了
        gate.set()
        got = await next_of(c, "profile_calendar")
        assert got["req"] == "a" and len(got["days"]) == 7
        gate.clear()
        started.clear()
        gw.clock.advance(seconds=601)          # 缓存过期
        await c.send({"type": "profile_calendar", "req": "c"})
        await asyncio.wait_for(started.wait(), 5)
        pending = next(iter(next(iter(gw.channels["local"].conns.values())).tasks))
        await c.close()
        await asyncio.wait({pending}, timeout=5)
        assert pending.cancelled()
        await shutdown(gw, task)
    asyncio.run(main())
