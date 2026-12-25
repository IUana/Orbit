"""D58：差旅 agent。MCP 客户端（白名单 / 缓存 / 只读边界）、数据源裁字段、代码校验与修复、修改行程。全部离线。"""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, datetime

from helpers import OfflineSources, call, make_gateway, plan_for
from myagent.llm import FakeLLM
from myagent.extensions.travel.travel import TravelPlanner, check_plan, open_ranges
from myagent.extensions.travel.travel_sources import Http, SourceError, Trains, geocode, pois, weather
from myagent.extensions.travel.trips import active_trips
from myagent.extensions.travel.mcp_client import MCPClient, MCPError, ServerSpec, load_specs

START = datetime(2026, 12, 7, 10, 0)    # 周一；行程 12-20（周日）起 3 天
G1 = {"code": "G1", "from": "北京南", "to": "上海虹桥", "depart": "06:30", "arrive": "11:24", "duration": "04:54",
      "seats": {"二等座": "有"}, "price": {"二等座": 795.0}}
G3 = {**G1, "code": "G3", "depart": "08:00", "arrive": "12:40"}
G2 = {**G1, "code": "G2", "from": "上海虹桥", "to": "北京南", "depart": "17:00", "arrive": "21:50"}
TRAINS = {("北京", "上海", "2026-12-20"): [G1, G3], ("上海", "北京", "2026-12-22"): [G2]}
MUSEUM = {"name": "上海博物馆", "type": "museum", "opening_hours": "Tu-Su 09:00-17:00; Mo off"}


def _p(**over):
    p = {"start": date(2026, 12, 20), "days": 3, "place": "上海", "origin": "北京", "budget": None,
         "depart": datetime(2026, 12, 20, 8, 0).time(), "purpose": "参加会议"}
    p.update(over)
    return p


def _item(start, end, title, kind="activity", source="建议", place=None, cost=0):
    return {"start": start, "end": end, "title": title, "place": place or title, "kind": kind, "source": source,
            "cost": cost}


def good_plan(**over):
    plan = {"summary": "上海三天", "hotel": {"name": None, "area": "人民广场", "price_per_night": 400, "source": "建议"},
            "outbound": {"train": "G1", "from": "北京南", "to": "上海虹桥", "depart": "06:30", "arrive": "11:24",
                         "seat": "二等座", "price": 795},
            "return": {"train": "G2", "from": "上海虹桥", "to": "北京南", "depart": "17:00", "arrive": "21:50",
                       "seat": "二等座", "price": 795},
            "days": [{"date": "2026-12-20", "items": [_item("06:30", "11:24", "G1 去上海", "transport", "12306"),
                                                      _item("13:00", "15:00", "上海博物馆", source="osm", cost=0)]},
                     {"date": "2026-12-21", "items": [_item("09:00", "10:00", "已有安排", "busy", "calendar"),
                                                      _item("10:30", "17:00", "参加会议", "activity")]},
                     {"date": "2026-12-22", "items": [_item("09:00", "12:00", "外滩"),
                                                      _item("17:00", "21:50", "G2 回北京", "transport", "12306")]}],
            "budget": {"transport": 1590, "hotel": 800, "food": 400, "tickets": 0, "other": 100},
            "notes": [], "packing": ["电脑"]}
    plan.update(over)
    return plan


def _ctx(p=None, busy=None):
    return {"p": p or _p(), "trains": {"2026-12-20": {"G1": G1, "G3": G3}, "2026-12-22": {"G2": G2}},
            "busy": busy if busy is not None else [{"date": "2026-12-21", "start": "09:00", "end": "10:00"}],
            "hours": {"上海博物馆": MUSEUM["opening_hours"]}}


