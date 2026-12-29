"""研究卡片访谈（D94 ②）：花几分钟聊一聊，用用户的原话把研究卡片填上。

对照论文全靠这张卡片，而建目标时写的只是骨架。做法和 /复盘 一样：主 agent 用自然语言提问，能解释、能追问、能跳过；
代码只守两件事：卡片上的每一条都是用户说过的话（逐条核对），写进去要用户点确认。
还没有目标的课题，也从这里开始：确认时先建科研目标（检索词、每周跟踪都和平时一样），再写卡片，只点一次。
"""
import uuid

from ...personal import cards, goals
from ...personal.ext import Action, ToolError, params, sub
from ...personal.memory.text import check_verbatim, squeeze
from .card import CARD_SECTIONS, SECTION, filled, own_card, read_card, replacing, rewrite_card

ACTIVE = "research_interview"           # kv：正在进行的访谈 {session, goal_id, topic}
MAX_ITEMS = 6
USAGE = "用法：/课题 看全部 · /课题 <编号，或新课题的一句话> 开始访谈 · cancel · confirm|discard <预览 id>"
ASK = {"problem": "现在到底想回答什么问题、为什么要紧", "hypothesis": "猜答案会是什么、凭什么这么猜",
       "design": "打算怎么验证：用什么模型和数据、跟谁比、看什么指标", "abandoned": "想过或试过、后来放弃的路，为什么放弃"}


def guide(goal: dict | None, topic: str, card: dict | None) -> str:
    """访谈开始时给主 agent 的说明，进会话日志（不变量 2），后面几轮模型都看得到。"""
    if goal:
        have = [f"{label}：{card[key]}" for key, label in CARD_SECTIONS if card[key] and card[key] != goal["goal"]]
        head = (f"课题：{goal['goal']}（目标 id：{goal['id']}）。" + ("卡片上已经有的：\n" + "\n".join(have) + "\n已经有的不用重问，除非用户说要改。"
                                                         if have else "卡片还是空的。"))
        done = f"调用 research_card_preview，goal_id 填 {goal['id']}"
    else:
        head = (f"新课题：{topic}。还没有对应的科研目标，确认卡片时会一起建。" if topic else "用户还没说是哪个课题：先问。")
        done = "调用 research_card_preview，title 填一句话的课题名，keywords 填 3 到 6 个英文检索词（每周查论文用），goal_id 留空"
    return (
        f"【研究卡片访谈开始】{head}\n"
        "目标：几分钟内用用户的原话填好研究卡片，以后每篇论文都拿它对照。访谈已经开始了，不用再调用 research_interview，直接问第一个问题。\n"
        "做法：\n"
        "1. 一次只问一个问题，按这个顺序：" + "；".join(f"{label}（{ASK[key]}）" for key, label in CARD_SECTIONS) + "。\n"
        "2. 回答太笼统就追问一次具体的（哪个模型、哪种条件、怎么算成功），追问也只问一件事，每项最多追一次。用户前面说过的不重复问。\n"
        "3. 用户没听懂或反问时，先解释这一问想知道什么、举个例子，再换个说法问；不要把反问当成答案。\n"
        "4. 用户说跳过、没想好，就跳过这一项，卡片上留空；不要替他想，也不要评价他的想法。用户说不聊了，调用 research_interview_cancel。\n"
        f"5. 至少问清了当前问题和另外一项，就{done}。每一条都原样摘抄用户说过的话（可以截取一段，不能改写、合并、翻译），代码会逐条核对。\n"
        "6. 预览卡发出后，用一句话请用户点确认，不要复述整张卡片。"
    )


