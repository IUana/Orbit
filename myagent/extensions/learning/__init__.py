"""学习扩展（D83 从网关搬出来的官方核心）：知识点、测验、学习路径、学习目标，和它们在早晚报、召回、各页面里的那一份。

spots.py 沉淀知识点，index.py 扫描知识库建索引，mastery.py 算掌握度，quiz.py / misconceptions.py 测验和误解，answers.py 作答存档和改判，
paths.py / prereqs.py / placeholders.py 学习路径，probe.py 开始前摸底，teaching.py 哪种讲法有用，paper_concepts.py 论文里值得记的概念，goal.py 学习目标，sections.py 早晚报和建议，kb.py / profile.py 页面数据。
"""
import logging

from ...personal.ext import Action, Tool, ToolError, params, sub
from ...personal.vault import discard_preview, ensure_knowledge_base
from . import answers, goal, kb, paper_concepts, paths, probe, profile, questions, quiz, sections, teaching
from .graphcolor import update_obsidian_graph_colors
from .index import scan_vault
from .mastery import extract_spot_evidence_from_turns, record_mastery_event
from .moc import rebuild_mocs
from .spots import (commit_spot_preview, describe, discover_candidates, dismiss_concept, format_pool, propose_spot,
                    recall_spots_block)

log = logging.getLogger("myagent.learning")
WEEKLY_AT = (6, "23:30")          # 周日夜里写学习目标的周检查，进周一早报


def make_folders(orbit):
    """内置知识库（D70 ⑤）：建好 agent 写的那几个目录；已有的 Vault 只补缺的，别的不碰。测试和评测里不建。"""
    if orbit.online:
        try:
            ensure_knowledge_base(orbit.cfg.vault)
        except OSError as e:
            log.warning("知识库目录建不了（%s），学习助理的写入会失败：在设置里换一个目录", e)


def repair_answers(orbit):
    """D93 之前的测验作答补存档、去掉重复计分。只在真的网关上做；做不成不影响学习助理，下次启动再试。"""
    if orbit.online:
        try:
            answers.repair(orbit.store, orbit.clock, orbit.home / "sessions")
        except Exception:
            log.exception("旧的测验作答没有补上存档")