# ---------------- 代码校验 ----------------
def test_check_plan_accepts_good_plan_and_catches_each_violation():
    assert check_plan(good_plan(), _ctx()) == []
    bad = good_plan(outbound={**good_plan()["outbound"], "train": "G9"})
    assert any("G9 不在" in e for e in check_plan(bad, _ctx()))                       # 编出来的车次
    bad = good_plan(outbound={**good_plan()["outbound"], "arrive": "11:00"})
    assert any("到达时刻是 11:24" in e for e in check_plan(bad, _ctx()))
    plan = good_plan()
    plan["days"][0]["items"].append(_item("10:00", "11:00", "早到的午饭", "meal"))
    errs = check_plan(plan, _ctx())
    assert any("早于去程到达 11:24" in e for e in errs) and any("时间重叠" in e for e in errs)
    plan = good_plan()
    plan["days"][2]["items"][0]["end"] = "18:00"
    assert any("晚于返程出发 17:00" in e for e in check_plan(plan, _ctx()))
    plan = good_plan()
    plan["days"][1]["items"][1]["start"] = "09:30"
    assert any("占了日历里已有的时段 09:00–10:00" in e for e in check_plan(plan, _ctx()))
    plan = good_plan()
    plan["days"][1]["items"].append(_item("18:00", "19:00", "上海博物馆", source="osm"))   # 周一闭馆
    assert any("开放时间是" in e for e in check_plan(plan, _ctx()))
    assert any("超过了用户给的 1000" in e for e in check_plan(good_plan(), _ctx(_p(budget=1000))))
    assert any("日期必须依次是" in e for e in check_plan(good_plan(days=good_plan()["days"][:2]), _ctx()))
    no_data = {**_ctx(), "trains": {}}
    assert any("没有查到车次数据" in e for e in check_plan(good_plan(), no_data))       # 没查到就只能填 null
    assert check_plan("不是 JSON 对象", _ctx()) == ["输出必须是一个 JSON 对象"]


def test_transport_budget_cannot_be_underreported():
    """12-12：交通费下限由代码用 12306 票价算，模型把 transport 压低不能骗过预算校验。"""
    low = good_plan(budget={**good_plan()["budget"], "transport": 100})
    errs = check_plan(low, _ctx(_p(budget=2000)))
    assert any("低于所选车次的 12306 票价合计 1590" in e for e in errs)
    # 挑一个查不到票价的席别也不行：按这趟车最便宜的票价算
    no_price_seat = good_plan(outbound={**good_plan()["outbound"], "seat": "无座"}, **{"return": None})
    no_price_seat["budget"]["transport"] = 0
    assert any("票价合计 795" in e for e in check_plan(no_price_seat, _ctx()))       # 只有去程，按 G1 最便宜的 795 算
    # 车次没有票价数据时不设下限；没选车次时也不设
    no_fare = {**_ctx(), "trains": {"2026-12-20": {"G1": {**G1, "price": {}}}, "2026-12-22": {"G2": {**G2, "price": {}}}}}
    assert not any("票价合计" in e for e in check_plan(low, no_fare))
    walk = good_plan(outbound=None, **{"return": None})
    walk["days"][0]["items"] = [_item("13:00", "15:00", "上海博物馆", source="osm")]
    walk["days"][2]["items"] = [_item("09:00", "12:00", "外滩")]
    walk["budget"]["transport"] = 0
    assert check_plan(walk, _ctx()) == []


def test_opening_hours_match_tolerates_annotated_place_names():
    """12-12：地点名写成“上海博物馆（东馆）”“参观上海博物馆”也要能对上 OSM 的开放时间；短名字和反向包含不算。"""
    from myagent.extensions.travel.travel import hours_for, render_plan
    hours = {"上海博物馆": MUSEUM["opening_hours"], "豫园": "09:00-16:30"}
    for place, title in (("上海博物馆（东馆）", "x"), (" 上海 博物馆 ", "x"), ("", "参观上海博物馆"),
                         ("人民广场", "参观上海博物馆")):
        assert hours_for({"place": place, "title": title}, hours) == ("上海博物馆", MUSEUM["opening_hours"])
    assert hours_for({"place": "豫园", "title": ""}, hours) == ("豫园", "09:00-16:30")
    assert hours_for({"place": "豫园商城", "title": "逛豫园商城"}, hours) is None       # 两字名只认完全一致
    assert hours_for({"place": "博物馆", "title": "博物馆"}, hours) is None              # 反向包含不算

    plan = good_plan()
    plan["days"][1]["items"].append(_item("18:00", "19:00", "上海博物馆夜场", source="osm", place="上海博物馆（东馆）"))
    errs = check_plan(plan, _ctx())                                                   # 周一闭馆，以前会静默跳过
    assert any("上海博物馆（东馆） 的开放时间是" in e and "按 OpenStreetMap 的「上海博物馆」" in e for e in errs)
    data = {"status": {}, "trains": _ctx()["trains"], "hours": _ctx()["hours"], "weather": [], "fetched_at": "12-07 10:00"}
    body = render_plan(plan, _p(), data, [])
    assert "上海博物馆（东馆）（OSM，开放时间 Tu-Su 09:00-17:00; Mo off）" in body


