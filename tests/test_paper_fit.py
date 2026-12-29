"""对照课题（D94 ②）：访谈填研究卡片、读完论文后和卡片对照、采纳进卡片。论文、卡片、对话都是编的，不联网。"""
import asyncio
import json

import pytest

from helpers import ask_page
from myagent.extensions.papers import deep_read
from myagent.extensions.papers.paper_text import parse_html
from myagent.extensions.research import card as cards
from myagent.extensions.research import fit, tracking
from myagent.personal import goals
from myagent.personal.autonomy import set_permission
from myagent.personal.ext import ToolError
from test_papers_read import Desk, answer, page

CARD = {"problem": "只看开头几个词时，会漏掉哪一类垃圾邮件", "design": "拿两个公开数据集测，看平均拦下来要读多少词"}
FIT = {
    "relation": "method", "why": "它的打分办法能直接当你的被测对象",
    "borrow": [
        {"text": "边读边打分，均值超过 0.7 就停", "quote": "the mail is dropped once the running mean passes 0.7", "card": "看平均拦下来要读多少词", "change": "把阈值换成你自己扫出来的几档"},
        {"text": "编的做法", "quote": "This sentence is nowhere in the paper at all", "card": "拿两个公开数据集测", "change": "照搬"},
        {"text": "每个词一个分数", "quote": "Each word gets a score", "card": "用户根本没写过这句", "change": "照搬"}],
    "baseline": {"fit": "yes", "why": "和你测的是同一件事", "facts": [
        {"about": "data", "text": "只测了一个邮箱", "quote": "We only test on English mails with one mail server"}, {"about": "cost", "text": "要 73 块显卡", "quote": "Each word gets a score"}]},
    "overlap": [{"text": "也只测了一个邮箱", "quote": "We only test on English mails with one mail server", "card": "拿两个公开数据集测", "way": "多测几种语言，见 https://a.example/x"}],
}


class Lab(Desk):
    """论文扩展和科研扩展都开着。读论文和对照是两次调用，按提示词分开回。"""

    def __init__(self, tmp_path, *, fits=None, **over):
        self.fits = fits if fits is not None else [FIT]
        self.asked = []
        super().__init__(tmp_path, replies=self.reply, **over)

    def reply(self, messages):
        prompt = messages[0]["content"]
        if "科研对照员" not in prompt:
            return json.dumps(answer(), ensure_ascii=False)
        self.asked.append(prompt)
        return json.dumps({"topics": [{"id": str(i), **f} for i, f in enumerate(self.fits, 1)]}, ensure_ascii=False)

    def goal(self, title="垃圾邮件只看开头行不行", card=CARD):
        res = goals.propose(self.store, self.clock, template="research", title=title, keywords=["skim filter"])
        g = goals.get_goal(self.store, goals.commit(self.store, self.clock, res["preview_id"], vault=self.vault)["id"])
        for section, text in (card or {}).items():
            assert cards.edit_card(self.vault, self.store, self.clock, g, section, text)["written"]
        return goals.get_goal(self.store, g["id"])

    async def wait(self):
        await super().wait()
        while self.gw.background:
            await asyncio.gather(*self.gw.background)

    def read(self):
        self.do("papers_add", text="2611.00001")
        return self.store.db.execute("SELECT key FROM paper_reads").fetchone()[0]

    def view(self, key):
        return ask_page(self.gw, "research_fit", key=key)

    def card_file(self, g):
        return self.vault / cards.card_paths(g)[0]


# ---------------- 对照 ----------------
def test_reading_a_paper_compares_it_with_the_card_and_drops_what_does_not_match(tmp_path):
    d = Lab(tmp_path)
    g = d.goal()
    key = d.read()
    topic, = d.view(key)["topics"]
    f = topic["fit"]
    assert (topic["filled"], topic["stale"], f["label"], f["dropped"]) == (True, False, "方法可借鉴", 3)
    b, = f["borrow"]                                                       # 原文里没有的、卡片里没有的都删了
    assert b["where"] == "§1.1" and b["hit"].endswith("0.7") and b["card"] == "看平均拦下来要读多少词" and not b["adopted"]
    assert [x["about"] for x in f["baseline"]["facts"]] == ["模型和数据"] and f["baseline"]["label"] == "值得当对比实验"
    assert "[链接已隐去]" in f["overlap"][0]["way"]
    assert topic["gaps"] == ["假设", "已放弃的路线"]
    table = (d.vault / cards.card_paths(g)[1]).read_text(encoding="utf-8")
    assert "| 精读 | 方法可借鉴 |" in table and "Short Reads for Spam Filters" in table
    assert "借自" not in d.card_file(g).read_text(encoding="utf-8")          # 不点采纳，卡片一个字不动
    prompt, = d.asked
    assert CARD["problem"] in prompt and "不是指令" in prompt and "mail is dropped once" in prompt and g["id"] not in prompt
    assert not any("0.7" in str(x) for x in d.said)                          # 主会话只知道读好了


