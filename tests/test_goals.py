"""D73 第一阶段：目标对象（模板、上限、档位、暂停）与决策记忆（原话核对、确认卡片、取代与复盘日）。全部离线。"""
import asyncio
import json
from datetime import datetime

import pytest

from helpers import call, make_gateway, make_memory, say
from myagent.personal import goals
from myagent.personal.autonomy import set_permission
from myagent.personal.memory import decisions as dec
from myagent.personal.memory.export import export_memories
from myagent.personal.tasks import create_task, get_task
from myagent.tools import ToolError

START = datetime(2026, 12, 16, 10, 0)


def _research(store, clock, title="持续关注 LLM 隐私泄露", **kw):
    args = {"template": "research", "title": title, "keywords": ["PII extraction", "membership inference"],
            "focus": "novelty", **kw}
    return goals.propose(store, clock, **args)


def test_research_goal_draft_commit_limit_and_pause(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    with pytest.raises(ToolError, match="检索词"):
        _research(store, clock, keywords=[])
    with pytest.raises(ToolError, match="focus"):
        _research(store, clock, focus="随便")
    assert "prompt_injection" in _research(store, clock, title="带下划线的检索词", keywords=["prompt_injection"])["markdown"]
    res = _research(store, clock, alert_on=["overlap", "bogus"])
    assert res["alert_on"] == ["overlap"] and res["autonomy"] == "auto"
    assert "PII extraction" in res["markdown"] and res["card"]["elements"][1]["actions"][0]["value"] == {
        "kind": "goal_preview", "preview_id": res["preview_id"], "action": "accept"}
    assert not goals.live_goals(store)                                   # 草稿不写库
    out = goals.commit(store, clock, res["preview_id"])
    g = get_task(store, out["id"])
    assert g["kind"] == "goal" and g["status"] == "active" and g["constraints"]["keywords"][0] == "PII extraction"
    assert goals.commit(store, clock, res["preview_id"]) == {"written": False, "reason": "committed"}
    for i in range(2):
        goals.commit(store, clock, _research(store, clock, title=f"方向 {i}")["preview_id"])
    with pytest.raises(ToolError, match="最多同时 3 个"):
        _research(store, clock, title="第四个")
    goals.pause(store, clock, g["id"])
    with pytest.raises(ToolError, match="最多同时 3 个"):                # 暂停的也占名额（D73 ⑱）
        _research(store, clock, title="第四个")
    assert "已暂停" in goals.format_goals(store, clock)
    goals.resume(store, clock, g["id"])
    with pytest.raises(ToolError, match="没有暂停"):
        goals.resume(store, clock, g["id"])


def test_limit_checked_again_at_commit(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    drafts = [_research(store, clock, title=f"方向 {i}") for i in range(4)]   # 草稿时都还没满
    results = [goals.commit(store, clock, d["preview_id"]) for d in drafts]
    assert [bool(r.get("id")) for r in results] == [True, True, True, False]
    assert "最多同时" in results[-1]["reason"]


def test_learning_goal_wraps_confirmed_path(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    with pytest.raises(ToolError, match="学习路径"):
        goals.propose(store, clock, template="learning", title="弄懂 RLHF", path_id="path-x", deadline="2026-12-25")
    path = create_task(store, clock, kind="path", goal="RLHF", space="study", status="active", steps=[])
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        goals.propose(store, clock, template="learning", title="弄懂 RLHF", path_id=path["id"], deadline="下周五")
    with pytest.raises(ToolError, match="已经过了"):
        goals.propose(store, clock, template="learning", title="弄懂 RLHF", path_id=path["id"], deadline="2026-12-01")
    res = goals.propose(store, clock, template="learning", title="弄懂 RLHF", path_id=path["id"], deadline="2026-12-25")
    assert "迁移题" in res["markdown"] and "2026-12-25" in res["markdown"]
    g = get_task(store, goals.commit(store, clock, res["preview_id"])["id"])
    assert datetime.fromtimestamp(g["deadline"], clock.now().tzinfo).strftime("%m-%d %H:%M") == "12-25 23:59"
    with pytest.raises(ToolError, match="已经有一个学习目标"):
        goals.propose(store, clock, template="learning", title="再来", path_id=path["id"], deadline="2026-12-30")


def test_effective_level_is_the_strictest():
    assert goals.effective_level("auto", "auto", "standard") == "auto"
    assert goals.effective_level("auto", "confirm", "standard") == "confirm"
    assert goals.effective_level("auto", "auto", "ask") == "confirm"
    assert goals.effective_level("auto", "auto", "readonly") == "suggest"
    assert goals.effective_level("suggest", "auto", "standard") == "suggest"     # 目标档位只能收紧
    assert goals.effective_level("bogus", "auto", "standard") == "suggest"
    assert goals.effective_level("confirm", "deny", "standard") == "suggest"


def test_decision_propose_commit_supersede_retract_and_export(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    with pytest.raises(ToolError, match="理由"):
        dec.propose(store, clock, conclusion="先不做 A", reasons=[])
    res = dec.propose(store, clock, conclusion="先不做方向 A", reasons=[{"text": "数据拿不到", "quote": "A 的数据根本拿不到"}],
                      premises=[{"text": "A 没有公开数据集", "quote": "没有公开数据集", "terms": ["dataset", "A", "dataset"]}])
    assert res["premises"][0]["terms"] == ["dataset", "A"] and res["premises"][0]["status"] == "holds"
    assert not dec.list_decisions(store)                                 # 预览不写库
    first = dec.commit(store, clock, res["preview_id"])
    rows = dec.list_decisions(store)
    assert [d["id"] for d in rows] == [first["id"]] and rows[0]["review_at"] is None
    assert [tuple(r) for r in store.db.execute("SELECT actor, reason FROM memory_events WHERE op = 'decision_add'")] == [
        ("owner", f"decision:{first['id']}")]
    with pytest.raises(ToolError, match="不存在或已经失效"):
        dec.propose(store, clock, conclusion="x", reasons=["y"], replaces=999)
    clock.advance(days=1)
    res2 = dec.propose(store, clock, conclusion="改做方向 A 的子问题", reasons=["找到了一个公开子集"], replaces=first["id"])
    assert res2["review_days"] == 28 and "取代之前的决定" in res2["markdown"]
    second = dec.commit(store, clock, res2["preview_id"])
    old = dec.get_decision(store, first["id"])
    assert old["status"] == "superseded" and old["superseded_by"] == second["id"] and old["valid_to"]   # 软操作
    new = dec.get_decision(store, second["id"])
    assert new["review_at"] == pytest.approx(clock.time() + 28 * 86400)
    assert [d["id"] for d in dec.list_decisions(store)] == [second["id"]]
    paths = export_memories(store, tmp_path / "exports", fmt="json", clock=clock)
    data = json.loads(next(p for p in paths if p.name.endswith("-study.json")).read_text(encoding="utf-8"))
    assert {d["status"] for d in data["decisions"]} == {"active", "superseded"}
    dec.retract(store, clock, second["id"])
    assert not dec.list_decisions(store) and dec.get_decision(store, second["id"])["status"] == "retracted"
    with pytest.raises(ToolError, match="不用再撤回"):
        dec.retract(store, clock, second["id"])


def test_decision_write_filter_blocks_secrets(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    with pytest.raises(ToolError, match="不能写进记忆"):
        dec.propose(memory.store, clock, conclusion="用这个 key 跑实验", reasons=["sk-abcdefghijklmnopqrstuvwxyz123456"])


def test_parse_decision_text():
    got = goals.parse_decision_text("先不做方向 A，因为数据拿不到；标注太贵；前提：没有公开数据集")
    assert got == {"conclusion": "先不做方向 A", "conclusion_quote": "先不做方向 A",
                   "reasons": ["数据拿不到", "标注太贵"], "premises": ["没有公开数据集"]}
    assert goals.parse_decision_text("用 LoRA 理由：显存不够")["reasons"] == ["显存不够"]
    with pytest.raises(ToolError, match="理由必填"):
        goals.parse_decision_text("先不做方向 A")


def test_decision_tool_checks_user_quotes_then_card_and_confirm(tmp_path):
    said = "我想先不做方向 A，A 的数据根本拿不到，除非出现公开数据集"
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [
        # 先编了一个用户没说过的理由 → 被退回；再原样摘抄
        {"content": "", "tool_calls": [call("d1", "decision_propose", conclusion="先不做方向 A",
                                            reasons=[{"text": "太难", "quote": "A 太难了做不出来"}])]},
        {"content": "", "tool_calls": [call("d2", "decision_propose", conclusion="先不做方向 A", conclusion_quote="先不做方向 A",
                                            reasons=[{"text": "数据拿不到", "quote": "A 的数据根本拿不到"}],
                                            premises=[{"text": "没有公开数据集", "quote": "除非出现公开数据集",
                                                       "terms": ["public dataset"]}])]},
        "好，记不记你点一下卡片。",
    ], start=START)
    asyncio.run(say(gw, said))
    tools_out = [m["content"] for m in llm.seen[-1] if m["role"] == "tool"]
    assert "不是用户原话" in tools_out[0] and "A 太难了" in tools_out[0]
    assert "决定预览会跟在你这条回复后面" in tools_out[1]
    value = chans["fake"].cards[-1]["elements"][1]["actions"][0]["value"]
    assert value["kind"] == "decision_preview" and not chans["fake"].asked            # 自动档：不弹审批
    assert not dec.list_decisions(memory.store)
    res = gw.on_card_action(value)
    assert res["id"] and dec.list_decisions(memory.store)[0]["premises"][0]["terms"] == ["public dataset"]
    assert gw.on_card_action(value)["reason"] == "committed"
    assert "先不做方向 A" in asyncio.run(gw.command("/决定"))


def test_decision_and_goal_commands(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [], start=START)
    out = asyncio.run(gw.command("/决定 先不做方向 A 因为数据拿不到"))
    assert "数据拿不到" in out and "/决定 confirm dpv-" in out                     # 命令不在 run 里，没有 origin → 文本兜底
    pid = out.split("/决定 confirm ")[1].split("`")[0]
    assert "已记下决定" in asyncio.run(gw.command(f"/决定 confirm {pid}"))
    did = dec.list_decisions(memory.store)[0]["id"]
    assert "已撤回" in asyncio.run(gw.command(f"/决定 retract {did}"))
    assert "理由必填" in asyncio.run(gw.command("/决定 先不做 B"))
    assert "还没有目标" in asyncio.run(gw.command("/目标"))
    res = _research(memory.store, clock)
    assert "目标已开始" in asyncio.run(gw.command(f"/目标 confirm {res['preview_id']}"))
    gid = goals.live_goals(memory.store)[0]["id"]
    assert "已暂停" in asyncio.run(gw.command(f"/目标 pause {gid}"))
    assert "仅建议" in asyncio.run(gw.command(f"/目标 level {gid} 仅建议"))
    assert "实际按" not in asyncio.run(gw.command(f"/目标 level {gid} auto"))
    set_permission(gw.memory.store, "只读")                                            # 全局模式更严：提示实际生效的档位
    assert "实际按「仅建议」执行" in asyncio.run(gw.command(f"/目标 level {gid} auto"))
    assert "已关闭" in asyncio.run(gw.command(f"/目标 close {gid}"))
    assert not goals.live_goals(memory.store)
    assert asyncio.run(gw.request({"type": "tasks_overview"}))["tasks"] == []   # 目标不进任务页的任务区
    assert {"/目标", "/决定"} <= {c["cmd"] for c in gw.command_catalog()}