def test_opening_hours_parser():
    assert open_ranges("Tu-Su 09:00-17:00; Mo off", 0) == []                     # 周一
    assert open_ranges("Tu-Su 09:00-17:00; Mo off", 6) == [(540, 1020)]
    assert open_ranges("09:00-12:00,13:00-18:00", 2) == [(540, 720), (780, 1080)]
    assert open_ranges("24/7", 3) == [(0, 1440)]
    assert open_ranges("sunrise-sunset", 3) is None                              # 看不懂 = 未知，不拿来卡
    assert open_ranges("Fr-Mo 10:00-16:00", 0) == [(600, 960)]                   # 跨周末的区间


# ---------------- MCP 客户端 ----------------
class FakeServer:
    def __init__(self):
        self.opened, self.calls = 0, []

    def opener(self):
        server = self

        @asynccontextmanager
        async def ctx():
            server.opened += 1

            async def caller(tool, args):
                server.calls.append((tool, args))
                if tool == "query-tickets":
                    return json.dumps({"success": True, "trains": [
                        {"train_no": "G7", "from_station": "北京南", "to_station": "上海虹桥", "start_time": "05:50",
                         "arrive_time": "10:40", "duration": "04:50", "seats": {"second_class": "有"}},
                        {"train_no": "G1", "from_station": "北京南", "to_station": "上海虹桥", "start_time": "06:30",
                         "arrive_time": "11:24", "duration": "04:54", "secret": "x" * 500,
                         "seats": {"business": "2", "second_class": "有", "weird_seat": "1"}}]}, ensure_ascii=False)
                if tool == "query-ticket-price":
                    return json.dumps({"data": [{"train_code": "G1", "prices": {"二等座": "795.0", "商务座": "?"}}]},
                                      ensure_ascii=False)
                raise RuntimeError("unexpected")
            yield caller
        return ctx()


def test_mcp_client_whitelist_cache_and_trimmed_trains(tmp_path):
    clock = [0.0]
    server = FakeServer()
    spec = ServerSpec("train12306", "uvx", ["mcp-server-12306"], tools=("query-tickets", "query-ticket-price"))
    client = MCPClient(spec, tmp_path / "mcp_cwd", opener=server.opener, now=lambda: clock[0])
    trains = Trains(client)

    async def run():
        async with client.connected():                          # 一次规划共用一个连接
            rows = await trains.search("北京", "上海", date(2026, 12, 20), after="06:00")
            again = await trains.search("北京", "上海", date(2026, 12, 20), after="06:00")
        return rows, again
    rows, again = asyncio.run(run())
    assert server.opened == 1 and len(server.calls) == 2         # 第二次命中缓存
    assert rows == again == [{"code": "G1", "from": "北京南", "to": "上海虹桥", "depart": "06:30", "arrive": "11:24",
                              "duration": "04:54", "seats": {"商务座": "2", "二等座": "有"}, "price": {"二等座": 795.0}}]
    clock[0] = 601                                               # 10 分钟后过期，重新查（每次调用各开一次连接）
    asyncio.run(trains.search("北京", "上海", date(2026, 12, 20)))
    assert len(server.calls) == 4 and server.opened == 3
    try:
        asyncio.run(client.call("create-order", {}))
        raise AssertionError("白名单外的工具不能调")
    except MCPError as e:
        assert "白名单" in str(e)


def test_load_specs_filters_write_tools_and_can_disable(tmp_path):
    assert load_specs(None)["train12306"].tools[0] == "query-tickets"
    cfg = tmp_path / "mcp.toml"
    cfg.write_text('[servers.train12306]\ntools = ["query-tickets", "create-order", "pay-ticket"]\n'
                   '[servers.amap]\nurl = "https://example.invalid/mcp"\ntools = ["maps_weather", "taxi_order"]\n',
                   encoding="utf-8")
    specs = load_specs(cfg)
    assert specs["train12306"].tools == ("query-tickets",) and specs["amap"].tools == ("maps_weather",)
    cfg.write_text("[servers.train12306]\nenabled = false\n", encoding="utf-8")
    off = Trains(MCPClient(load_specs(cfg)["train12306"], tmp_path))
    try:
        asyncio.run(off.search("北京", "上海", date(2026, 12, 20)))
        raise AssertionError
    except SourceError as e:
        assert "没有启用" in str(e)


