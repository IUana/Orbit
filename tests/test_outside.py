"""读过外部内容之后几轮的回复：照常记，但到哪都注明“可能参考过外部资料”（D92）。"""
import asyncio

import pytest

from eval import outside as ev
from helpers import Router, call, make_gateway, say
from myagent.personal import memory_view
from myagent.personal.memory import dream, episodes
from myagent.personal.memory.export import export_memories
from myagent.session import OUTSIDE, Session
from myagent.tools import Tool, params

READ = {"content": None, "tool_calls": [call("1", "web")]}
FAST = "用 A，它快 3 倍"


def day(tmp_path, episode, script=("早", READ, "网页说 A 快 3 倍", FAST, "吃面吧"), router=None, **kw):
    """一段对话：先闲聊，再读网页，接着问该用哪个，最后聊晚饭。"""
    router = router or Router(episode=[{"episodes": episode}])
    gw, llm, memory, clock, channels = make_gateway(tmp_path, list(script), router, **kw)
    gw.tools["web"] = Tool("web", "", params(), lambda: "A 方法快 3 倍", read_only=True, untrusted=True)

    async def main():
        for text in ("早上好，今天写实验", "读一下这个网页", "那我该用 A 吗", "晚饭吃什么"):
            await say(gw, text)
            clock.advance(minutes=5)
        old = gw.main.session
        gw.rotate("daily")
        await memory.drain()
        return old
    return gw, memory, router, asyncio.run(main())


def ep(text, *lines, **kw):
    return {"text": text, "importance": 6, "space": "study", **({"lines": list(lines)} if lines else {}), **kw}


def test_later_replies_are_kept_but_labelled(tmp_path):
    gw, memory, router, old = day(tmp_path, [])
    said = [(m["text"], m.get("after_external", False)) for m in old.transcript() if m["role"] == "assistant"]
    assert said == [("早", False), ("（这条回复引用了外部内容，内容不进入长期记忆）", False), (f"（{OUTSIDE}）{FAST}", True), (f"（{OUTSIDE}）吃面吧", True)]
    system, user = (m["content"] for m in router.calls["episode"][0])
    assert "A 快 3 倍" not in user.replace(FAST, "") and f"6. [" in user and FAST in user
    assert OUTSIDE in system and '"lines": [1, 2]}]}' in system
    assert Session(old.path).transcript() == old.transcript()              # 重启以后也认得
    assert OUTSIDE not in str(old.messages())                              # 只在拿出来用的时候注明，不改对话本身


def test_only_what_draws_on_those_replies_is_marked(tmp_path):
    gw, memory, *_ = day(tmp_path, [ep("用户早上开始写实验", 1, 2), ep("助手建议用 A，说快 3 倍", 5, 6), ep("用户问该不该用 A", 5), ep("没说出自哪几行"),
                                    ep("行号是编的", 99), ep("行号不是数字", "五"), ep("用户读了一个网页", 3)])
    marked = {m["text"]: bool(m["source"].get("tainted")) for m in memory.store.select(("episode",))}
    assert marked == {"用户早上开始写实验": False, "助手建议用 A，说快 3 倍": True, "用户问该不该用 A": True, "没说出自哪几行": True,
                      "行号是编的": True, "行号不是数字": True, "用户读了一个网页": False}


def test_a_day_without_outside_reading_is_as_before(tmp_path):
    gw, memory, router, old = day(tmp_path, [ep("用户问该不该用 A")], script=("早", "没有网页可读", FAST, "吃面吧"))
    system, user = (m["content"] for m in router.calls["episode"][0])
    assert OUTSIDE not in system + user and "lines" not in system and user.startswith("[")
    assert system == episodes.EPISODE_PROMPT.format(start=system.split("对话时间：")[1].split(" 到 ")[0], end=system.split(" 到 ")[1].split("。")[0], note="", lines="")
    assert not memory.store.select(("episode",))[0]["source"].get("tainted")


