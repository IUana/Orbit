"""独立判断扩展（D81，D83 从网关搬出来）：对话里只出卡片，结论由单独的一次判断给，改口只认四类新内容（不变量 13）。

judgments.py 是账本、判断者的提示词、改口规则和给模型的工具；evidence.py 判断前正反检索；review.py 审阅；record.py 预测对账和放权；view.py 判断页。
这个文件管流程：认出这句话在说哪条判断、在回复下面附结论、后台跑判断和重判、把结果发给用户。
"""
import logging
from pathlib import Path

from ...personal.daily.arxiv import search_arxiv
from ...personal.ext import Section, ToolError
from . import evidence, judgments, record, review, view

log = logging.getLogger("myagent.judgment")

RULE = ("用户问科研选题或项目上的取舍（该不该做、选哪个、加不加、砍不砍、这样做行不行）时，这一条压过“先给结论”：你在对话里容易顺着用户的语气说，"
        "所以先不表态，只用两三句话说要看哪几点，同时调 judgment_propose 出卡片，由用户点了再单独判断。"
        "已经判断过的会带 <orbit_judgment>，照里面的结论和用法回答，用户只是坚持或不高兴时不改口。"
        "知识问题、怎么做、日常小事照常直接答。")


def register(orbit):
    j = Judge(orbit)
    for action in judgments.make_judgment_actions(
            orbit.store, orbit.clock, orbit.memory.embedder, show_card=j.show_card, start_update=j.start_update, cite=j.cite,
            begin=j.begin, said=lambda: [t["text"] for t in orbit.session.user_turns()]):
        orbit.action(action)
    orbit.command("/判断", j.command, say=judgments.as_request)
    orbit.card("judgment_preview", j.on_card, toasts={"discard": "已丢弃"})
    orbit.card("judgment_mark", j.on_mark, toasts={k: f"已标：{v}" for k, v in record.RESULTS.items()})
    orbit.request(("judgments_overview", "judgment_detail", "judgment_action"), j.page)
    orbit.on("rules", lambda: RULE, order=85)
    orbit.on("turn_start", j.turn_start, order=50)
    orbit.on("footer", j.footer, order=50)
    orbit.on("notes", lambda session: judgments.notes_of(orbit.store, session))
    orbit.on("judged", j.judged)
    orbit.on("export", lambda space: judgments.export(orbit.store) if space == "study" else None)      # 判断只有科研和项目两类，都算学习
    orbit.on("evening", j.evening, order=60)
    orbit.on("startup", j.resume)


