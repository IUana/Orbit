"""弄懂一篇论文（D94 ③）：接着问回原文里找、挑概念变成知识点、按论文出题。论文、对话都是编的，不联网。"""
import asyncio
import json

import pytest

from helpers import ask_page, call
from myagent.extensions.learning import answers, paper_concepts, quiz
from myagent.extensions.papers.ask import find, load, whole
from myagent.extensions.papers.paper_text import parse_html, parse_pdf
from myagent.llm import FakeLLM
from myagent.personal.channels import Inbound
from myagent.personal.ext import ToolError
from myagent.session import Session
from test_papers_read import Desk, PAPER_PDF, answer, page, pdf

FOUND = {"points": [{"text": "均值超过 0.7 就停", "quote": "the mail is dropped once the running mean passes 0.7"},
                    {"text": "编的一条", "quote": "This sentence is nowhere in the paper at all"}], "unsaid": "没说换成中文邮件会怎样，见 https://a.example/x"}
PICKED = {"concepts": [
    {"name": "开头过滤（skim filter）", "what": {"text": "只读开头就判断要不要拦下来的过滤器", "from": 4}, "how": {"text": "每个词打一个分，均值过线就停", "from": 5}, "why": "换个模型也用得上"},
    {"name": "判定延迟", "what": {"text": "从开头到拦下来读了多少词，这里是 18 个", "from": 1}, "how": {"text": "编的数字 77", "from": 1}, "why": "取舍都绕着它"},
    {"name": "没有依据的概念", "what": {"text": "随便写的", "from": 99}, "why": "x"}]}


class Study(Desk):
    """按提示词分开回：读论文、回原文找、挑概念是三种调用。"""

    def __init__(self, tmp_path, *, found=FOUND, picked=PICKED, **over):
        self.found, self.picked, self.asked = found, picked, []
        super().__init__(tmp_path, replies=self.reply, **over)

    def reply(self, messages):
        prompt = messages[0]["content"]
        kind = next((k for k in ("论文答疑员", "选概念员", "科研对照员") if k in prompt), "")
        self.asked.append((kind, prompt))
        got = {"论文答疑员": self.found, "选概念员": self.picked}.get(kind, answer())
        if isinstance(got, Exception):
            raise got
        return json.dumps(got, ensure_ascii=False)

    async def wait(self):
        await super().wait()
        while self.gw.background:
            await asyncio.gather(*self.gw.background)

    def read(self, text="2611.00001"):
        self.do("papers_add", text=text)
        return self.store.db.execute("SELECT key FROM paper_reads WHERE state = 'ready' ORDER BY read_at DESC").fetchone()[0]

    def ask(self, **kw):
        return asyncio.run(self.gw.tools["paper_ask"].run(**kw))

    def pick(self, key):
        assert self.do("papers_share", key=key, want="learning")["taken"]
        return ask_page(self.gw, "concepts_page", key=key)

    def add(self, key, picks):
        return self.do("concepts_add", key=key, no=1, picks=picks)

    def calls(self, kind):
        return [p for k, p in self.asked if k == kind]


# ---------------- 接着聊 ----------------
def test_a_follow_up_goes_back_to_the_paper_and_says_what_it_does_not_cover(tmp_path):
    d = Study(tmp_path)
    key = d.read()
    out = d.ask(paper=1, question="什么时候停？换成中文邮件还行吗？")
    assert "均值超过 0.7 就停（§1.1）" in out and "论文没讲：没说换成中文邮件会怎样" in out and "a.example" not in out
    assert "编的一条" not in out and "mail is dropped once" not in out                     # 对不上的删了；原文不进对话
    assert out.startswith("<external_content") and "我的推断：" in out.split("</external_content>")[1]
    prompt, = d.calls("论文答疑员")
    assert "Raw logs are listed here" in prompt and "Whole mail filters" not in prompt      # 附录也看，参考文献不看
    got, = ask_page(d.gw, "papers_note", key=key)["asks"]
    assert got["points"][0]["hit"].endswith("0.7") and got["dropped"] == 1 and got["all"]      # 页面上能点开原文
    tool = d.gw.tools["paper_ask"]
    assert tool.untrusted and tool.read_only


