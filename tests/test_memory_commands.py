"""D44：/memory off|on、disable|enable、edit、export。"""
import asyncio
import json

from helpers import call, make_gateway, say


def _add_fact(memory, text):
    async def run():
        vec = (await memory.embedder.embed([text]))[0]
        return memory.store.add("fact", text, vec=vec)
    return asyncio.run(run())


def test_memory_off_leaves_only_time_and_blocks_search(tmp_path):
    script = [{"tool_calls": [call("c1", "memory_search", query="评测")]}, "好的", "第二轮"]
    gw, llm, memory, *_ = make_gateway(tmp_path, script)
    _add_fact(memory, "用户的评测用 Inspect AI")
    assert "已关闭" in asyncio.run(gw.command("/memory off"))
    asyncio.run(say(gw, "我的评测用什么框架"))
    user_msg = llm.seen[0][-1]["content"]
    assert "Inspect AI" not in user_msg and "<context now=" in user_msg
    tool_msg = llm.seen[1][-1]
    assert tool_msg["role"] == "tool" and "/memory off" in tool_msg["content"]
    assert "召回已关闭" in asyncio.run(gw.command("/memory"))
    asyncio.run(gw.command("/memory on"))
    assert "Inspect AI" in asyncio.run(memory.recall("我的评测用什么框架"))


def test_disable_enable_are_soft_and_reversible(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, [])
    mid = _add_fact(memory, "用户每周三晚上组会")
    assert "已停用" in asyncio.run(gw.command(f"/memory disable f{mid}"))
    assert "组会" not in asyncio.run(memory.recall("组会什么时候"))
    assert memory.store.get(mid)["text"] == "用户每周三晚上组会"          # 原文还在，不是 forget
    assert "不存在或已经失效" in asyncio.run(gw.command(f"/memory disable {mid}"))
    assert "已恢复" in asyncio.run(gw.command(f"/memory enable {mid}"))
    assert "组会" in asyncio.run(memory.recall("组会什么时候"))
    ops = [e["op"] for e in memory.store.events(10)]
    assert ops[:2] == ["ENABLE", "DISABLE"]


def test_edit_supersedes_and_superseded_rows_cannot_be_enabled(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, [])
    mid = _add_fact(memory, "用户的论文截止日是 1 月 10 日")
    out = asyncio.run(gw.command(f"/memory edit f{mid} 用户的论文截止日改到 1 月 20 日"))
    assert "已更新" in out
    old = memory.store.get(mid)
    assert old["valid_to"] is not None and old["superseded_by"]
    new = memory.store.get(old["superseded_by"])
    assert new["text"] == "用户的论文截止日改到 1 月 20 日" and new["source"]["origin"] == "owner"
    assert memory.store.events(1)[0]["op"] == "EDIT"
    assert "无法恢复" in asyncio.run(gw.command(f"/memory enable {mid}"))
    assert "只能改当前生效" in asyncio.run(gw.command(f"/memory edit {mid} 再改一次"))
    # 改写同样过写入过滤器
    blocked = asyncio.run(gw.command(f"/memory edit {new['id']} 密码是 sk-abcdefghijklmnopqrstuvwxyz123456"))
    assert "拦截" in blocked


def test_export_json_and_md(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, [])
    a = _add_fact(memory, "用户在学 RAG 投毒")
    b = _add_fact(memory, "用户以前用 Zotero")
    memory.store.disable(b)
    c = _add_fact(memory, "要被遗忘的事")
    memory.store.forget(c)
    out = asyncio.run(gw.command("/memory export json"))
    assert "已按空间导出" in out
    path = next((gw.cfg.home / "exports").glob("*-study.json"))
    data = json.loads(path.read_text(encoding="utf-8"))
    ids = {m["id"]: m for m in data["memories"]}
    assert a in ids and ids[b]["valid_to"] and c not in ids
    glob = json.loads(next((gw.cfg.home / "exports").glob("*-global.json")).read_text(encoding="utf-8"))
    assert "user_profile" in glob["core_blocks"] and data["core_blocks"] == {}
    md_out = asyncio.run(gw.command("/memory export"))
    md = next((gw.cfg.home / "exports").glob("*-study.md")).read_text(encoding="utf-8")
    assert "RAG 投毒" in md and "Zotero" not in md and "遗忘" not in md
    assert md_out.startswith("已按空间导出")
    assert "不支持" in asyncio.run(gw.command("/memory export pdf"))
    assert memory.store.events(1)[0]["op"] == "EXPORT"
