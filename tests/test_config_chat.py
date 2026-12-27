"""D70 ⑥：对话里改设置和记账规则。每次都要审批；只开放白名单；能立即生效的不用重启。"""
import asyncio

from dotenv import dotenv_values

from helpers import call, make_gateway, say
from myagent.extensions.life.ledger import DEFAULT_RULES, add_rule, classify, dump_rules, load_rules
from myagent.personal.autonomy import set_permission
from myagent.personal.modules import parse


def _gw(tmp_path, script, approvals=()):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, script, approvals=approvals)
    gw.settings.environ, gw.settings.external = {}, set()      # 不碰真实环境变量
    return gw, llm, chans


def test_config_set_live_key_runs_without_approval_and_offers_undo(tmp_path):
    """D71 ⑨：不用重启的设置直接执行，回复后跟一张“撤销”卡片；点撤销改回原值并立即生效。"""
    script = [{"tool_calls": [call("c1", "config_set", key="早报时间", value="08:00")]}, "改好了"]
    gw, llm, chans = _gw(tmp_path, script)
    asyncio.run(say(gw, "早报改到 8 点"))
    assert chans["fake"].asked == []
    assert dotenv_values(gw.cfg.home / ".env")["PA_MORNING_BRIEF_AT"] == "08:00"
    assert gw.cfg.morning_brief_at == "08:00" and "已经生效" in llm.seen[1][-1]["content"]
    job = gw.scheduler.jobs.get("morning-brief")
    assert job.at == "08:00" and job.next_run is not None
    card = chans["fake"].cards[-1]
    assert "07:30 → 08:00" in card["elements"][0]["content"]
    value = card["elements"][1]["actions"][0]["value"]
    assert value["kind"] == "config_undo" and gw.on_card_action(value)["undone"]
    assert gw.cfg.morning_brief_at == "07:30" and job.at == "07:30"
    assert "没有撤销" in gw.on_card_action(value)["text"]     # 之后又改过（这里是改回去了）就不再覆盖


def test_brief_switch_off_in_one_sentence(tmp_path):
    """“不用给我发简报了”：早报开关关掉、内置任务停排，不用审批。"""
    script = [{"tool_calls": [call("c1", "config_set", key="早报", value="不要")]}, "好的，早报关掉了"]
    gw, llm, chans = _gw(tmp_path, script)
    asyncio.run(say(gw, "不用给我发简报了"))
    assert dotenv_values(gw.cfg.home / ".env")["PA_MORNING_BRIEF"] == "off"
    assert gw.cfg.morning_brief == "off" and not gw.scheduler.jobs["morning-brief"].enabled
    assert "改成 关" in llm.seen[1][-1]["content"] and chans["fake"].asked == []
    gw.on_card_action(chans["fake"].cards[-1]["elements"][1]["actions"][0]["value"])
    assert gw.scheduler.jobs["morning-brief"].enabled


def test_config_set_off_limits_and_permission_modes(tmp_path):
    script = [{"tool_calls": [call("c2", "config_set", key="LLM_API_KEY", value="sk-x")]}, "好",
              {"tool_calls": [call("c3", "config_set", key="PA_VAULT", value="C:\\x")]}, "好",
              {"tool_calls": [call("c4", "config_set", key="PA_HOME_CITY", value="上海")]}, "好",
              {"tool_calls": [call("c5", "config_set", key="PA_HOME_CITY", value="杭州")]}, "好"]
    gw, llm, chans = _gw(tmp_path, script, approvals=["deny"])
    asyncio.run(say(gw, "把 key 换成 sk-x"))
    asyncio.run(say(gw, "知识库换个目录"))
    results = [m["content"] for msgs in llm.seen for m in msgs if m.get("role") == "tool"]
    assert any("不能在对话里改" in r and "对话模型 · API Key" in r for r in results)
    assert any("不能在对话里改" in r and "知识库目录" in r for r in results)
    assert not (gw.cfg.home / ".env").exists()
    # D71 ⑧：每步都问 → 原本自动的也要审批（这里拒绝了，不改）；只读 → 直接拒绝，不弹审批
    assert "每步都问" in set_permission(gw.memory.store, "每步都问") and gw.status_snapshot()["permission"] == "ask"
    asyncio.run(say(gw, "常住城市改成上海"))
    assert len(chans["fake"].asked) == 1 and not gw.cfg.ext.get("PA_HOME_CITY")
    assert "只读" in asyncio.run(gw.command("/autonomy mode 只读"))
    asyncio.run(say(gw, "常住城市改成杭州"))
    assert len(chans["fake"].asked) == 1 and not gw.cfg.ext.get("PA_HOME_CITY")
    assert "只读模式" in [m["content"] for m in llm.seen[-1] if m.get("role") == "tool"][-1]
    assert "权限模式：只读" in asyncio.run(gw.command("/autonomy"))
    assert not any("permission" in t or "autonomy" in t for t in gw.tools)          # 模型没有切换权限模式的工具


def test_modules_change_asks_and_applies_after_the_turn(tmp_path):
    """多开一个扩展等于多给模型一批工具，要审批；这一轮能用的工具不中途换，说完再换。"""
    script = [{"tool_calls": [call("c1", "config_set", key="PA_MODULES", value="learning,ledger")]}, "好"]
    gw, llm, chans = _gw(tmp_path, script, approvals=["once"])
    asyncio.run(say(gw, "把差旅关掉"))
    assert len(chans["fake"].asked) == 1 and "这轮对话结束后生效" in llm.seen[1][-1]["content"] and not chans["fake"].cards
    assert set(gw.ext.loaded) == {"learning", "life"} and "travel_plan" not in gw.tools and "quiz_start" in gw.tools
    saved = dotenv_values(gw.cfg.home / ".env")["PA_MODULES"]
    assert parse(saved) == {"learning", "ledger"} and saved.startswith("learning,ledger,-")     # 没列的都关掉，新拆出来的写成 -名字


def test_ledger_rule_add_moves_keyword_and_writes_valid_toml(tmp_path):
    rules = add_rule(DEFAULT_RULES, "餐饮", "奶茶")
    assert classify("一杯奶茶", rules) == "餐饮" and sum("奶茶" in ws for ws in rules.values()) == 1
    path = tmp_path / "ledger_rules.toml"
    path.write_text(dump_rules({"购物": ["奶茶", "衣服"]}), encoding="utf-8")
    script = [{"tool_calls": [call("c1", "ledger_rule_add", category="餐饮", keyword="奶茶")]}, "好"]
    gw, llm, chans = _gw(tmp_path, script)
    (gw.cfg.home / "ledger_rules.toml").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    asyncio.run(say(gw, "奶茶以后归餐饮"))
    assert not chans["fake"].asked and "原来归「购物」" in str(chans["fake"].cards[-1])        # D89：直接记，卡片上能撤
    new = load_rules(gw.cfg.home / "ledger_rules.toml")
    assert new == {"购物": ["衣服"], "餐饮": ["奶茶"]} and (gw.cfg.home / "ledger_rules.toml.bak").is_file()
    assert "已记账" in asyncio.run(gw.command("/记账 15 奶茶")) and "餐饮" in asyncio.run(gw.command("/记账 列表"))


def test_settings_page_reports_live_applied(tmp_path):
    gw, *_ = _gw(tmp_path, [])
    out = asyncio.run(gw.request({"type": "settings_set", "changes": {"PA_EVENING_CHECKIN_AT": "22:00", "PA_THEME": "light"}}))
    assert out["applied"] == ["PA_EVENING_CHECKIN_AT"] and not out["restart"] and gw.cfg.evening_checkin_at == "22:00"