# ---------------- Open-Meteo / OSM ----------------
def test_http_sources_trim_and_degrade():
    def fetch(url, data=None):
        if "geocoding" in url:
            return json.dumps({"results": [{"name": "上海", "admin1": "浙江", "latitude": 29.3, "longitude": 121.0,
                                            "country_code": "TW"},
                                           {"name": "上海", "admin1": "上海市", "latitude": 31.2, "longitude": 121.4,
                                            "country_code": "CN"}]})
        if "forecast" in url:
            return json.dumps({"daily": {"time": ["2026-12-19", "2026-12-20", "2026-12-21"], "weather_code": [0, 61, 999],
                                         "temperature_2m_max": [9, 8, 7], "temperature_2m_min": [3, 4, 2],
                                         "precipitation_probability_max": [0, 70, 10]}})
        return json.dumps({"elements": [
            {"tags": {"name": "某银行大楼", "tourism": "attraction"}},
            {"tags": {"name": "上海博物馆", "name:zh": "上海博物馆", "tourism": "museum", "wikidata": "Q1",
                      "opening_hours": "Tu-Su 09:00-17:00"}},
            {"tags": {"name": "上海博物馆", "tourism": "museum"}},
            {"tags": {"tourism": "attraction"}}]})
    http = Http(fetch)

    async def run():
        geo = await geocode(http, "上海")
        w = await weather(http, geo, date(2026, 12, 20), 2, date(2026, 12, 7))
        rows = await pois(http, geo, "attraction")
        return geo, w, rows
    geo, w, rows = asyncio.run(run())
    assert geo["admin"] == "上海市"                                              # 同名地点优先国内
    assert [x["text"] for x in w] == ["小雨", "未知"] and w[0]["rain"] == 70
    assert [r["name"] for r in rows] == ["上海博物馆", "某银行大楼"]               # 去重，有 wikidata 的排前面
    try:
        asyncio.run(weather(http, geo, date(2026, 12, 30), 2, date(2026, 12, 7)))
        raise AssertionError
    except SourceError as e:
        assert "16 天" in str(e)

    tries = []

    def flaky(url, data=None):
        tries.append(url)
        if len(tries) == 1:
            raise OSError("502 Bad Gateway")
        return fetch(url, data)
    assert asyncio.run(geocode(Http(flaky, retry_delay=0), "上海"))["admin"] == "上海市" and len(tries) == 2

    def broken(url, data=None):
        raise OSError("502 Bad Gateway")
    try:
        asyncio.run(geocode(Http(broken, retry_delay=0), "上海"))
        raise AssertionError
    except SourceError as e:
        assert "OSError" in str(e)


# ---------------- 规划器：查数据 → agent → 校验 / 修复 ----------------
class Clock:
    def __init__(self):
        self.t = START

    def now(self):
        from zoneinfo import ZoneInfo
        return self.t.replace(tzinfo=ZoneInfo("Asia/Shanghai"))

    def time(self):
        return self.now().timestamp()


def test_planner_repairs_until_code_validation_passes(tmp_path):
    first = good_plan(outbound={**good_plan()["outbound"], "train": "G9"})
    first["days"][0]["items"].append(_item("10:00", "10:30", "咖啡", "meal"))
    llm = FakeLLM([json.dumps(first, ensure_ascii=False), json.dumps(good_plan(), ensure_ascii=False)])
    sources = OfflineSources(trains=TRAINS, weather=[{"date": "2026-12-20", "text": "小雨", "tmax": 8, "tmin": 4,
                                                      "rain": 70}],
                             pois={"attraction": [MUSEUM], "hotel": [{"name": "某酒店", "type": "hotel"}]})
    planner = TravelPlanner(llm, sources, tmp_path, Clock())
    busy = [{"date": "2026-12-21", "start": "09:00", "end": "10:00"}]
    res = asyncio.run(planner.plan(_p(), "trip-abc", busy=busy, prefs=["少走路"]))
    assert res["errors"] == [] and res["plan"]["outbound"]["train"] == "G1"
    repair = llm.seen[1][-1]["content"]
    assert "G9 不在" in repair and "早于去程到达" in repair                       # 校验问题原样发回去
    assert ("北京", "上海", "2026-12-20", "07:00") in sources.calls              # 去程按出发时刻前 1 小时起查
    body = res["body"]
    assert "G1 北京南 06:30 → 上海虹桥 11:24" in body and "二等座 795 元" in body and "12306 查询于" in body
    assert "开放时间 Tu-Su 09:00-17:00" in body and "小雨" in body and "航班：未查询" in body
    assert "去程车次：已查询" in body
    assert (tmp_path / "trips" / "trip-abc.jsonl").is_file()                   # 每个行程一份差旅会话
    first_msg = llm.seen[0][1]["content"]
    assert '<travel_data untrusted="true">' in first_msg and "少走路" in first_msg