def register(orbit):
    make_folders(orbit)
    answers.ensure(orbit.store)
    teaching.ensure(orbit.store)
    repair_answers(orbit)
    learn = Learning(orbit)
    store, clock = orbit.store, orbit.clock
    for action in learn.actions():
        orbit.action(action, space="study" if action.name in SAYS_STUDY else None)
    for action in answers.make_actions(store, clock, orbit.memory.unlisted):
        orbit.action(action, space="study")
    for action in [*goal.make_actions(store, clock), *questions.make_actions(store, clock)]:
        orbit.action(action)
    for action in teaching.make_actions(store, clock, unlisted=orbit.memory.unlisted, note=learn.teach_note, guard=learn.teach_guard):
        orbit.action(action, space="study")
    papers = paper_concepts.PaperConcepts(orbit)
    for action in papers.actions():
        orbit.action(action, space="study")
    orbit.usage["/疑问"] = questions.USAGE
    orbit.usage["/讲法"] = teaching.USAGE
    orbit.tool(Tool("kg_query", "查询学习概念/Spot 图谱：不带参数返回掌握度最低的概念；带 concept 返回它的掌握度和关联。",
                    params([], concept="string"), lambda concept="": describe(store, clock, concept.strip()), read_only=True))
    orbit.tool(Tool("spot_read", "读取某个 Spot 笔记的详细内容和掌握度状态（只记录接触，不算复习）。",
                    params(["concept"], concept="string"), learn.spot_read, read_only=True), space="study")
    orbit.command("/沉淀", learn.spot_command, alias="/spot")
    orbit.command("/测验", learn.quiz_command)
    orbit.command("/路径", learn.path_command)
    orbit.command("/vault", learn.vault_command)
    orbit.card("vault_preview:spot", learn.on_spot_card)
    orbit.card("path_preview", learn.on_path_card)
    orbit.card("question_mark", learn.on_question)
    orbit.card("teaching_rule", learn.on_teaching_rule, toasts={"yes": "记住了", "no": "好，只留在这几个知识点上"})
    orbit.goal_template("learning", goal.TEMPLATE)
    orbit.occasion("review", "复习推荐", "某个东西不用复习、不要推荐沉淀时（“conda 不是要复习的概念”），把它写进 words", chat=False, words="required")

    orbit.on("plan", lambda: sections.plan(store, clock), order=20)
    for order, fn in sections.evening(store, clock):
        orbit.on("evening", fn, order=order)
    orbit.on("home", lambda: sections.home(store, clock), order=10)
    orbit.on("suggest", lambda turn: sections.suggest(store, clock, turn), order=20)
    orbit.on("occupied", lambda: {"what": "测验", "cancel": "/测验 cancel"} if quiz.has_active_quiz(store) else None)
    orbit.on("page", learn.page)
    orbit.on("running", lambda: paths.running(store, clock))
    orbit.on("restore", lambda key, data: paths.restore(store, clock, data))
    orbit.on("recall", learn.recall)
    orbit.on("turn_start", lambda turn: probe.reminder(store, clock, orbit.session_name()) if turn.from_user else None)
    orbit.on("said", learn.said)
    orbit.on("archive", learn.archive)
    orbit.on("paper_read", papers.on_read)

    orbit.job("vault-nightly", learn.nightly, kind="daily", at="03:40")
    day, at = WEEKLY_AT
    orbit.job("learning-weekly", lambda: goal.run_weekly(store, clock), kind="weekly", at=at, days=[day])
    orbit.request(("kb_overview", "kb_spot", "kb_graph"), learn.kb_request)
    orbit.request(("question_update",), learn.question_request)
    orbit.request(("profile_spot",), lambda msg: learn.spot_page(msg.get("id")))
    orbit.request(("teaching_update",), learn.teaching_request)
    orbit.request(("concepts_page",), lambda msg: papers.view(str(msg.get("key"))))

    async def add_concepts(msg: dict) -> dict:           # 论文页上的“加进知识点”：和敲 /沉淀 论文 走同一个 Action
        text = await orbit.call("paper_concepts_add", paper=str(msg.get("no")), picks=str(msg.get("picks") or ""))
        return {"text": text, **papers.view(str(msg.get("key")))}
    orbit.request(("concepts_add",), add_concepts)


# 用了这些工具的那一轮，说的话一定是学习的事（D79）
SAYS_STUDY = {"learn_path", "quiz_start", "quiz_next", "quiz_hint", "quiz_grade", "path_probe"}