class Interview:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock, self.vault = orbit, orbit.store, orbit.clock, orbit.cfg.vault

    def active(self) -> bool:
        """换了一段会话，上一次没聊完的就不算了：每天换一段，不会一直占着。"""
        return (self.store.kv_get(ACTIVE) or {}).get("session") == self.orbit.session_name()

    def actions(self) -> list[Action]:
        quotes = {"type": "array", "items": {"type": "string"}}
        return [
            Action("research_interview", "开始研究卡片访谈：用户想填或更新研究卡片、想把一个研究课题说清楚好拿来对照论文时调用。"
                   "topic 是目标 id，或用户说的课题。返回访谈说明，照着说明一次问一个问题。",
                   lambda topic="": self.begin(topic)[0], params([], topic="string"), auto=True),
            Action("research_card_preview", "研究卡片访谈聊够了时，生成预览卡给用户确认。problem 当前问题 / hypothesis 假设 / design 实验设计 / "
                   "abandoned 已放弃的路线，每一条都原样摘抄用户说过的话，代码会核对；没聊到的不填。已有目标填 goal_id，新课题填 title 和 keywords。",
                   self.preview, params(["problem"], goal_id="string", title="string", keywords=quotes,
                                        **{key: quotes for key, _ in CARD_SECTIONS}), auto=True, tool_guard=self.guard_quotes),
            Action("research_interview_cancel", "用户说不想聊研究卡片了：结束访谈，什么都不写。", self.cancel, params([]),
                   "/课题", sub("cancel", "取消"), auto=True),
        ]

    # ---------------- 开始 ----------------
    def begin(self, topic: str) -> tuple[str, str]:
        """返回 (给 agent 的说明, 课题名)。"""
        self.orbit.check_free("聊研究卡片")
        if not self.vault:
            raise ToolError("还没有设置知识库目录，研究卡片没地方写。先在设置页填上知识库。")
        topic, live = " ".join(str(topic or "").split())[:80], goals.live_goals(self.store, "research")
        key = squeeze(topic)
        found = [g for g in live if topic == g["id"]] or [g for g in live if key and (key in squeeze(g["goal"]) or squeeze(g["goal"]) in key)]
        goal = found[0] if len(found) == 1 else None
        if goal is None and topic and len(live) >= goals.TEMPLATES["research"].limit:
            raise ToolError(f"科研目标已经有 {len(live)} 个了，到上限了。先关掉一个不再跟的，再加新课题。")
        self.store.kv_set(ACTIVE, {"session": self.orbit.session_name(), "goal_id": goal and goal["id"], "topic": topic})
        return guide(goal, topic, goal and own_card(read_card(self.vault, goal))), goal["goal"] if goal else topic

    def cancel(self) -> str:
        was = self.active()
        self.store.kv_set(ACTIVE, None)
        return "好，不聊了，卡片没有动。" if was else "现在没有在聊研究卡片。"

    def command(self, arg: str, channel: str | None = None) -> str:
        """/课题 [编号或课题]：开始访谈；confirm / discard 只有用户能发，不做成工具。"""
        verb, _, rest = arg.strip().partition(" ")
        if verb in ("confirm", "确认", "discard", "丢弃"):
            res = self.on_card({"preview_id": rest.strip(), "action": "accept" if verb in ("confirm", "确认") else "discard"})
            return USAGE if res is None else res.get("text") or "已丢弃，卡片没有动。"
        if not verb:
            return self.overview()
        if self.orbit.busy():
            return "有任务在运行，等它结束（或先 /stop）再开始。"
        try:
            note, name = self.begin(arg)
        except ToolError as e:
            return str(e)
        if channel is not None:             # 不是从渠道来的（测试直接调）：只登记，不启动对话
            self.orbit.kickoff(note)
        return f"开始聊「{name}」的研究卡片，大约 5 分钟。没听懂就问，想跳过就说跳过，随时可以说“不聊了”。"

    def overview(self) -> str:
        lines = []
        for g in goals.live_goals(self.store, "research"):
            card = read_card(self.vault, g)
            gaps = [label for key, label in CARD_SECTIONS if not card[key] or card[key] == g["goal"]]
            lines.append(f"- `{g['id']}` {g['goal']}：" + (f"还空着 {'、'.join(gaps)}" if gaps else "四项都填了")
                         + ("" if filled(card, g) else "，读论文时没法对照"))
        return "\n".join([*(lines or ["还没有科研课题。"]), USAGE])

    # ---------------- 预览、确认 ----------------
    def guard_quotes(self, **kw):
        given = {key: _items(kw.get(key)) for key, _ in CARD_SECTIONS}
        if bad := check_verbatim(given, [t["text"] for t in self.orbit.session.user_turns()]):
            raise ToolError("下面这些不是用户原话（核对时已忽略空白和标点）：" + "；".join(f"「{b[:60]}」" for b in bad)
                            + "。请改成原样摘抄用户说过的话，或者删掉；缺的内容再问用户。")

    async def preview(self, goal_id: str = "", title: str = "", keywords=None, **sections) -> str:
        given = {key: items for key, _ in CARD_SECTIONS if (items := _items(sections.get(key)))}
        labels = dict(CARD_SECTIONS)
        if "problem" not in given or len(given) < 2:
            raise ToolError("至少要有当前问题，再加假设、实验设计、已放弃的路线里的一项。还缺的话继续问用户，不要自己补。")
        texts = {key: "\n".join(f"- {x}" for x in items) if len(items) > 1 else items[0] for key, items in given.items()}
        for key, text in texts.items():
            if len(given[key]) > MAX_ITEMS or len(text) > SECTION:
                raise ToolError(f"「{labels[key]}」太长了：最多 {MAX_ITEMS} 条、一共 {SECTION} 字。请只截取关键的几句。")
            if blocked := self.store.check_write(text):
                raise ToolError(f"「{labels[key]}」里有不能保存的内容（{blocked}），请去掉那一句。")
        draft, extra = {"texts": texts, "status": "pending"}, []
        if goal_id.strip():
            goal = goals.get_goal(self.store, goal_id)
            if goal["constraints"].get("template") != "research":
                raise ToolError("只有科研跟踪目标有研究卡片。")
            draft["goal_id"], name, card = goal["id"], goal["goal"], own_card(read_card(self.vault, goal))
        else:                                # 新课题：先出一份目标草稿，确认时一起建
            res = goals.propose(self.store, self.clock, template="research", title=title, keywords=keywords)
            draft["goal_preview"], name, card = res["preview_id"], res["title"], {}
            extra = ["**确认后同时开始每周跟踪**：", *goals.TEMPLATES["research"].preview(res, self.clock)]
        body = []
        for key, text in texts.items():
            old = card.get(key, "")
            body += [f"**{labels[key]}**", text, *([f"（换掉现在写的：{old[:120]}）"] if old and old != name and old != text else []), ""]
        empty = [label for key, label in CARD_SECTIONS if key not in texts and not card.get(key)]
        markdown = "\n".join([*body, *([f"没聊到、先空着：{'、'.join(empty)}", ""] if empty else []), *extra]).strip()
        pid = f"rcp-{uuid.uuid4().hex[:8]}"
        self.store.kv_set(f"research_card:{pid}", draft)
        self.store.kv_set(ACTIVE, None)
        hint = f"\n\n发 `/课题 confirm {pid}` 写进卡片，或 `/课题 discard {pid}` 不写。"
        if await self.orbit.show_card(cards.preview(f"研究卡片：{name}", markdown, "research_card", pid, "写进研究卡片"), markdown + hint):
            return f"研究卡片的预览会跟在你这条回复后面发给用户（id={pid}）。用一句话请用户点确认，不要复述整张卡片。"
        return markdown + hint

    def on_card(self, value: dict) -> dict | None:
        key = f"research_card:{value.get('preview_id')}"
        draft = self.store.kv_get(key)
        if not draft or draft["status"] != "pending":
            return None
        if value.get("action") != "accept":
            if "goal_preview" in draft:
                goals.discard(self.store, draft["goal_preview"])
            self.store.kv_set(key, {**draft, "status": "discarded"})
            return {"discarded": True}
        if "goal_preview" in draft:
            made = goals.commit(self.store, self.clock, draft["goal_preview"], vault=self.vault)
            if not made.get("id"):
                return {"written": False, "tell": True, "text": goals.describe_commit(made)}
            draft = {"texts": draft["texts"], "status": "pending", "goal_id": made["id"]}
            self.store.kv_set(key, draft)            # 目标建好了：下面写卡片万一出错，再点一次不会重复建
        goal = goals.get_goal(self.store, draft["goal_id"])
        try:
            res = rewrite_card(self.vault, self.store, self.clock, goal, {k: replacing(t) for k, t in draft["texts"].items()})
        except ValueError as e:
            return {"written": False, "tell": True, "text": str(e)}
        self.store.kv_set(key, {**draft, "status": "committed"})
        if not res["written"]:
            labels = dict(CARD_SECTIONS)
            return {"written": False, "tell": True, "text": f"这张研究卡片你自己改过，我不能直接写。请把下面这些贴进 {res['rel_path']}：\n"
                    + "\n".join(f"## {labels[k]}\n{t}" for k, t in draft["texts"].items())}
        return {"written": True, "goal_id": goal["id"], "text": f"研究卡片写好了：{res['rel_path']}。以后读完论文会自动拿它对照；"
                                                                "已经读过的，在论文页打开那篇，点“对照我的课题”。"}


def _items(raw) -> list[str]:
    return [x for x in (" ".join(str(r).split()) for r in ([raw] if isinstance(raw, str) else raw or [])) if x]