def test_planner_gives_up_after_two_repairs_with_warnings(tmp_path):
    bad = good_plan(outbound={**good_plan()["outbound"], "train": "G9"})
    llm = FakeLLM([json.dumps(bad, ensure_ascii=False)] * 3)
    planner = TravelPlanner(llm, OfflineSources(trains=TRAINS), tmp_path, Clock())
    res = asyncio.run(planner.plan(_p(), "trip-x", busy=[], prefs=[]))
    assert len(llm.seen) == 3 and res["errors"]                                  # 1 次 + 2 轮修复
    assert "代码校验仍未通过" in res["body"]
    llm = FakeLLM(["这不是 JSON"] * 3)
    try:
        asyncio.run(TravelPlanner(llm, OfflineSources(), tmp_path, Clock()).plan(_p(), "trip-y", busy=[], prefs=[]))
        raise AssertionError
    except ValueError as e:
        assert "没有给出可用的行程" in str(e)


def test_agent_can_query_more_trains_and_they_count_as_known(tmp_path):
    """没给出发地时代码不查火车；agent 自己调 train_search 查到的车次，校验时也算“查到过”。"""
    plan = good_plan(**{"return": None})
    plan["days"][2]["items"] = [_item("09:00", "12:00", "外滩")]
    llm = FakeLLM([{"tool_calls": [call("t1", "train_search", from_city="北京", to_city="上海", date="2026-12-20")]},
                   json.dumps(plan, ensure_ascii=False)])
    sources = OfflineSources(trains=TRAINS)
    events = []
    planner = TravelPlanner(llm, sources, tmp_path, Clock(), on_event=lambda t, d: events.append(t))
    res = asyncio.run(planner.plan(_p(origin=None), "trip-t", busy=[], prefs=[]))
    assert res["errors"] == [] and "去程车次：未查询（没说从哪里出发" in res["body"]
    assert events == ["tool_start", "tool_end"]                                   # 只转发工具事件，不流 JSON 正文


# ---------------- 网关：规划 → 修改 → 确认 ----------------
def _gw(tmp_path, **kw):
    return make_gateway(tmp_path, [], start=START, **kw)


def _pending(memory):
    rows = memory.store.db.execute("SELECT key, value FROM kv WHERE key LIKE 'trip_preview:%'").fetchall()
    return [k.split(":", 1)[1] for k, v in ((r["key"], json.loads(r["value"])) for r in rows) if v["status"] == "pending"]


def test_revise_continues_same_session_and_updates_confirmed_trip(tmp_path):
    travel = FakeLLM(script=plan_for)
    gw, llm, memory, clock, chans = _gw(tmp_path, travel_llm=travel, travel_sources=OfflineSources(trains=TRAINS))
    out = asyncio.run(gw.command("/trip 12-20 从北京去上海 3 天 参加会议 预算 3000"))
    assert "12-20 周日 → 12-22 周二" in out and "用户预算：3000 元" in out
    (pid,) = _pending(memory)
    out = asyncio.run(gw.command(f"/trip revise {pid} 多待一天，想去博物馆"))
    assert "12-20 周日 → 12-23 周三" in out
    (pid2,) = _pending(memory)                                                    # 旧预览作废
    assert pid2 != pid and "想去博物馆" in travel.seen[-1][-1]["content"]
    assert travel.seen[-1][1]["content"] == travel.seen[0][1]["content"]          # 接着同一份差旅会话
    asyncio.run(gw.command(f"/trip confirm {pid2}"))
    (trip,) = active_trips(memory.store)
    assert trip["constraints"]["days"] == 4 and trip["constraints"]["origin"] == "北京"

    res = asyncio.run(gw.tools["travel_revise"].call(trip_id=trip["id"], feedback="改成 2 天"))
    assert "/trip confirm" in res and "不要替用户确认" in res
    (pid3,) = _pending(memory)
    asyncio.run(gw.command(f"/trip confirm {pid3}"))
    (same,) = active_trips(memory.store)                                          # 原地更新，不新建
    assert same["id"] == trip["id"] and same["constraints"]["days"] == 2
    assert "2 天" in (gw.cfg.home / "trips" / f"{trip['id']}.md").read_text(encoding="utf-8")
    assert "找不到行程或预览" in asyncio.run(gw.command("/trip revise nope 换个车"))