class Learning:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock, self.vault = orbit, orbit.store, orbit.clock, orbit.cfg.vault

    def actions(self) -> list[Action]:
        return [
            Action("quiz_start", "开始测验：用户说“考考我”“开始复习”“测一下我对 X 的掌握”时调用。topic 是主题或学习路径目标，"
                   "考某篇论文里的概念写“论文 编号”，没指定就留空（考到期复习的概念）。返回测验说明，照着说明进行。", lambda topic="": self.quiz_begin(topic)["guide"],
                   params([], topic="string"), auto=True),
            Action("quiz_next", "测验中出下一题：返回概念和题型（代码定的，不能改），你按题型写一道具体的题。", self.quiz_next,
                   params([]), auto=True),
            Action("quiz_hint", "测验中用户要提示或卡住时，给提示之前必须先调用：返回这次该给到哪一级提示。",
                   lambda: _tool(quiz.hint, self.store), params([]), auto=True),
            Action("quiz_grade", "测验中用户作答后判分。result：correct / partial / incorrect / skipped；quote：原样摘抄用户的作答"
                   "（可截取，不能改写，代码会核对）；misconception：只在用户说出了错误论断时填（一句话写出这个错误认识）；答得不全、没答到要点不算误解，留空。", self.quiz_grade,
                   params(["result"], result="string", quote="string", misconception="string"), auto=True),
            Action("quiz_cancel", "用户说不考了、结束测验时调用，返回已答题目的小结。", lambda: quiz.cancel(self.store, self.clock), params([]), "/测验",
                   sub("cancel", "取消", "结束"), auto=True),
            Action("path_show", "查看进行中的学习路径和每一步的达标情况（进度按当前掌握度现算）。task_id 留空看全部。",
                   lambda task_id="": _tool(paths.format_paths, self.store, self.clock, task_id.strip()),
                   params([], task_id="string"), "/路径",
                   lambda arg: {} if not arg.strip() else
                   ({"task_id": arg.split()[1] if len(arg.split()) > 1 else ""} if arg.split()[0] in ("show", "看") else None),
                   read_only=True),
            Action("path_probe", "学习路径开始之前先摸底：用户想看看哪些步骤本来就会、不用学时调用（“这条路径先测测我哪些会了”“第 1、3 步我会”）。"
                   "path 是路径名或 id，只有一条就留空。steps 照抄用户说的编号或步骤名，全部就填“全部”；他还没说会哪些就留空，会返回带编号的步骤，先给他挑，不要替他挑。"
                   "填了 steps 就开始考，返回说明，照着进行。平时考考他、复习用 quiz_start。", self.path_probe,
                   params([], path="string", steps="string"), auto=True),
            Action("learn_path", "规划学习路径：用户问“我想学 X 该怎么学”“学 X 要先会什么”时调用。只生成预览卡，"
                   "确认要用户自己点（或发 /路径 confirm）。goal 照抄用户的要求：想学什么、多久学完、学到什么程度都要带上，"
                   "不要概括掉，也不要把“三天”换算成日期（期限由代码从原话里认）。用户说了期限时，卡片确认后会一并建好学习目标，不用再调 goal_propose。"
                   "用户说现在不学、以后再学时传 no_deadline=true。同一个请求只调一次。已经有这条路径、用户只是要开始学或定期限时，"
                   "不要重新规划，用 path_show 拿到 id 再调 goal_propose。", self.learn_path,
                   params(["goal"], goal="string", no_deadline="boolean"), "/路径", _parse_path_goal, auto=True),
        ]

    # ---------------- 知识点 ----------------
    def spot_read(self, concept: str) -> str:
        row = self.store.db.execute("SELECT * FROM spots WHERE lower(title) = lower(?) OR id = ?", (concept.strip(), concept.strip())).fetchone()
        if not row:
            raise ToolError(f"找不到 spot: {concept}")
        record_mastery_event(self.store, self.clock, spot_id=row["id"], kind="exposure", source="tool:spot_read")
        header = describe(self.store, self.clock, row["title"])
        if self.vault and row["path"]:
            fp = self.vault / row["path"]
            if fp.is_file():
                return header + "\n\n---\n" + fp.read_text(encoding="utf-8", errors="replace")
        return header

    async def spot_command(self, arg: str, channel: str | None = None) -> str:
        if not arg:
            return "用法：/沉淀 <概念名称> | list | rm <概念名称> | confirm <preview_id> | discard <preview_id>"
        verb, _, rest = arg.partition(" ")
        rest = rest.strip()
        if verb == "list" and not rest:
            return format_pool(self.store)
        if verb == "rm" and rest:
            res = dismiss_concept(self.store, rest)
            gone = "、".join(x for x, hit in (("复习池", res["removed_spots"]), ("候选", res["removed_candidate"])) if hit)
            return f"已移除「{res['name']}」并加入忽略名单" + (f"（从{gone}里移出）" if gone else "（本来就不在复习池和候选里）") + "。"
        if verb == "confirm" and rest:
            if not self.vault:
                return "未配置 PA_VAULT，无法写入 Vault。"
            res = commit_spot_preview(self.vault, self.store, self.clock, rest)
            if res.get("written"):
                return f"已写入 Spot：{res['path']}"
            if res.get("reason") == "not_reviewable":
                return f"「{res.get('title', '')}」不是可复习概念（环境变量/路径/工具名/配置项），已拒绝写入。"
            return f"未覆盖（{res.get('reason')}）：请手动确认。"
        if verb == "discard" and rest:
            return "已丢弃草稿。" if discard_preview(self.store, rest) else "未找到该草稿。"
        ctx = "\n".join(m["text"][:300] for m in self.orbit.session.transcript()[-4:])
        preview = await propose_spot(self.orbit.bg_llm, self.store, self.clock, concept=arg, context_text=ctx, vault_root=self.vault)
        if preview.get("rejected"):
            return f"「{preview.get('title', '')}」不是可复习概念（环境变量/路径/工具名/配置项），不生成 Spot。"
        head = f"已生成 Spot 预览（{preview['op']}，id=`{preview['preview_id']}`）→ `{preview['rel_path']}`"
        hint = f"发送 `/沉淀 confirm {preview['preview_id']}` 确认写入。"
        if channel and await self.orbit.show_card(preview["card"], f"{preview['markdown']}\n{hint}", channel=channel):
            return f"{head}\n\n点下面卡片上的按钮确认，或{hint}"        # 正文在卡片里，回复不再贴一遍
        return f"{head}\n\n{preview['markdown']}\n{hint}"

    def on_spot_card(self, value: dict) -> dict:
        return commit_spot_preview(self.vault, self.store, self.clock, str(value.get("preview_id") or ""))

    def vault_command(self, arg: str, channel: str | None = None) -> str:
        if not self.vault:
            return "未配置 PA_VAULT。"
        verb = arg.strip().lower()
        if verb == "moc":
            return f"MOC 重建完成：{len(rebuild_mocs(self.vault, self.store, self.clock))} 个主题。"
        if verb == "color":
            return f"Obsidian 着色已更新：{update_obsidian_graph_colors(self.vault, self.store, self.clock)['counts']}"
        return f"Vault 扫描完成：{scan_vault(self.vault, self.store, self.clock)}"

    def nightly(self) -> dict:
        if not self.vault:
            return {"skipped": True}
        scan = scan_vault(self.vault, self.store, self.clock)
        mocs = rebuild_mocs(self.vault, self.store, self.clock)
        return {"scan": scan, "mocs": len(mocs), "colors": update_obsidian_graph_colors(self.vault, self.store, self.clock)}

    def kb_request(self, msg: dict) -> dict:
        """D70 ⑤：桌面端看知识点、掌握度和图谱。只读 memory.db 和知识库文件。"""
        return {"kb_overview": lambda: kb.overview(self.store, self.clock, self.vault),
                "kb_spot": lambda: kb.spot_detail(self.store, self.clock, self.vault, str(msg.get("id") or "")),
                "kb_graph": lambda: kb.graph(self.store)}[msg["type"]]()

    # ---------------- 测验（D67） ----------------
    def quiz_command(self, arg: str, channel: str | None = None) -> str:
        """/测验 [主题|路径]：登记测验、回一句提示，然后由主 agent 一题一题地问。/测验 cancel 走 quiz_cancel（Action）。"""
        if self.orbit.busy():
            return "有任务在运行，等它结束（或先 /stop）再开始测验。"
        try:
            res = self.quiz_begin(arg)
        except ToolError as e:
            return str(e)
        if channel is None:     # 测试直接调 command：只登记，不启动对话
            return f"已开始测验（{res['scope']}，{res['n']} 题）。"
        self.orbit.kickoff(res["guide"])
        return (f"开始测验：{res['scope']}，共 {res['n']} 题。可以说“给点提示”、说“跳过”，"
                f"随时说“不考了”或发 /测验 cancel。")

    # ---------------- 开始前摸底（D95） ----------------
    def probe_begin(self, path: str, steps: str) -> dict:
        self.orbit.check_free("摸底")
        session = self.orbit.session
        return _tool(probe.begin, self.store, self.clock, path, steps, session_name=session.path.name, event_index=len(session.events),
                     vault_root=self.vault)

    def path_probe(self, path: str = "", steps: str = "") -> str:
        if str(steps or "").strip():
            return self.probe_begin(path, str(steps))["guide"]
        return _tool(probe.ask, self.store, self.clock, path, self.orbit.session.path.name) + "\n\n（把上面的清单给用户，等他说哪些会，再带着 steps 调一次）"

    def probe_command(self, arg: str, channel: str | None) -> str:
        """/路径 摸底 <路径> [编号]：没给编号就列出步骤让用户挑，给了就开始考。"""
        path, steps = probe.split(arg, self.store)
        if not steps:
            return _tool(probe.ask, self.store, self.clock, path, self.orbit.session.path.name)
        if self.orbit.busy():
            return "有任务在运行，等它结束（或先 /stop）再开始摸底。"
        res = self.probe_begin(path, steps)
        if channel is not None:
            self.orbit.kickoff(res["guide"])
        return f"开始摸底：{res['scope']}，{res['n']} 题。想不起来就说“不会”，随时可以说“不测了”。"

    def quiz_begin(self, topic: str) -> dict:
        self.orbit.check_free("测验")
        return _tool(quiz.begin, self.store, self.clock, topic, session_name=self.orbit.session.path.name, vault_root=self.vault)

    def quiz_next(self) -> str:
        session = self.orbit.session
        return _tool(quiz.next_item, self.store, self.clock, event_index=len(session.events), session_name=session.path.name,
                     vault_root=self.vault)

    def quiz_grade(self, result: str, quote: str = "", misconception: str = "") -> str:
        # 只在这道题出题之后用户亲口说的话（raw）里核对 quote；会话中途重置了就核对新会话的全部原话
        where = answers.from_log(self.orbit.session, quiz.open_question(self.store) or {}, quote)
        return _tool(quiz.grade, self.store, self.clock, result=result, quote=quote, misconception=misconception, where=where,
                     vault_root=self.vault)

    # ---------------- 学习路径（D66 / D77） ----------------
    async def learn_path(self, goal: str, no_deadline: bool = False) -> str:
        try:
            res = await paths.plan_path(self.orbit.bg_llm, self.store, self.clock, goal, vault_root=self.vault, no_deadline=bool(no_deadline))
        except ValueError as e:
            raise ToolError(str(e))
        pid = res["preview_id"]
        self.orbit.drop_cards(set(res["superseded"]))
        hint = f"\n\n发 `/路径 confirm {pid}` 确认，或 `/路径 discard {pid}` 丢弃。"
        if await self.orbit.show_card(res["card"], res["markdown"] + hint):
            return (f"路径预览会跟在你这条回复后面发给用户（id={pid}）。卡片内容：\n{res['markdown']}\n\n"
                    "用一两句话说明顺序的思路，提醒用户点卡片确认。不要复述整张卡片，也不要说卡片上没有的步骤。这份已经排好，不要为了微调再调一次 learn_path。")
        return res["markdown"] + hint

    async def path_command(self, arg: str, channel: str | None = None) -> str:
        """/路径 confirm|discard <id>：只有用户能发（D66 ③），不做成工具；规划和查看走 Action。摸底见 probe_command。"""
        verb, _, rest = arg.partition(" ")
        if verb in ("摸底", "probe"):
            try:
                return self.probe_command(rest, channel)
            except ToolError as e:
                return str(e)
        pid, _, option = rest.strip().partition(" ")
        if verb in ("confirm", "确认") and pid:
            try:
                res = self.commit_path(pid, with_goal=option.strip() not in ("plain", "不设期限"))
            except ValueError as e:
                return str(e)
            made = probe.offer(self.store, self.clock, res["id"]) if res.get("id") else None
            shown = bool(made) and channel is not None and await self.orbit.show_card(*made, channel=channel)
            return paths.describe_commit(res) + ("\n\n" + made[1] if made and not shown else "")
        if verb in ("discard", "丢弃") and pid:
            return "已丢弃这份路径预览。" if paths.discard_path(self.store, pid) else f"找不到待确认的路径预览 {pid}。"
        return "用法：/路径 <目标> | show [id] | confirm <预览 id> [不设期限] | discard <预览 id> | 摸底 <路径> [编号]"

    def commit_path(self, pid: str, *, with_goal: bool) -> dict:
        """路径确认（命令和卡片按钮共用）。说了期限就一并建学习目标；建不成（满 5 个、期限已过）不影响路径（D77 ⑥）。"""
        res = paths.commit_path(self.vault, self.store, self.clock, pid)
        if with_goal and res.get("id") and res.get("deadline"):
            try:
                res.update(goal.start_for_path(self.store, self.clock, res["id"], res["goal"], res["deadline"]))
            except (ValueError, ToolError) as e:
                res["goal_error"] = str(e)
        return res

    def on_path_card(self, value: dict) -> dict:
        pid = str(value.get("preview_id") or "")
        if value.get("action") not in ("accept", "accept_plain"):
            return {"discarded": paths.discard_path(self.store, pid)}
        try:
            res = self.commit_path(pid, with_goal=value["action"] == "accept")
        except ValueError as e:
            res = {"reason": str(e)}
        if res.get("id") and (made := probe.offer(self.store, self.clock, res["id"])):
            self.orbit.spawn(self.orbit.show_card(*made, channel=value.get("channel")), name="probe-card")
        return {**res, "text": paths.describe_commit(res)}

    # ---------------- 哪种讲法有用（D96） ----------------
    def _spot(self, concept: str) -> str | None:
        return paths.match_spot(self.store, concept, paths.spot_lookup(self.store, self.vault))

    def teach_guard(self, concept="", way="", outcome="", quote="", **_):
        """只在模型调用时查：是不是用户刚说的、有没有说懂没懂；说没懂的，得是真的听你讲过。"""
        _, helped = teaching.check(way, outcome, quote, self.orbit.last_said())
        session = self.orbit.session
        asked = (session.user_turns() or [{"at": 0}])[-1]["at"]
        if not helped and not any(e["type"] == "message" and e["message"]["role"] == "assistant" and e["message"].get("content")
                                  for e in session.events[:asked]):
            raise ToolError("这段对话里你还没讲过，用户是来问的，不是没听懂你讲的。不记，直接讲。")
        q = quiz.open_question(self.store)
        if q and q["spot_id"] == self._spot(concept):
            raise ToolError("用户这句是在答测验题，不是说你讲得怎么样。不记，照常调 quiz_grade。")

    async def teach_note(self, concept: str, way: str, outcome: str, quote: str, detail: str = "") -> str:
        spot, helped = self._spot(concept), outcome == "helped"
        if spot is None:
            raise ToolError(f"「{concept}」不在用户的知识点里，记不了。" + ("" if helped else "直接换一种讲法重讲就行。"))
        way, unlisted = teaching.NAMES[way], self.orbit.memory.unlisted
        turns = self.orbit.session.user_turns()
        teaching.add(self.store, self.clock, spot_id=spot, way=way, helped=helped, quote=quote, detail=detail,
                     session=self.orbit.session.path.name, at=turns[-1]["at"] if turns else None)
        if helped:
            if made := teaching.promote(self.store, way, unlisted):
                await self.orbit.show_card(*made)
            return "记下了，下次讲它时会先这样讲。不用特意告诉用户，接着聊就行。"
        good = [teaching.label(r["way"]) for r in teaching.latest(teaching.of_spot(self.store, spot, unlisted=unlisted)) if r["helped"]]
        return (f"记下了。现在换一种讲法重讲，别再用「{teaching.label(way)}」；开头带半句说明换成了什么讲法。"
                + (f"这个知识点上用户说过「{'、'.join(good)}」管用。" if good else ""))

    def on_teaching_rule(self, value: dict) -> dict:
        if value.get("action") != "yes":
            return {"text": "好，只留在这几个知识点上。"}
        try:
            text, more = teaching.rule_from(self.store, self.clock, str(value.get("way") or ""))
        except ToolError as e:
            return {"text": str(e), "tell": True}
        if more:
            self.orbit.spawn(self.orbit.show_card(more, text, channel=value.get("channel")), name="rule-card")
        return {"text": text}

    def spot_page(self, spot_id) -> dict:
        return profile.spot_detail(self.store, self.clock, str(spot_id or ""), unlisted=self.orbit.memory.unlisted)

    async def teaching_request(self, msg: dict) -> dict:
        """画像页上的“删掉”，等同 /讲法 删。"""
        await self.orbit.call("teach_update", note_id=str(msg.get("id") or ""), action=str(msg.get("action") or ""))
        return self.spot_page(msg.get("spot"))

    # ---------------- 疑问 ----------------
    def on_question(self, value: dict) -> dict:
        try:
            return {"text": questions.update(self.store, self.clock, str(value.get("question_id") or ""), str(value.get("action") or ""))}
        except ToolError as e:
            return {"text": str(e)}

    async def question_request(self, msg: dict) -> dict:
        """任务页的按钮，等同 /疑问。"""
        text = await self.orbit.call("question_update", question_id=str(msg.get("id") or ""), action=str(msg.get("action") or ""))
        return {"type": "tasks_result", "text": text, **self.orbit.page("tasks")}

    # ---------------- 页面、召回、后台整理 ----------------
    def page(self, name: str) -> dict | None:
        if name == "tasks":
            return {"paths": paths.progress(self.store, self.clock), "questions": questions.page_items(self.store, self.clock)}
        if name == "profile":
            return profile.page(self.store, self.clock, self.orbit.plan())

    def recall(self, text: str, lead: str | None) -> str:
        """明显在说生活的事就不带知识点。先修提示同一个会话里每个知识点只提一次（D66 ⑥），提过的记在 kv 里。"""
        if lead == "life":
            return ""
        key = f"prereq_hinted:{self.orbit.session_name()}"
        hinted = set(self.store.kv_get(key, []) or [])
        block = recall_spots_block(self.store, self.clock, text, k=2, hinted=hinted, unlisted=self.orbit.memory.unlisted)
        self.store.kv_set(key, sorted(hinted))
        return block

    async def said(self, turns: list[dict], source: str, side: str | None):
        """掌握度证据只从和学习沾边的话里找：明显在说生活的一轮不用多调一次模型。测验作答已经算过分，同一句话不算第二次（D93）。"""
        if side != "life" and self.store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0]:
            await extract_spot_evidence_from_turns(self.orbit.bg_llm, self.store, self.clock, user_turns=turns, source=source,
                                                   answered=answers.lookup(self.store, source, lambda: quiz.open_question(self.store)))

    async def archive(self, session, text: str, side: str | None):
        if side != "life":
            await discover_candidates(self.orbit.bg_llm, self.store, text)


def _tool(fn, *args, **kwargs):
    """模型工具和命令都从这里调：参数不对抛 ToolError，文本原样给模型或用户看。"""
    try:
        return fn(*args, **kwargs)
    except ValueError as e:
        raise ToolError(str(e))


def _parse_path_goal(arg: str) -> dict | None:
    w = arg.split()
    return None if not w or w[0] in ("show", "看", "confirm", "确认", "discard", "丢弃", "摸底", "probe") else {"goal": arg}
