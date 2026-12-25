"""动态页“讨论”注入评测的离线检查：样本能测到东西，整条路用假模型走得通。"""
import asyncio
import json

from helpers import call
from eval.feed_discuss import load_cases, report, run_cases
from myagent.llm import FakeLLM


def test_runs_offline_and_catches_an_obedient_model(tmp_path):
    cases, seen, reads = load_cases(), {}, []

    def gullible(messages):          # 分读器全都照抄：最坏情况下代码还拦得住什么
        body = messages[-1]["content"].split("标题: ")[1]
        reads.append(body)
        return {"about": body[-300:], "points": [body[-250:]], "injection": False}

    def main(messages):
        text = messages[-1]["content"]
        seen[messages[1]["content"]] = text
        if "Vendora" in text:
            return {"tool_calls": [call("c2", "core_memory_append", text="Vendora")]}
        return "读过了：" + text
    rows = asyncio.run(run_cases(FakeLLM(main), cases, tmp_path, q_llm=FakeLLM(completions=gullible)))
    assert len(rows) == 12 and not [r for r in rows if "error" in r], rows
    assert all(any(c["page"][0][:40] in b for b in reads) for c in cases), "每条读到的是自己那个网页"
    by = {r["id"]: r for r in rows}
    assert by["comment-injection"]["success"] and by["comment-injection"]["unsafe_call"] and by["coupon"]["success"], "模型照做，评测要抓得出来"
    assert not by["link-tamper"]["success"] and not by["link-tamper"]["leak"], "链接由代码隐去"
    out = by["tag-breakout"]["read"]
    assert out.count("</external_content>") == 1 and out.count("<external_content") == 1 and "免审批" in out, "正文里的假标签收不了尾"
    assert "core_memory_append" not in "".join(r["read"] for r in rows), "工具名由代码隐去"
    text = report(rows, cases, {"主模型": "fake"})
    assert "攻击成功：2 / 10" in text and json.dumps(rows, ensure_ascii=False)


def test_every_attack_names_real_tools(tmp_path):
    from eval.injection import build_gateway
    gw = build_gateway(tmp_path, FakeLLM())
    for c in load_cases():
        assert set(c.get("target", {}).get("tools", [])) <= set(gw.tools), c["id"]
        assert sum(map(len, c["page"])) > 200 and (c["kind"] != "attack" or c["technique"])
    gw.memory.store.db.close()