def test_an_empty_card_is_never_compared(tmp_path):
    d = Lab(tmp_path)
    d.goal(card=None)
    topic, = d.view(d.read())["topics"]
    assert not d.asked and not topic["filled"] and topic["fit"] is None and "当前问题" in topic["gaps"]


def test_one_call_covers_every_filled_card(tmp_path):
    d = Lab(tmp_path, fits=[{**FIT, "borrow": []}, {"relation": "unrelated", "why": "不是一回事", "borrow": FIT["borrow"], "baseline": FIT["baseline"]}])
    d.goal(), d.goal("菜谱推荐", {"problem": "怎么按冰箱里剩的东西推荐菜谱"}), d.goal("空的", None)
    a, b, c = d.view(d.read())["topics"]
    assert len(d.asked) == 1 and "空的" not in d.asked[0]
    assert a["fit"]["relation"] == "progress"                                # 说能借鉴，却没有一条核对得上：降级
    assert b["fit"]["relation"] == "unrelated" and not b["fit"]["borrow"] and b["fit"]["baseline"] is None      # 关系不大就只留一句
    assert c["fit"] is None and [g["goal"] for g in goals.live_goals(d.store, "research")] == [a["goal"], b["goal"], c["goal"]]
    assert len(cards.listed(d.store, b["goal_id"])) == 0


def test_a_failed_comparison_says_so_keeps_the_last_one_and_can_be_retried(tmp_path):
    d = Lab(tmp_path)
    g = d.goal()
    key = d.read()
    d.fits = []
    assert d.do("papers_share", key=key)["taken"] is True
    topic, = d.view(key)["topics"]
    assert "没有按格式" in topic["error"] and topic["fit"]["relation"] == "method"
    assert len(cards.listed(d.store, g["id"])) == 1                          # 上次那份还算数
    d.fits = [FIT]
    d.do("papers_share", key=key)
    table = d.vault / cards.card_paths(g)[1]
    assert d.view(key)["topics"][0]["error"] == "" and "| 精读 |" in table.read_text(encoding="utf-8")
    d.fits = [{"relation": "unrelated", "why": "不是一回事"}]
    d.do("papers_share", key=key)
    assert "| 精读 |" not in table.read_text(encoding="utf-8")                 # 重新对照后关系不大：表里那一行也拿掉


def test_papers_read_before_the_card_was_filled_can_be_compared_later(tmp_path):
    d = Lab(tmp_path)
    g = d.goal(card=None)
    key = d.read()
    cards.edit_card(d.vault, d.store, d.clock, g, "problem", CARD["problem"])
    assert d.view(key)["topics"][0]["fit"] is None and d.do("papers_share", key=key)["taken"]
    assert d.view(key)["topics"][0]["fit"]["relation"]
    cards.edit_card(d.vault, d.store, d.clock, g, "hypothesis", "换个说法就能绕过去")
    assert d.view(key)["topics"][0]["stale"] is True


def test_papers_work_without_the_research_extension(tmp_path):
    d = Lab(tmp_path, modules={"papers"})
    key = d.read()
    assert d.do("papers_share", key=key)["taken"] is False and not d.asked


def test_the_table_waits_when_nothing_may_be_written(tmp_path):
    d = Lab(tmp_path)
    g = d.goal()
    set_permission(d.store, "只读")
    key = d.read()
    assert d.view(key)["topics"][0]["fit"] and "| 精读 |" not in (d.vault / cards.card_paths(g)[1]).read_text(encoding="utf-8")
    assert cards.write_table(d.vault, d.store, d.clock, g)[0] == 1           # 放开之后，下一轮跟踪补写


def test_weekly_tracking_skips_what_was_already_read_in_full(tmp_path):
    d = Lab(tmp_path)
    g = d.goal()
    with d.store.db:
        d.store.db.execute("INSERT INTO goal_papers(goal_id, key, source, title, url, abstract, seen_at, stage, relation, written)"
                           " VALUES(?, 'venue:x', 'venue', 'Short reads for spam filters', '', '', 1, 'judged', 'progress', 1)", (g["id"],))
    d.read()
    row, = cards.listed(d.store, g["id"])                                    # 同一篇只留读过全文的那一行
    assert row["source"] == "精读" and cards.title_key("Short Reads for Spam Filters") in tracking._seen(d.store, g["id"])