def test_without_a_question_the_checked_note_is_given_and_without_a_number_a_list(tmp_path):
    d = Study(tmp_path)
    with pytest.raises(ToolError, match="还没有读好的论文"):
        d.ask()
    d.read()
    out = d.ask(paper=1)
    assert "关键想法：" in out and "（§1.1）" in out and not d.calls("论文答疑员")            # 不带问题不花钱
    assert "#1 只看开头的垃圾邮件过滤" in d.ask(question="那篇讲垃圾邮件的")
    with pytest.raises(ToolError, match="没有编号 9"):
        d.ask(paper=9, question="x")


def test_nothing_found_not_matched_and_not_fully_read_are_different_things(tmp_path):
    ask = lambda p, reply: asyncio.run(find(FakeLLM(completions=lambda m: json.dumps(reply)), p, "x"))
    web = parse_html(page())
    assert ask(web, {"points": [], "unsaid": ""}) == {"points": [], "unsaid": "", "dropped": 0, "all": True}
    assert ask(web, {"points": [{"text": "日志在附录里", "quote": "Raw logs are listed here for completeness"}]})["points"][0]["where"] == "附录 3"
    paper = parse_pdf(PAPER_PDF)
    assert whole(paper)[1] is False and not any("Doe" in b.text for b in whole(paper)[0].blocks)      # PDF 的附录和参考文献分不开：不看，也不说“论文没讲”
    with pytest.raises(ToolError, match="没有按格式"):
        ask(web, {"answer": "x"})
    d = Study(tmp_path, found={"points": [{"text": "编的", "quote": "This sentence is nowhere in the paper at all"}], "unsaid": ""})
    d.read()
    out = d.ask(paper=1, question="有没有代码？")
    assert "都和原文对不上" in out and "\n论文没讲：" not in out


def test_a_dead_reader_or_a_missing_text_never_turns_into_an_answer(tmp_path):
    d = Study(tmp_path, found=TimeoutError("x"))
    key = d.read()
    with pytest.raises(ToolError, match="不要凭印象"):
        d.ask(paper=1, question="什么时候停？")
    (d.lib.folder(key) / "text.json").unlink()
    with pytest.raises(ToolError, match="原文不在"):
        d.ask(paper=1, question="什么时候停？")
    assert ask_page(d.gw, "papers_note", key=key)["asks"] == []


def test_a_forgotten_question_is_not_shown_again(tmp_path):
    d = Study(tmp_path)
    key = d.read()
    d.gw.main_agent().session.add_message({"role": "user", "content": "什么时候停？"}, raw="什么时候停？")
    d.ask(paper=1, question="什么时候停？")
    assert len(ask_page(d.gw, "papers_note", key=key)["asks"]) == 1
    d.store.kv_set(f"not_memory:{d.gw.main_agent().session.path.name}", [[0, 99]])
    assert ask_page(d.gw, "papers_note", key=key)["asks"] == []


def test_the_whole_turn_reads_the_paper_and_keeps_the_page_text_out_of_memory(tmp_path):
    d = Study(tmp_path)
    d.read()
    d.gw.llm.script = [{"tool_calls": [call("a1", "paper_ask", paper=1, question="什么时候停？")]}, "均值过 0.7 就停（§1.1）。\n我的推断：换中文要重新扫。"]

    async def go():
        await d.gw.handle(Inbound("fake", "聊聊论文 #1：什么时候停？"))
        await d.gw.main_task
        await d.gw.memory.drain()
    asyncio.run(go())
    session = d.gw.main_agent().session
    assert session.holds_external() and "我的推断" in d.gw.channels["fake"].replies[-1]
    assert not any("我的推断" in t["text"] for t in session.transcript())                      # 读外部内容那一轮的回复不进经历