def test_mcp_connection_failure_still_produces_plan(tmp_path):
    gw, llm, memory, clock, chans = _gw(tmp_path, travel_sources=OfflineSources(trains=TRAINS,
                                                                                connect_error=RuntimeError("uvx 不在")))
    out = asyncio.run(gw.command("/trip 12-20 从北京去上海 2 天"))
    assert "12306 服务连接失败（RuntimeError）" in out and "/trip confirm" in out
    assert not gw.cfg.ext.get("PA_HOME_CITY")


def test_home_city_is_default_origin(tmp_path):
    sources = OfflineSources(trains=TRAINS)
    gw, *_ = make_gateway(tmp_path, [], start=START, travel_sources=sources, ext={"PA_HOME_CITY": "北京"})
    asyncio.run(gw.command("/trip 12-20 去上海 3 天"))
    assert sources.calls[0][:3] == ("北京", "上海", "2026-12-20") and sources.calls[1][:3] == ("上海", "北京", "2026-12-22")


# ---------------- 12-12：返程时段与酒店参考价 ----------------
def test_return_window_parsing_and_revision():
    from myagent.extensions.travel.trips import parse_request, revise_params
    today = date(2026, 12, 12)
    cases = {"12-20 从北京去上海 3 天 返程 18:00 以后": ("18:00", "24:00"),
             "12-20 8:30 去上海 3 天 最后一天晚上回来": ("18:00", "24:00"),
             "12-20 去上海 3 天 返程下午5点前": ("00:00", "17:00"),
             "12-20 去上海 3 天 回程定在 15点半左右": ("14:30", "17:30"),
             "12-20 去上海 3 天 参加会议": None}
    for text, want in cases.items():
        assert parse_request(text, today)["return_window"] == want, text
    r = parse_request("12-20 8:30 去上海 3 天 最后一天晚上回来", today)
    assert r["depart"].strftime("%H:%M") == "08:30" and r["purpose"] is None      # 返程时刻不会被当成出发时刻
    assert parse_request("12-20 去上海 3 天 返程 16:00 后", today)["depart"].strftime("%H:%M") == "08:00"
    p = revise_params({**_p(), "return_window": None}, "返程改到上午", today)
    assert p["return_window"] == ("06:00", "12:00") and p["days"] == 3


def test_trains_search_window_and_spread(tmp_path):
    """返程不再只取最早的 10 趟：before 截止，spread 在时段里均匀抽样，晚上的车也进候选。"""
    rows = [{"train_no": f"G{100 + i}", "from_station": "上海虹桥", "to_station": "北京南",
             "start_time": f"{6 + i:02d}:00", "arrive_time": f"{11 + i % 13:02d}:00", "seats": {}} for i in range(17)]

    @asynccontextmanager
    async def opener():
        async def caller(tool, args):
            return json.dumps({"success": True, "trains": rows}) if tool == "query-tickets" else json.dumps({"data": []})
        yield caller
    spec = ServerSpec("train12306", "uvx", tools=("query-tickets", "query-ticket-price"))
    trains = Trains(MCPClient(spec, tmp_path, opener=opener))
    early = asyncio.run(trains.search("上海", "北京", date(2026, 12, 22)))
    assert [r["depart"] for r in early][-1] == "15:00"                              # 不抽样：最早的 10 趟
    spread = asyncio.run(trains.search("上海", "北京", date(2026, 12, 22), spread=True))
    assert len(spread) == 10 and spread[0]["depart"] == "06:00" and spread[-1]["depart"] == "22:00"
    window = asyncio.run(trains.search("上海", "北京", date(2026, 12, 22), after="12:00", before="16:00"))
    assert [r["depart"] for r in window] == ["12:00", "13:00", "14:00", "15:00", "16:00"]
    try:
        asyncio.run(trains.search("上海", "北京", date(2026, 12, 22), after="23:00", before="23:30"))
        raise AssertionError
    except SourceError as e:
        assert "23:00–23:30没有" in str(e)