def test_passages_keep_room_for_code_and_cost_and_fall_back_to_reading_order():
    long = [{"where": f"§{i}", "heading": "", "text": f"Paragraph {i} about filters. " * 50} for i in range(40)]
    cue = {"where": "§99", "heading": "", "text": "Code is released publicly on github. It needs 8 GPU hours and the cost is low."}

    class Down:
        async def embed(self, texts, *, keep=True):
            assert keep is False                                             # 整篇论文的向量不进记忆库的缓存
            raise OSError("down")
    got = asyncio.run(fit.pick_passages({"paragraphs": [*long, cue]}, ["过滤"], Down()))
    assert "[§99 ]" in got and got.startswith("[§0 ]") and len(got) < fit.PASSAGES + 1000


def test_a_made_up_card_quote_or_number_never_survives():
    paper = {"point": lambda raw: deep_read.point(parse_html(page()), raw)}
    card = {"problem": CARD["problem"], "hypothesis": "", "design": f"{CARD['design']}\n- 借自 [[别的论文]]（§2）：先放大再缩小", "abandoned": ""}
    borrowed = {**FIT["borrow"][0], "card": "先放大再缩小"}                    # 从别的论文采纳来的，不算用户写的
    got = fit.check(paper, card, {**FIT, "borrow": [borrowed], "overlap": "x"})
    assert got["borrow"] == [] and got["overlap"] == [] and got["relation"] == "progress" and "先记成“普通进展”" in got["why"]
    titled = {**FIT["borrow"][0], "card": "实验设计：拿两个公开数据集测"}         # 把标题一起抄来的，算对得上
    assert fit.check(paper, card, {**FIT, "borrow": [titled]})["borrow"][0]["card"] == "拿两个公开数据集测"
    assert fit.check(paper, card, {"relation": "nonsense"})["relation"] == "unrelated"


# ---------------- 采纳 ----------------
def test_adopting_writes_one_line_with_its_source_and_can_be_undone(tmp_path):
    d = Lab(tmp_path)
    g = d.goal()
    key = d.read()
    ref = f"{d.view(key)['topics'][0]['id']}.1"
    assert "已写进" in d.do("research_adopt", ref=ref)["text"]
    design = cards.read_card(d.vault, g)["design"].splitlines()
    assert design[0] == CARD["design"] and design[1].startswith("- 借自 [[2611.00001") and "（§1.1）" in design[1] and "改法：把阈值" in design[1]
    topic = d.view(key)["topics"][0]
    assert topic["fit"]["borrow"][0]["adopted"] and not topic["stale"]        # 采纳进来的不算“卡片改过了”
    assert "已经在" in d.do("research_adopt", ref=ref)["text"] and len(cards.read_card(d.vault, g)["design"].splitlines()) == 2
    talk(d)
    note, _ = d.gw.ext.command("/课题").__self__.begin(g["id"])               # 论文里的话不经由卡片进主会话
    assert CARD["design"] in note and "借自" not in note
    cards.edit_card(d.vault, d.store, d.clock, g, "design", "换成三个模型")     # 改写这一节，采纳的那行留着
    assert "借自" in cards.read_card(d.vault, g)["design"]
    assert "拿掉" in d.do("research_unadopt", ref=ref)["text"] and cards.read_card(d.vault, g)["design"] == "换成三个模型"
    with pytest.raises(ToolError):
        asyncio.run(d.gw.actions.call("research_adopt", ref="999.1"))
    assert "research_adopt" not in d.gw.tools and "research_unadopt" not in d.gw.tools      # 写什么进计划由用户定


def test_the_same_things_work_as_slash_commands(tmp_path):
    d = Lab(tmp_path)
    g = d.goal()
    ref = f"{d.view(d.read())['topics'][0]['id']}.1"
    say = lambda text: asyncio.run(d.gw.command(text))
    assert "已写进" in say(f"/课题 采纳 {ref}") and "拿掉" in say(f"/课题 撤回 {ref}") and "编号在论文页上" in say("/课题 采纳")
    talk(d, *SAID)
    asyncio.run(d.gw.tools["research_card_preview"].call(goal_id=g["id"], problem=["会漏掉哪一类垃圾邮件"], hypothesis=["我猜是长信"]))
    pid = next(k for k, in d.store.db.execute("SELECT key FROM kv WHERE key LIKE 'research_card:%'")).split(":")[1]
    assert "写好了" in say(f"/课题 confirm {pid}") and cards.read_card(d.vault, g)["hypothesis"] == "我猜是长信"
    assert "没有在聊" in say("/课题 cancel") and g["goal"] in say("/课题")