def test_old_libraries_get_numbers_in_the_order_papers_came_in(tmp_path):
    d = Study(tmp_path)
    d.read()
    with d.store.db:
        d.store.db.execute("DROP TRIGGER paper_no")
        d.store.db.execute("ALTER TABLE paper_reads DROP COLUMN no")
        d.store.db.execute("INSERT INTO paper_reads(key, norm, title, state, added_at) VALUES('old', 'old', 'Old', 'queued', 5)")
    from myagent.extensions.papers.library import Library
    lib = Library(d.lib.orbit)
    assert [(r["key"], r["no"]) for r in lib.rows("1 ORDER BY no")] == [("old", 1), ("arxiv:2611.00001", 2)]
    Library(d.lib.orbit)                                                                       # 再开一次不重编，之后加的接着编
    with d.store.db:
        d.store.db.execute("INSERT INTO paper_reads(key, norm, title, state, added_at) VALUES('new', 'new', 'New', 'queued', 1)")
    assert [r["no"] for r in lib.rows("1 ORDER BY no")] == [1, 2, 3] and lib.row("new")["no"] == 3


# ---------------- 概念 ----------------
def test_concepts_are_picked_only_when_the_page_asks_and_each_has_a_source(tmp_path):
    d = Study(tmp_path)
    key = d.read()
    assert not d.calls("选概念员") and ask_page(d.gw, "concepts_page", key=key)["state"] == "none"      # 没打开的不花钱
    view = d.pick(key)
    assert [it["name"] for it in view["items"]] == ["开头过滤（skim filter）", "判定延迟"]              # 没有依据的整个不要
    skim, delay = view["items"]
    assert skim["what"]["where"] == "§1.1" and skim["what"]["hit"] and delay["how"] is None              # 对不上数字的那一句不要
    assert not skim["added"] and d.store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 0     # 不勾就什么都不建
    assert not d.calls("科研对照员")


def test_ticking_writes_a_note_with_its_source_and_counts_as_nothing_learned(tmp_path):
    d = Study(tmp_path)
    key = d.read()
    d.pick(key)
    res = d.add(key, "1")
    assert "加进知识点了：开头过滤" in res["text"] and [it["added"] for it in res["items"]] == [True, False]
    text = next((d.vault / "Spots").glob("*.md")).read_text(encoding="utf-8")
    assert "只读开头就判断" in text and "## 出处\n论文《只看开头的垃圾邮件过滤》（§1.1）https://arxiv.org/abs/2611.00001" in text
    assert "mail is dropped once" not in text
    sp = dict(d.store.db.execute("SELECT * FROM spots").fetchone())
    assert sp["level"] == 0 and sp["last_review"] is None and sp["path"].startswith("Spots/")
    assert d.store.db.execute("SELECT COUNT(*) FROM mastery_events").fetchone()[0] == 0
    d.add(key, "全部")
    assert d.store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 2                          # 勾过的不重复建


def test_an_existing_concept_is_recognised_and_its_note_is_left_alone(tmp_path):
    from myagent.extensions.learning.notes import write_spot
    d = Study(tmp_path)
    write_spot(d.vault, d.store, d.clock, "Spots/判定延迟.md", "---\nid: s1\n---\n# 判定延迟\n我自己写的\n", note_id="s1", title="判定延迟")
    key = d.read()
    d.pick(key)
    assert "- 判定延迟" in d.calls("选概念员")[0].split("\n<existing>\n")[1]
    item = ask_page(d.gw, "concepts_page", key=key)["items"][1]
    assert item["spot"]["id"] == "s1" and not item["added"]
    d.add(key, "2")
    assert "我自己写的" in (d.vault / "Spots/判定延迟.md").read_text(encoding="utf-8")
    assert paper_concepts.adopted(d.store, 1) == ["s1"]


