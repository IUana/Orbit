"""D38 / D58：差旅 = 行程规划。/trip → 预览 → 确认存为任务 → 出发提醒 → 回来记账 / 复盘。全部离线。"""
import asyncio
from datetime import date, datetime

from helpers import Router, call, make_gateway, say
from myagent.personal.life.trips import (UNVERIFIED, active_trips, brief_lines, due_departures, parse_request)

START = datetime(2026, 12, 7, 10, 0)    # 周一
ICS = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:m1\r\nSUMMARY:导师组会\r\n"
       "DTSTART:20261220T090000\r\nDTEND:20261220T100000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


def _gw(tmp_path, router=None, script=(), **kw):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, list(script), router or Router(), start=START,
                                                 cal_ics_urls=["https://cal.example/a.ics"], **kw)
    gw.cal_fetcher = lambda url: ICS
    return gw, llm, memory, clock, chans


def _pid(memory):
    return next(r["key"].split(":", 1)[1] for r in memory.store.db.execute("SELECT key FROM kv WHERE key LIKE 'trip_preview:%'"))


def test_parse_request_variants():
    today = date(2026, 12, 7)
    p = parse_request("12-20 去上海 3 天 参加 XX 会议", today)
    assert (p["start"], p["days"], p["place"], p["purpose"]) == (date(2026, 12, 20), 3, "上海", "参加 XX 会议")
    p = parse_request("去北京出差 12-28 到 12-30", today)
    assert (p["days"], p["place"], p["purpose"]) == (3, "北京", "出差")
    p = parse_request("12-25 14:30 飞成都 一周 旅游", today)
    assert p["days"] == 7 and p["depart"].hour == 14 and p["place"] == "成都"
    assert parse_request("01-05 去广州", today)["start"] == date(2027, 1, 5)          # 跨年
    assert parse_request("下周去深圳", today)["missing"] == ["start"]
    assert parse_request("明天去杭州", today)["notes"] == ["没说天数，先按 1 天排"]
    # D58：出发地、预算可选；“从 X”和预算不混进目的
    p = parse_request("12-20 从北京出发去上海 3 天 参加会议 预算两千", today)
    assert (p["origin"], p["place"], p["budget"], p["purpose"]) == ("北京", "上海", 2000.0, "参加会议")
    assert parse_request("明天去苏州 1.5万元以内", today)["budget"] == 15000.0
    assert parse_request("明天去苏州", today)["origin"] is None and parse_request("明天去苏州", today)["budget"] is None


def test_full_flow_preview_confirm_remind_return_and_ledger(tmp_path):
    router = Router()
    gw, llm, memory, clock, chans = _gw(tmp_path, router)
    reply = asyncio.run(gw.command("/trip 12-20 去上海 3 天 参加会议", channel="fake"))
    assert "/trip confirm" in reply and gw.current_space() == "travel"
    card_md = chans["fake"].cards[0]["elements"][0]["content"]
    assert "导师组会" in card_md and "12-20 09:00–10:00" in card_md and "未核实" in card_md
    prompt = "\n".join(str(m["content"]) for m in gw.travel_llm.seen[0])   # 差旅 agent 看到的全部内容（D58）
    assert "导师组会" not in prompt and '"start": "09:00"' in prompt      # 日历标题是外部内容，不进模型；只给时段
    assert active_trips(memory.store) == []                                # 预览不落任务

    pid = _pid(memory)
    out = asyncio.run(gw.command(f"/trip confirm {pid}"))
    trip = active_trips(memory.store)[0]
    assert trip["id"] in out and trip["space"] == "travel" and trip["constraints"]["end"] == "2026-12-22"
    draft = (gw.cfg.home / "trips" / f"{trip['id']}.md").read_text(encoding="utf-8")
    assert UNVERIFIED in draft and trip["artifacts"] == [f"trips/{trip['id']}.md"]
    assert "找不到待确认" in asyncio.run(gw.command(f"/trip confirm {pid}"))

    # 出发前一天早报提一行；提过就不再用紧急配额
    clock.set(datetime(2026, 12, 19, 7, 0))
    assert brief_lines(memory.store, clock)[0].startswith("- 明天出发：上海")
    clock.set(datetime(2026, 12, 19, 9, 0))
    assert due_departures(memory.store, clock) == []

    # 回来：行程期间的账自动关联到差旅；晚间问一次
    clock.set(datetime(2026, 12, 22, 20, 0))
    asyncio.run(gw.command("/space 学习"))
    rec = asyncio.run(gw.command("/记账 12-21 打车 60"))
    assert f"关联行程 {trip['id']}" in rec
    row = memory.store.db.execute("SELECT space, trip_id FROM ledger").fetchone()
    assert (row["space"], row["trip_id"]) == ("travel", trip["id"])
    first = asyncio.run(gw.run_evening_checkin(deliver=False))["text"]
    assert "出差回来了" in first and "已关联 60 元" in first
    assert "出差回来了" not in asyncio.run(gw.run_evening_checkin(deliver=False))["text"]
    assert "已关联账目 60.00 元" in asyncio.run(gw.command(f"/trip show {trip['id']}"))
    assert "已结束" in asyncio.run(gw.command(f"/trip done {trip['id']}"))