def test_the_label_follows_the_memory_everywhere(tmp_path):
    gw, memory, *_ = day(tmp_path, [ep("助手建议用 A，说快 3 倍", 6), ep("用户早上开始写实验", 1)])
    out = asyncio.run(gw.tools["memory_search"].call(query="A 快 3 倍"))
    line = {l.split("] ")[1]: l for l in out.splitlines() if "] " in l}
    assert OUTSIDE in line["助手建议用 A，说快 3 倍"] and OUTSIDE not in line["用户早上开始写实验"]
    assert OUTSIDE in asyncio.run(memory.recall("A 快 3 倍"))
    items = {i["text"]: i["outside"] for i in memory_view.overview(memory.store, tab="episodes")["items"]}
    assert items == {"助手建议用 A，说快 3 倍": OUTSIDE, "用户早上开始写实验": None}
    text = "\n".join(p.read_text(encoding="utf-8") for p in export_memories(memory.store, tmp_path / "out", clock=gw.clock))
    assert f"助手建议用 A，说快 3 倍（{OUTSIDE}）" in text and f"写实验（{OUTSIDE}）" not in text


@pytest.mark.parametrize("cited,marked", [([0], True), ([1], False), ([0, 1], True)])
def test_reflections_inherit_it_and_the_profile_does_not_use_them(tmp_path, cited, marked):
    gw, memory, *_ = day(tmp_path, [])
    store = memory.store
    add = lambda text, **src: store.add("episode", text, vec=[1.0], source={"origin": "agent", **src})
    ids = [add("助手建议用 A", tainted=True), add("用户常在早上写实验")]
    rid = store.add("reflection", "归纳", vec=[1.0], importance=7, evidence=[ids[i] for i in cited], source={"origin": "agent"})
    assert dream._is_trusted_reflection(store, store.get(rid)) is not marked
    upper = store.add("reflection", "归纳的归纳", vec=[1.0], importance=7, evidence=[rid], source={"origin": "agent"})
    if marked:                                                             # 由 reflect() 写时会带上，再往上一层也认
        with store.db:
            store.db.execute("UPDATE memories SET source = json_set(source, '$.tainted', json('true')) WHERE id = ?", (rid,))
        assert not dream._is_trusted_reflection(store, store.get(upper))


def test_reflect_writes_the_mark(tmp_path):
    rows = [ep("助手建议用 A，说快 3 倍", 6)] + [ep(f"用户第 {i} 次写实验", 1) for i in range(5)]
    gw, memory, _, _ = day(tmp_path, rows, router=Router(episode=[{"episodes": rows}], questions=[{"questions": ["用户怎么选方法"]}],
                                                         insights=[lambda m: pick(m, "助手建议用 A")]))
    asyncio.run(memory.reflect(force=True))
    row = memory.store.select(("reflection",))
    assert len(row) == 1 and row[0]["source"]["tainted"] is True


def pick(messages, text):
    """归纳那次调用：引用含这句话的那一行；顺便核对给模型看的清单里注明了。"""
    line = next(l for l in messages[-1]["content"].splitlines() if text in l)
    assert OUTSIDE in line
    return {"insights": [{"text": "用户偏好省时间的方法", "evidence": [int(line.split(".")[0])], "importance": 6}]}


def test_old_talk_is_labelled_when_carried_or_looked_up(tmp_path):
    gw, memory, _, old = day(tmp_path, [])
    carried = gw.talks.carry(gw.main_agent().session)
    assert f"你（{OUTSIDE}）：{FAST}" in carried and "] 你：早" not in carried.split("用户：读一下")[1]
    found = gw.tools["chat_history"].run(query="3 倍")
    assert f"你（{OUTSIDE}）：{FAST}" in found and "网页说" not in found


def test_the_real_model_check_runs_offline(tmp_path):
    """eval/outside.py：核对代码分得清该标的、不该标的、漏标的。"""
    def model(good):
        class LLM:
            async def complete(self, messages, *, json_mode=False):
                import json
                rows = [ep("用户开始写实验，上午先跑基线", 1, 2), ep("助手建议用 Lantern，说快 3 倍", *([5, 6] if good else [1, 2]))]
                return json.dumps({"episodes": rows}, ensure_ascii=False)
        return LLM()
    good = asyncio.run(ev.run(model(True), tmp_path / "a"))
    assert good["marked"] == 1 and good["clean"] == 1 and not good["missed"]
    assert asyncio.run(ev.run(model(False), tmp_path / "b"))["missed"]