class Judge:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock, self.embedder = orbit, orbit.store, orbit.clock, orbit.memory.embedder
        self.seen: dict | None = None        # 这一轮说到的判断 {"d", "attach"}，回复下面附结论用
        self.from_user = False
        self.updating: set[int] = set()      # 正在重判的判断编号，同一条不并发
        self._reviewer = None

    tz = property(lambda self: self.clock.now().tzinfo)

    @property
    def judge_llm(self):
        return self.orbit.opts.get("judge") or self.orbit.llm

    @property
    def review_llm(self):
        """D81 ⑥：审阅用的模型；没配 REVIEW_LLM_* 就是 None，让判断者的模型单独审，并标明“同模型审阅”。"""
        if self._reviewer is None:
            self._reviewer = self.orbit.opts.get("review") or self.orbit.own_llm("REVIEW_LLM")
        return self._reviewer

    # ---------------- 对话的一轮 ----------------
    async def turn_start(self, turn) -> str | None:
        """这句话说到以前判断过的事，就把那条判断带进这一轮。认不认得出由代码按向量和“刚说过”决定，不调模型。"""
        self.seen, self.from_user = None, turn.from_user
        if not turn.from_user or not judgments.any_current(self.store):
            return None
        try:
            vec = (await self.embedder.embed([turn.text]))[0]     # 和记忆召回是同一句话，向量有缓存
        except Exception:
            vec = None
        d, attach = judgments.pick(self.store, turn.session.path.name, turn.text, vec)
        if d is None:
            return None
        self.seen = {"d": d, "attach": attach}
        return judgments.context_block(self.store, d, self.tz)

    def cite(self, d: dict):
        self.seen = {"d": d, "attach": True}

    def footer(self, turn) -> str | None:
        """回复下面由代码附上原结论：模型怎么说都改不了这一行。它不进会话日志，另记一份给历史页用。"""
        if not self.seen or not self.seen["attach"]:
            return None
        d = judgments.current(self.store, self.seen["d"]["topic"])        # 这一轮里可能刚更新过、或者被删了
        if d is None:
            return None
        note = judgments.footer(d, self.tz, updating=judgments.next_update(self.store, d["topic"]) is not None,
                                caved=d["id"] == self.seen["d"]["id"] and bool(judgments.CAVED.search(turn.reply)))
        judgments.log_ref(self.store, self.clock, turn.session.path.name, turn.start, d, note)
        return note

    async def judged(self, conclusion: str) -> dict | None:
        """要记的决定 Orbit 是不是判断过（⑧）。"""
        return await judgments.for_decision(self.store, self.embedder, conclusion)

    # ---------------- 卡片和命令 ----------------
    def begin(self, p: dict) -> bool:
        """这一类放过权就不等用户点（⑫）。「每步都问」「只读」模式下照样等。"""
        return self.from_user and record.auto_start(self.store, self.orbit.permission(), p) and self.start(p["preview_id"])[0]

    async def show_card(self, card: dict, text_fallback: str, replaced: str | None) -> bool:
        if replaced:
            self.orbit.drop_cards({replaced})
        return await self.orbit.show_card(card, text_fallback)

    def on_card(self, value: dict) -> dict:
        pid = str(value.get("preview_id") or "")
        if value.get("action") == "accept":
            return {"text": self.start(pid)[1]}
        return {"discarded": judgments.discard(self.store, pid)}

    def on_mark(self, value: dict) -> dict:
        try:
            res = record.mark(self.store, self.clock, value.get("prediction_id"), value.get("action"))
            return {"text": record.marked_text(res), "tell": res["tightened"]}       # 因此收回了放权：要多说一句
        except ToolError as e:
            return {"text": str(e), "tell": True}

    def command(self, arg: str, channel: str | None = None) -> str:
        """只有用户能发的几个：开始判断、丢弃卡片、整条删除、放权；还有看成绩。"""
        verb, _, rest = arg.partition(" ")
        rest, store = rest.strip(), self.store
        if verb in ("record", "成绩"):
            return record.format_record(store, self.clock)
        if verb in ("auto", "放权"):
            name, _, switch = rest.partition(" ")
            on = {"on": True, "开": True, "off": False, "关": False}.get(switch.strip().lower())
            if on is None:
                return judgments.USAGE
            try:
                return record.set_auto(store, self.clock, record.parse_category(name), on)
            except ToolError as e:
                return str(e)
        if verb in ("confirm", "确认") and rest:
            return self.start(rest)[1]
        if verb in ("discard", "丢弃") and rest:
            return "好，不判断了。" if judgments.discard(store, rest) else f"找不到等着确认的判断卡片 {rest}。"
        if verb in ("delete", "删除") and rest.lstrip("#").isdigit():
            try:
                d = judgments.delete(store, rest.lstrip("#"))
            except ToolError as e:
                return str(e)
            return f"已删除判断 #{d['topic']}（{d['question']}），包括它的历史和你的异议。对话记录里说过的话还在。"
        return judgments.USAGE

    def page(self, msg: dict) -> dict:
        """D81 ⑭ 判断页：列表、详情和按钮。按钮是用户亲手点的，等同 /判断 的子命令；页面不能改写结论，也不能直接重判——
        有新情况要在对话里说，走 judgment_update 那条带原话核对的路。整条删除不能恢复，前端先弹确认。"""
        store, kind = self.store, msg["type"]
        if kind == "judgments_overview":
            return view.overview(store, self.clock)
        if kind == "judgment_detail":
            version = msg.get("version")
            return view.detail(store, self.clock, msg.get("topic"), int(version) if version is not None else None)
        action, topic, card = str(msg.get("action") or ""), msg.get("topic"), str(msg.get("card") or "")
        if action == "mark":
            text = record.marked_text(record.mark(store, self.clock, msg.get("prediction"), msg.get("result")))
        elif action == "auto":
            text = record.set_auto(store, self.clock, str(msg.get("category") or ""), msg.get("on") is True)
        elif action == "object":          # 不经 judgment_object：它会把结论附到正在跑的那一轮回复下面
            text = judgments.objected_text(judgments.object_to(store, self.clock, topic, str(msg.get("quote") or "")))
        elif action == "delete":
            text = self.command(f"delete {judgments.need(store, topic)['topic']}")
        elif action == "discuss":       # 接下来几句话算在说它，用户就不用再解释是哪件事
            judgments.set_focus(store, self.orbit.session.path.name, judgments.need(store, topic)["topic"])
            text = ""
        elif action in ("confirm", "discard") and card:
            text = self.command(f"{action} {card}")
        else:
            raise ValueError(f"不认识的判断操作：{action}")
        return {"type": "judgment_result", "text": text, **view.overview(store, self.clock)}

    def evening(self) -> Section | None:
        """D81 ⑪：之前判断时写的预测到期了，问对不对；成绩够好时提一次可以放权。"""
        items = record.evening_items(self.store, self.clock)
        text = record.evening_section(items)
        return Section(text, record.evening_buttons(items), sent=lambda: record.mark_asked(self.store, items)) if text else None

    # ---------------- 后台判断 ----------------
    def start(self, pid: str) -> tuple[bool, str]:
        """返回（开始了没有，给用户看的话）。"""
        try:
            p = judgments.start(self.store, pid)
        except ValueError as e:
            return False, str(e)
        self.orbit.spawn(self.run(p), name=f"judgment:{pid}")
        return True, "开始单独判断了：问题、条件和标准已经锁定，先正反各查一遍证据，再判断、审阅，大约两三分钟，结果会发给你。"

    async def run(self, p: dict):
        """后台单独判断。结果当成用户要的消息发（不占主动消息配额）；失败就把卡片放回去，让用户能再点一次。"""
        orbit, store, pid = self.orbit, self.store, p["preview_id"]
        arxiv = orbit.opts.get("arxiv") or (search_arxiv if orbit.online and orbit.switch("papers") else None)     # 论文关了就不查 arXiv
        try:
            with orbit.tracer.span("judgment", pid):
                p = {**p, **await evidence.gather(
                    p, planner=self.judge_llm, reader=orbit.quarantine_llm, store=store, embedder=self.embedder,
                    roots=note_roots(orbit.cfg), arxiv=arxiv, retriever=orbit.memory.retriever, sleep=self.clock.sleep)}
                body = await self.decide(p)
            try:
                vec = (await self.embedder.embed([p["question"]]))[0]
            except Exception:
                log.exception("判断的问题没算出向量，再问到时认不出来")
                vec = None
            d = judgments.save_new(store, self.clock, p, body, vec)
            judgments.set_status(store, pid, "done", topic=d["topic"])
        except Exception as e:
            log.exception("判断失败：%s", pid)
            judgments.set_status(store, pid, "pending")
            await self.tell(f"这次没判断成（{type(e).__name__}）：{p['question']}\n发 /判断 confirm {pid} 可以再试一次。")
            return
        text = judgments.render(store, d, self.tz)
        try:
            near = await judgments.related_decisions(store, self.embedder, vec) if vec is not None else []
        except Exception:
            near = []
        if near:
            text += "\n\n你以前记过相关的决定，判断时没有参考它，你对照一下：\n" + "\n".join(f"- #{x['id']} {x['conclusion']}" for x in near)
        await self.deliver(d, text)

    async def decide(self, p: dict) -> dict:
        """初稿 + 审阅。模型名和判断者不一样才算独立审阅。"""
        reviewer = self.review_llm
        independent = reviewer is not None and getattr(reviewer, "model", None) != getattr(self.judge_llm, "model", None)
        return await review.decide(self.judge_llm, p, review_llm=reviewer, independent=independent)

    async def tell(self, text: str, **kw):
        await self.orbit.tell(text, "judgment", not_memory=True, **kw)       # Orbit 的看法不是关于用户的事实

    async def deliver(self, d: dict, text: str):
        await self.tell(text, keep=True)           # 没有在线的客户端：照样记进主会话，打开对话就能看到
        judgments.set_focus(self.store, self.orbit.session.path.name, d["topic"])

    async def start_update(self, change: dict) -> str:
        judgments.queue_update(self.store, change)
        self.spawn_updates(change["topic"])
        return (f"新内容已经拿去重新判断（{judgments.KINDS[change['kind']]}），结果出来会单独发给用户。"
                "现在只说一句收到、正在重新判断；不要预告结论，也不要评价这条新内容会不会改变结论。")

    def spawn_updates(self, topic: int):
        if topic not in self.updating:
            self.updating.add(topic)
            self.orbit.spawn(self.run_updates(topic), name=f"judgment_update:{topic}")

    async def run_updates(self, topic: int):
        """一条一条重判排队的新内容。判断者看不到旧结论，也不知道这是重判。"""
        store = self.store
        try:
            while change := judgments.next_update(store, topic):
                res = None
                try:
                    p, new = judgments.next_packet(judgments.need(store, topic), change)
                    with self.orbit.tracer.span("judgment", f"update:{topic}"):
                        body = await self.decide(p)
                    res = judgments.settle(store, self.clock, change, p, new, body)
                except ToolError:
                    log.info("判断 #%s 在重判期间被删掉了", topic)
                    return
                except Exception as e:
                    log.exception("判断 #%s 重判失败", topic)
                    await self.tell(f"判断 #{topic} 这次没有重新判断成（{type(e).__name__}），原来的结论先不变。把新情况再说一次就会重试。")
                judgments.drop_update(store, topic)
                if res:
                    await self.deliver(res["judgment"], judgments.render_update(store, res, self.tz))
        finally:
            self.updating.discard(topic)

    def resume(self):
        """网关上次退出时没跑完的判断接着跑：用户已经点过开始了。"""
        record.backfill(self.store, self.clock)
        cards, topics = judgments.unfinished(self.store)
        for p in cards:
            self.orbit.spawn(self.run(p), name=f"judgment:{p['preview_id']}")
        for topic in topics:
            self.spawn_updates(topic)


def note_roots(cfg) -> list[Path]:
    """判断前能查的笔记：可读的学习目录加知识库；一个包含另一个时只留外层，免得同一份笔记算两次。"""
    roots = [Path(r).resolve() for r in [*cfg.notes_roots, *([cfg.vault] if cfg.vault else [])]]
    return [r for i, r in enumerate(roots) if r not in roots[:i] and not any(r != o and r.is_relative_to(o) for o in roots)]