def test_last_minute_trip_uses_urgent_quota_once(tmp_path):
    gw, llm, memory, clock, chans = _gw(tmp_path)
    assert "urgent-check" in gw.scheduler.jobs
    asyncio.run(gw.command("/trip 明天 08:00 去杭州 2 天"))
    asyncio.run(gw.command(f"/trip confirm {_pid(memory)}"))
    assert asyncio.run(gw.check_urgent_deadlines()) == 1
    assert any("出发提醒" in m and "杭州" in m for m in chans["fake"].sent)
    assert asyncio.run(gw.check_urgent_deadlines()) == 0


def test_llm_fills_missing_params_but_code_validates(tmp_path):
    router = Router(trip_params=[{"start": "2026-12-16", "days": 2, "place": "深圳", "purpose": "出差"},
                                 {"start": "2026-11-01", "days": 2, "place": "深圳"}])
    gw, llm, memory, clock, chans = _gw(tmp_path, router)
    out = asyncio.run(gw.command("/trip 下周三去深圳出差两天"))
    assert "深圳" in out and "12-16 周三 → 12-17 周四" in out
    assert "已经过去" in asyncio.run(gw.command("/trip 上个月那次去深圳"))
    assert "没看出" in asyncio.run(gw.command("/trip 想出去走走"))     # 默认剧本补不出地点


def test_overlap_and_calendar_failure_are_reported(tmp_path):
    gw, llm, memory, clock, chans = _gw(tmp_path)
    asyncio.run(gw.command("/trip 12-20 去上海 3 天"))
    asyncio.run(gw.command(f"/trip confirm {_pid(memory)}"))

    def broken(url):
        raise OSError("network down")
    gw.cal_fetcher = broken
    out = asyncio.run(gw.command("/trip 12-21 去苏州 2 天"))
    assert "和已有行程重叠" in out and "日历读取失败" in out


def test_travel_plan_tool_only_previews_without_approval(tmp_path):
    script = [{"tool_calls": [call("c1", "travel_plan", request="12-20 去上海 3 天 参加会议")]}, "草稿好了，请确认"]
    gw, llm, memory, clock, chans = _gw(tmp_path, script=script)
    asyncio.run(say(gw, "我 12-20 要去上海开 3 天会，帮我排一下"))
    tool_msg = llm.seen[1][-1]["content"]
    assert "/trip confirm trip-" in tool_msg and "不要替用户确认" in tool_msg
    assert "预览卡会跟在这条回复后面" in tool_msg and chans["fake"].cards                # 全文走卡片，主 agent 只拿摘要
    assert chans["fake"].asked == [] and active_trips(memory.store) == []


def test_impossible_date_gives_chinese_error():
    """12-12 防呆测试 b06：“2-30”曾把 Python 的英文报错原样回给用户。"""
    import pytest
    for text in ("2-30 去上海 3 天", "13-01 去北京 2 天"):
        with pytest.raises(ValueError, match="不存在"):
            parse_request(text, date(2026, 12, 12))