def test_return_query_range_and_window_check(tmp_path):
    sources = OfflineSources(trains=TRAINS)
    planner = TravelPlanner(FakeLLM(), sources, tmp_path, Clock())
    asyncio.run(planner.gather(_p(), busy=[{"date": "2026-12-22", "start": "09:00", "end": "15:00"}]))
    assert sources.calls[1][3] == "15:00" and sources.windows[1] == ("24:00", True)   # 最后一天日历结束后才查返程
    asyncio.run(planner.gather(_p(return_window=("18:00", "24:00")), busy=[]))
    assert sources.calls[3][3] == "18:00"
    asyncio.run(planner.gather(_p(), busy=[]))
    assert sources.calls[5][3] == "00:00" and sources.windows[5] == ("24:00", True)  # 没说：全天抽样，不再是 12:00

    g4 = {**G2, "code": "G4", "depart": "19:00", "arrive": "23:50"}
    ctx = {**_ctx(), "return_window": ("18:00", "24:00")}
    ctx["trains"] = {**ctx["trains"], "2026-12-22": {"G2": G2, "G4": g4}}
    errs = check_plan(good_plan(), ctx)
    assert any("不在要求的返程时段 18:00–24:00" in e and "G4" in e for e in errs)
    ctx["trains"]["2026-12-22"] = {"G2": G2}                                         # 时段里根本没车：不强求
    assert not any("返程时段" in e for e in check_plan(good_plan(), ctx))


def _hctx(**over):
    from myagent.extensions.travel.travel import DEFAULT_HOTEL_BANDS
    h = {"tier": "舒适", "bands": dict(DEFAULT_HOTEL_BANDS), "nights": 2,
         "osm": {"锦江之星（人民广场店）": "2", "和平饭店": "5", "某酒店": None}, "ota": {}}
    h.update(over)
    return h


def test_hotel_name_must_come_from_results_and_price_in_reference_band():
    from myagent.extensions.travel.travel import hotel_check, tier_from_stars, tier_from_text

    def plan(hotel, hotel_budget=800):
        return good_plan(hotel=hotel, budget={**good_plan()["budget"], "hotel": hotel_budget})
    ok = {"name": None, "area": "人民广场", "price_per_night": 400, "source": "建议"}
    errs, info = hotel_check(plan(ok), _hctx())
    assert errs == [] and info == {"kind": "band", "tier": "舒适", "lo": 300, "hi": 650, "price": 400, "by_stars": False}
    made_up = {**ok, "name": "全季酒店（外滩店）"}                                    # 编出来的酒店名
    assert any("不在查询结果里" in e for e in hotel_check(plan(made_up), _hctx())[0])
    assert any("不在查询结果里" in e for e in hotel_check(plan({**made_up, "source": "osm"}), _hctx())[0])
    five = {**ok, "name": "和平饭店", "source": "osm"}                               # 五星按星级定高档：400 太低
    errs, info = hotel_check(plan(five), _hctx())
    assert any("不在高档档参考区间 600–1500" in e for e in errs) and info["by_stars"]
    assert hotel_check(plan({**ok, "price_per_night": 1000}), _hctx())[0]              # 舒适档 1000 超出区间
    assert any("住宿费不能少报" in e for e in hotel_check(plan(ok, hotel_budget=100), _hctx())[0])
    no_price = {**ok, "price_per_night": None}                                       # 没填房价：按区间下限算
    assert any("2 晚 × 300 元 = 600 元" in e for e in hotel_check(plan(no_price, hotel_budget=0), _hctx())[0])
    # 实时房价（OTA 适配器）：照抄价格，不受参考区间限制
    ota_ctx = _hctx(ota={"亚朵酒店（南京路店）": 888.0})
    ota = {"name": "亚朵酒店（南京路店）", "area": "南京路", "price_per_night": 888, "source": "ota"}
    errs, info = hotel_check(plan(ota, 1776), ota_ctx)
    assert errs == [] and info == {"kind": "ota", "price": 888}
    assert any("实时价是 888" in e for e in hotel_check(plan({**ota, "price_per_night": 500}, 1776), ota_ctx)[0])
    assert any("不在实时房价" in e for e in hotel_check(plan({**ota, "name": "别的酒店"}), ota_ctx)[0])
    assert tier_from_text("预算有限，想省钱") == "经济" and tier_from_text("这次住好一点") == "高档"
    assert tier_from_text("参加会议") is None and tier_from_stars("4S") == "舒适" and tier_from_stars(None) is None


