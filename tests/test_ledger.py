"""D39：记账。解析、分类、写入过滤、预算提醒都由代码完成；记账那一轮不做 facts 抽取。"""
import asyncio
from datetime import datetime

import pytest

from helpers import Router, call, make_gateway, say
from myagent.extensions.life.ledger import (DEFAULT_RULES, add_entry, brief_lines, classify, load_rules,
                                          month_summary, parse_entry, set_budget)

NOW = datetime(2026, 12, 7, 19, 30)


def _now(clock):
    return clock.now()


def test_parse_variants():
    from myagent.personal.clock import FakeClock
    now = FakeClock(NOW).now()
    p = parse_entry("35 午饭", now)
    assert (p["amount"], p["currency"], p["note"]) == (35.0, "CNY", "午饭") and p["when"] == now
    assert parse_entry("午饭35元", now)["note"] == "午饭"
    p = parse_entry("昨天 打车 ¥28.5", now)
    assert p["amount"] == 28.5 and p["note"] == "打车" and p["when"].day == 6
    p = parse_entry("12-05 书 120", now)
    assert p["amount"] == 120 and p["when"].strftime("%m-%d") == "12-05"
    assert parse_entry("$12 咖啡", now)["currency"] == "USD"
    assert parse_entry("12-30 聚餐 200", now)["when"].year == 2025      # 未来日期按去年算
    with pytest.raises(ValueError, match="多个数字"):
        parse_entry("午饭 35 奶茶 18", now)
    with pytest.raises(ValueError, match="没找到金额"):
        parse_entry("午饭", now)


def test_classify_longest_keyword_and_rules_file(tmp_path):
    assert classify("打车去机场", DEFAULT_RULES) == "交通"
    assert classify("买了本书", DEFAULT_RULES) == "学习"
    assert classify("外卖午饭", DEFAULT_RULES) == "餐饮"
    assert classify("修电脑", DEFAULT_RULES) == "其他"
    path = tmp_path / "ledger_rules.toml"
    path.write_text('[categories]\n"科研" = ["GPU", "云服务器"]\n"餐饮" = ["饭"]\n', encoding="utf-8")
    rules = load_rules(path)
    assert classify("租 GPU", rules) == "科研" and classify("打车", rules) == "其他"
    path.write_text("[categories\n坏了", encoding="utf-8")
    assert load_rules(path) is DEFAULT_RULES


def test_sensitive_note_is_blocked_and_not_recorded(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=NOW)
    with pytest.raises(ValueError, match="拦截"):
        add_entry(memory.store, clock, amount=100, note="信用卡号 6222 0212 3456 7890 还款", rules=DEFAULT_RULES)
    assert memory.store.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0
    ev = memory.store.events(1)[0]
    assert ev["op"] == "BLOCKED" and "6222 0212" not in (ev["new_text"] or "")


def test_command_flow_budget_summary_undo(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=NOW)
    assert "已记账" in asyncio.run(gw.command("/记账 35 午饭"))
    asyncio.run(gw.command("/记账 预算 餐饮 100"))
    out = asyncio.run(gw.command("/记账 50 晚饭"))
    assert "预算已用 85%" in out
    summary = asyncio.run(gw.command("/记账 汇总"))
    assert "共 2 笔" in summary and "餐饮 85.00 CNY" in summary
    assert "已撤销" in asyncio.run(gw.command("/记账 undo"))
    assert month_summary(memory.store, "2026-12", clock.now().tzinfo)["count"] == 1
    assert "预算 餐饮" in asyncio.run(gw.command("/记账"))
    assert "月份格式" in asyncio.run(gw.command("/记账 汇总 12月"))


def test_brief_lines_budget_and_month_start(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=datetime(2026, 11, 20, 12, 0))
    store = memory.store
    add_entry(store, clock, amount=900, note="房租", rules=DEFAULT_RULES)
    set_budget(store, "住宿", 1000)
    assert brief_lines(store, clock) == ["- 住宿 预算已用 90%（900 / 1000 元）"]
    clock.set(datetime(2026, 12, 1, 7, 0))
    lines = brief_lines(store, clock)
    assert lines == ["- 上月（2026-11）共 1 笔，900 CNY"]


def test_natural_language_ledger_run_is_not_extracted(tmp_path):
    router = Router(extract=[{"facts": [{"text": "用户午饭花了 35 元"}]}])
    script = [{"tool_calls": [call("c1", "ledger_add", amount=35, note="午饭")]}, "记好了"]
    gw, llm, memory, clock, chans = make_gateway(tmp_path, script, router, start=NOW)   # 没有审批剧本：要求审批就会被拒
    asyncio.run(say(gw, "午饭 35"))
    tool_msg = llm.seen[1][-1]["content"]
    assert "已记账" in tool_msg and "餐饮" in tool_msg
    assert router.calls["extract"] == []                     # 账目不是记忆
    asyncio.run(gw.memory.archive(gw.main_agent().session))
    assert router.calls["episode"] == []                     # 整理经历时也跳过这一轮，不然换个样子又进来了
    row = memory.store.db.execute("SELECT * FROM ledger").fetchone()
    assert row["space"] == "life" and row["amount"] == 35


def test_negative_amount_is_rejected_not_flipped(tmp_path):
    """12-12 防呆测试 b03 / c01：负数曾被悄悄记成正数（斜杠命令的正则丢了负号，模型也自己改成了正数）。
    账本只记支出，负数不替用户猜，退回去问。"""
    from myagent.personal.clock import FakeClock
    now = FakeClock(NOW).now()
    for text in ("-50 午饭", "午饭 -50", "打车：－30", "负 30 退款"):
        with pytest.raises(ValueError, match="不能是负数"):
            parse_entry(text, now)
    assert parse_entry("12-05 书 120", now)["amount"] == 120            # 日期里的连字符不算负号
    assert parse_entry("2026-12-05 书 120", now)["amount"] == 120

    script = [{"tool_calls": [call("c1", "ledger_add", amount=30, note="打车")]}, "你写的是 -30，是退款吗？",
              {"tool_calls": [call("c2", "ledger_add", amount=30, note="打车")]}, "记好了"]
    gw, llm, memory, clock, _ = make_gateway(tmp_path, script, start=NOW)
    assert "不能是负数" in asyncio.run(gw.command("/记账 -50 午饭"))
    asyncio.run(say(gw, "记一笔账：-30 元 打车"))                       # 模型把 -30 改成 30：工具挡回去
    assert "不能是负数" in llm.seen[1][-1]["content"]
    assert memory.store.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0
    asyncio.run(say(gw, "写错了，是 30"))                                # 用户确认之后照常记
    assert memory.store.db.execute("SELECT amount FROM ledger").fetchone()[0] == 30
    assert "已记账" in asyncio.run(gw.command("/记账 30 打车"))         # 斜杠命令是用户亲手敲的，不受上一句的影响