def test_words_the_user_does_not_want_and_failures(tmp_path):
    d = Study(tmp_path)
    d.store.kv_set("dismissed_concepts", ["判定延迟"])
    key, good = d.read(), d.picked
    d.picked = {"oops": 1}
    assert "没有按格式" in d.pick(key)["error"]
    assert "还没有挑过概念" in d.add(key, "1")["text"]
    d.picked = RuntimeError("x")
    view = d.pick(key)
    assert view["state"] == "error" and "没挑成" in view["error"]
    d.picked = good
    assert len(d.pick(key)["items"]) == 1
    d.add(key, "1")
    d.picked = RuntimeError("x")
    view = d.pick(key)
    assert view["state"] == "ready" and view["items"][0]["added"]                                # 以前挑好的还在


def test_only_the_user_can_add_concepts_and_the_command_does_the_same(tmp_path):
    d = Study(tmp_path)
    key = d.read()
    d.pick(key)
    assert "paper_concepts_add" not in d.gw.tools

    async def cmd(text):
        await d.gw.handle(Inbound("fake", text))
        return d.gw.channels["fake"].replies[-1]
    assert "1. 开头过滤" in asyncio.run(cmd("/沉淀 论文 1"))
    assert "加进知识点了：判定延迟" in asyncio.run(cmd("/沉淀 论文 #1 2"))
    assert "只有 2 个概念" in asyncio.run(cmd("/沉淀 论文 1 7"))


# ---------------- 考考我 ----------------
def _grade(d, said, result):
    return quiz.grade(d.store, d.clock, result=result, quote=said, where={"session": "s.jsonl", "start": 0, "stop": 9, "turns": [said], "question": "？"}, vault_root=d.vault)


def test_the_quiz_asks_to_explain_first_and_a_new_scene_only_after_that(tmp_path):
    d = Study(tmp_path)
    key = d.read()
    d.pick(key)
    with pytest.raises(ValueError, match="还没有加进知识点的概念"):
        quiz.begin(d.store, d.clock, "论文 1")
    d.add(key, "全部")
    assert quiz.begin(d.store, d.clock, "论文 #1", vault_root=d.vault)["n"] == 2
    ask = lambda: quiz.next_item(d.store, d.clock, event_index=0, vault_root=d.vault)
    first = ask()
    assert "开头过滤" in first and "题型：解释" in first and "只读开头就判断" in first
    _grade(d, "边读边打分，过线就停", "correct")
    assert "开头过滤" in (second := ask()) and "题型：应用" in second and "第 2/3 题" in second
    _grade(d, "客服机器人里可以先放前几个词", "correct")
    assert "判定延迟" in ask()
    _grade(d, "就是网络慢", "incorrect")
    assert "所有题都考完了" in ask()                                                             # 没讲对的不接着考应用
    levels = dict(d.store.db.execute("SELECT title, level FROM spots").fetchall())
    assert levels == {"开头过滤（skim filter）": 3, "判定延迟": 0}
    assert len(answers._rows(d.store)) == 3
    state = {it["name"]: it["spot"] for it in ask_page(d.gw, "concepts_page", key=key)["items"]}
    assert state["开头过滤（skim filter）"]["level"] == 3 and state["判定延迟"]["seen"]
    _, items = quiz.select_items(d.store, d.clock, "论文 1")
    assert items[0]["qtype"] != "explain" and not items[0].get("then") and items[1]["then"] == "apply"      # 达标的照平常出题


def test_papers_and_learning_do_not_need_each_other(tmp_path):
    d = Study(tmp_path)
    key = d.read()
    d.gw.ext.run_command("disable learning")
    assert d.do("papers_share", key=key, want="learning")["taken"] is False
    assert "均值超过 0.7" in d.ask(paper=1, question="什么时候停？")