def test_hotel_bands_config_and_rendering(tmp_path):
    from myagent.extensions.travel.travel import load_hotel_bands
    (tmp_path / "travel.toml").write_text('[hotel_bands]\n"经济" = [200, 400]\n"高档" = [900, 100]\n"舒适" = "坏"\n',
                                          encoding="utf-8")
    bands = load_hotel_bands(tmp_path)
    assert bands["经济"] == (200, 400) and bands["高档"] == (600, 1500) and bands["舒适"] == (300, 650)   # 写错的忽略

    llm = FakeLLM([json.dumps(good_plan(), ensure_ascii=False)])
    res = asyncio.run(TravelPlanner(llm, OfflineSources(trains=TRAINS), tmp_path / "a", Clock())
                      .plan(_p(), "trip-h1", busy=[], prefs=[]))
    assert res["errors"] == [] and "参考价约 400 元 / 晚（舒适档参考 300–650 元 / 晚；代码估算，非实时房价）" in res["body"]
    assert '"hotel_reference"' in llm.seen[0][1]["content"] and "实时房价：未查询（没有接入实时房价数据源" in res["body"]

    ota_plan = good_plan(hotel={"name": "亚朵酒店", "area": "南京路", "price_per_night": 888, "source": "ota"},
                         budget={**good_plan()["budget"], "hotel": 1776})
    llm = FakeLLM([json.dumps(ota_plan, ensure_ascii=False)])
    sources = OfflineSources(trains=TRAINS, quotes=[{"name": "亚朵酒店", "price": 888.0}])
    res = asyncio.run(TravelPlanner(llm, sources, tmp_path / "b", Clock()).plan(_p(), "trip-h2", busy=[], prefs=[]))
    assert res["errors"] == [] and "888 元 / 晚（假 OTA 实时价，查询于 12-07 10:00" in res["body"]
    assert '"hotel_prices": [{"name": "亚朵酒店"' in llm.seen[0][1]["content"] and "实时房价：已查询" in res["body"]


def test_hotel_quotes_adapter_is_trimmed_and_off_by_default():
    from myagent.extensions.travel.travel_sources import HotelPrices, TravelSources

    class Fake(HotelPrices):
        name, available = "测试 OTA", True

        async def search(self, city, check_in, check_out):
            return [{"name": "A" * 50, "price": "388", "stars": 4, "raw": "x" * 999}, {"name": "", "price": 1},
                    {"name": "坏价格", "price": "面议"}, {"name": "零元", "price": 0}]
    src = TravelSources(Http(lambda u, d=None: "{}"), Trains(None), Fake())
    rows = asyncio.run(src.hotel_quotes("上海", date(2026, 12, 20), date(2026, 12, 22)))
    assert rows == [{"name": "A" * 30, "price": 388.0, "stars": "4"}] and src.hotel_price_source == "测试 OTA"
    off = TravelSources(Http(lambda u, d=None: "{}"), Trains(None))
    try:
        asyncio.run(off.hotel_quotes("上海", date(2026, 12, 20), date(2026, 12, 22)))
        raise AssertionError
    except SourceError as e:
        assert "没有接入实时房价" in str(e)


def test_gateway_passes_return_window_and_hotel_tier_end_to_end(tmp_path):
    travel = FakeLLM(script=plan_for)
    sources = OfflineSources(trains=TRAINS)
    gw, llm, memory, clock, chans = _gw(tmp_path, travel_llm=travel, travel_sources=sources)
    out = asyncio.run(gw.command("/trip 12-20 从北京去上海 3 天 返程 18:00 以后 住好一点"))
    assert "返程时段：18:00–24:00" in out and sources.calls[1][3] == "18:00"
    first = travel.seen[0][1]["content"]
    assert '"return_window"' in first and '"tier": "高档"' in first
    (pid,) = _pending(memory)
    asyncio.run(gw.command(f"/trip confirm {pid}"))
    (trip,) = active_trips(memory.store)
    assert trip["constraints"]["return_window"] == ["18:00", "24:00"] and trip["constraints"]["hotel_tier"] == "高档"
    asyncio.run(gw.command(f"/trip revise {trip['id']} 还是省钱一点，返程改到上午"))
    last = travel.seen[-1][-1]["content"]
    assert "住宿档次有变化" in last and '"tier": "经济"' in last and '"06:00"' in last