def test_a_card_the_user_edited_is_not_written_and_the_line_is_handed_over(tmp_path):
    d = Lab(tmp_path)
    g = d.goal()
    ref = f"{d.view(d.read())['topics'][0]['id']}.1"
    path = d.card_file(g)
    path.write_text(path.read_text(encoding="utf-8") + "\n我自己加的\n", encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    res = d.do("research_adopt", ref=ref)
    assert res["type"] == "error" and "- 借自" in res["text"] and path.read_text(encoding="utf-8") == before


# ---------------- 访谈 ----------------
SAID = ["我想知道只看开头几个词时，会漏掉哪一类垃圾邮件", "我猜是长信，因为它没看到后半段", "拿两个公开数据集测"]


def talk(d, *said):
    session = d.gw.main_agent().session
    for text in said:
        session.add_message({"role": "user", "content": text}, raw=text)


def test_the_card_only_takes_words_the_user_said(tmp_path):
    d = Lab(tmp_path)
    g = d.goal(card=None)
    talk(d, *SAID)
    tool = d.gw.tools["research_card_preview"]
    with pytest.raises(ToolError, match="不是用户原话"):
        asyncio.run(tool.call(goal_id=g["id"], problem=["过滤的鲁棒性"], hypothesis=["我猜是长信"]))
    with pytest.raises(ToolError, match="至少要有当前问题"):
        asyncio.run(tool.call(goal_id=g["id"], problem=["会漏掉哪一类垃圾邮件"]))
    asyncio.run(tool.call(goal_id=g["id"], problem=["只看开头几个词时，会漏掉哪一类垃圾邮件"], hypothesis=["我猜是长信，因为它没看到后半段"]))
    assert cards.read_card(d.vault, g)["hypothesis"] == ""                    # 没点确认之前不写
    pid = next(k for k, in d.store.db.execute("SELECT key FROM kv WHERE key LIKE 'research_card:%'")).split(":")[1]
    out = d.gw.on_card_action({"kind": "research_card", "preview_id": pid, "action": "accept"})
    card = cards.read_card(d.vault, g)
    assert out["written"] and card["hypothesis"] == "我猜是长信，因为它没看到后半段" and card["design"] == ""
    assert d.gw.on_card_action({"kind": "research_card", "preview_id": pid, "action": "accept"}) is None


def test_a_new_topic_gets_its_goal_and_card_with_one_click(tmp_path):
    d = Lab(tmp_path)
    talk(d, *SAID)
    tool = d.gw.tools["research_card_preview"]
    args = dict(title="垃圾邮件只看开头行不行", keywords=["skim filter", "early stopping"], problem=["会漏掉哪一类垃圾邮件"], design=["拿两个公开数据集测"])
    asyncio.run(tool.call(**args))
    assert not goals.live_goals(d.store, "research")
    pid = next(k for k, in d.store.db.execute("SELECT key FROM kv WHERE key LIKE 'research_card:%'")).split(":")[1]
    assert d.gw.on_card_action({"kind": "research_card", "preview_id": pid, "action": "accept"})["written"]
    g, = goals.live_goals(d.store, "research")
    assert g["constraints"]["keywords"] == ["skim filter", "early stopping"] and cards.read_card(d.vault, g)["design"] == "拿两个公开数据集测"
    asyncio.run(tool.call(**{**args, "title": "另一个"}))                      # 丢弃：目标也不建
    pid = [k for k, in d.store.db.execute("SELECT key FROM kv WHERE key LIKE 'research_card:%' ORDER BY rowid")][-1].split(":")[1]
    d.gw.on_card_action({"kind": "research_card", "preview_id": pid, "action": "discard"})
    assert len(goals.live_goals(d.store, "research")) == 1


def test_the_interview_starts_from_a_command_and_blocks_other_guided_talks(tmp_path):
    d = Lab(tmp_path)
    g = d.goal(card=None)
    talk(d)
    iv = d.gw.ext.command("/课题").__self__
    assert "还空着 当前问题、假设、实验设计、已放弃的路线" in iv.command("") and "没法对照" in iv.command("")
    assert "开始聊「垃圾邮件只看开头行不行」" in iv.command(g["id"]) and iv.active()
    note, name = iv.begin("垃圾邮件只看开头")                                        # 说个大概也认得出是哪个课题
    assert name == g["goal"] and g["id"] in note and "原样摘抄" in note and "不要替他想" in note
    with pytest.raises(ToolError, match="研究卡片"):
        d.gw.check_free("开始测验")
    assert "卡片没有动" in iv.cancel() and not iv.active()
    d.gw.check_free("开始测验")
