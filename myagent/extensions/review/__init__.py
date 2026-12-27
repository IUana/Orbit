"""复盘扩展（D28 / D64，D83 从网关搬出来）：/复盘 访谈、Playbook 预览与写入、复用计数。

访谈由主 agent 用自然语言进行，代码只守两件事：正文只能是用户原话（逐条核对），写入知识库必须由用户点确认。
playbooks.py 是数据和核对规则，api.py 是给别的扩展用的（Skill 要知道哪些 Playbook 用够了次数）。
"""
import json

from ...personal.ext import Action, Section, Tool, ToolError, params, sub
from ...personal.memory.text import check_verbatim
from . import playbooks
from .playbooks import detect_review_candidate, has_active_interview, record_playbook_use

CANDIDATES = "pending_review_candidates"          # kv：会话里像是刚解决了问题的话，晚上问要不要复盘
ASKED = "review_asked"                            # kv：已经问过的，不再问


def register(orbit):
    r = Review(orbit)
    for action in r.actions():
        orbit.action(action)
    orbit.tool(Tool("playbook_use", "记录一次经验 Playbook 的复用与是否有用，累计达标后可升级为 Skill。",
                    params(["playbook_id"], playbook_id="string", helpful="boolean"), r.playbook_use))
    orbit.command("/复盘", r.command)
    orbit.card("vault_preview:playbook", r.on_card)
    orbit.on("evening", r.evening, order=40)
    orbit.on("suggest", r.suggest, order=10)
    orbit.on("occupied", lambda: {"what": "进行 /复盘 访谈", "cancel": "/复盘 cancel"} if has_active_interview(orbit.store) else None)
    orbit.on("archive", r.archive)


class Review:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock, self.vault = orbit, orbit.store, orbit.clock, orbit.cfg.vault

    def actions(self) -> list[Action]:
        quotes = {"type": "array", "items": {"type": "string"}}
        return [
            Action("review_start", "开始 /复盘 访谈：用户想复盘、总结一次排错或实验的经验、沉淀成 Playbook 时调用。"
                   "返回访谈说明，照着说明一次问一个问题。topic 是用户提到的主题，没提就留空。",
                   lambda topic="": self.begin(topic)["guide"], params([], topic="string"), auto=True),
            Action("playbook_preview", "复盘访谈信息够了时，生成 Playbook 预览卡给用户确认。trigger / criteria / steps / "
                   "pitfalls 分别是触发场景、判断依据、操作步骤、踩过的坑，每一条都必须原样摘抄用户说过的话"
                   "（可以截取一段，不能改写），代码会逐条核对。只生成预览，写入 Vault 要用户自己确认。", self.preview,
                   params(["trigger", "steps"], title="string", trigger=quotes, criteria=quotes, steps=quotes,
                          pitfalls=quotes), auto=True),
            Action("playbook_cancel", "用户说不想复盘了、取消复盘时调用：结束当前 /复盘 访谈，不生成任何内容。",
                   self.cancel, params([]), "/复盘", sub("cancel", "取消"), auto=True),
        ]

    def begin(self, topic: str) -> dict:
        """/复盘 命令和 review_start 工具共用：检查互斥、登记访谈，返回给 agent 的说明。"""
        self.orbit.check_free("启动 /复盘")
        return playbooks.begin_review_interview(self.store, self.clock, topic, session_name=self.orbit.session.path.name)

    async def preview(self, title: str = "", trigger=None, criteria=None, steps=None, pitfalls=None) -> str:
        given = {"trigger": trigger, "criteria": criteria, "steps": steps, "pitfalls": pitfalls}
        sections: dict[str, list[str]] = {}
        for key, label in playbooks.SECTIONS:
            raw = given[key]
            raw = [raw] if isinstance(raw, str) else list(raw or [])
            items = [str(x).strip() for x in raw if str(x).strip()]
            if len(items) > playbooks.MAX_ITEMS:
                raise ToolError(f"「{label}」最多 {playbooks.MAX_ITEMS} 条。")
            if any(len(x) > playbooks.MAX_QUOTE for x in items):
                raise ToolError(f"「{label}」里有超过 {playbooks.MAX_QUOTE} 字的条目，请截取关键的一段。")
            sections[key] = items
        if not sections["trigger"] or not sections["steps"]:
            raise ToolError("至少要有触发场景和操作步骤：还缺的话继续问用户，不要自己补。")
        # D28：正文只能是用户原话。核对范围是当前会话里用户亲口说的话（raw），召回块和工具输出都不算
        bad = check_verbatim(sections, [t["text"] for t in self.orbit.session.user_turns()])
        if bad:
            raise ToolError("下面这些不是用户原话（核对时已忽略空白和标点）：" + "；".join(f"「{b[:60]}」" for b in bad)
                            + "。请改成原样摘抄用户说过的话（可以截取其中一段），或者删掉；缺的内容再问用户。")
        state = self.store.kv_get("active_interview") or {}
        name = (title or "").strip() or state.get("topic") or f"复盘-{self.clock.now():%Y%m%d-%H%M}"
        res = playbooks.build_playbook_preview(self.store, self.clock, name, sections)
        playbooks.cancel_review_interview(self.store)
        pid = res["preview_id"]
        if await self.orbit.show_card(res["card"], f"{res['body']}\n发送 /复盘 confirm {pid} 确认写入。"):
            return (f"预览已生成（id={pid}，目标 {res['rel_path']}），确认卡片会跟在你这条回复后面发给用户。"
                    f"请用一两句话告诉用户点卡片上的按钮确认写入或丢弃（也可以发 /复盘 confirm {pid}），不要再复述正文。")
        return (f"预览已生成（id={pid}，目标 {res['rel_path']}），但这个渠道显示不了卡片。"
                f"请把下面的正文给用户看，并告诉用户发 /复盘 confirm {pid} 确认写入：\n\n{res['body']}")

    def cancel(self) -> str:
        if playbooks.cancel_review_interview(self.store):
            return "已取消当前 /复盘 访谈，没有生成任何内容。"
        return "当前没有进行中的 /复盘 访谈。"

    def playbook_use(self, playbook_id: str, helpful: bool = True) -> str:
        try:
            res = record_playbook_use(self.store, playbook_id.strip(), helpful=helpful)
        except ValueError as e:
            raise ToolError(str(e))
        hint = (f"（已满足升级 Skill 条件：请告诉用户可以发送 `/skill propose {res['playbook_id']}` 生成待审批的 SKILL.md）"
                if res["can_promote"] and self.orbit.knows("/skill") else "")
        return f"已记录 playbook {res['title']} 复用（uses={res['uses']}, helpful={res['helpful']}）{hint}"

    def command(self, arg: str, channel: str | None = None) -> str:
        """/复盘 [主题]：登记访谈、回一句提示，然后由主 agent 用自然语言提问（D64）。
        /复盘 cancel 走 playbook_cancel（Action）；/复盘 confirm 只有用户能发，不做成工具。"""
        verb, _, rest = arg.partition(" ")
        if verb == "confirm" and rest.strip():
            if not self.vault:
                return "未配置 PA_VAULT，无法写入 Playbook。"
            res = playbooks.commit_playbook_preview(self.vault, self.store, rest.strip())
            return (f"Playbook 已写入 `{res['path']}`（id={res['playbook_id']}）"
                    if res.get("written") else f"未写入（{res.get('reason')}）")
        if verb == "confirm":
            return "用法：/复盘 confirm <预览 id>（预览 id 在预览卡上，形如 ppv-xxxxxxxx）"
        if self.orbit.busy():
            return "有任务在运行，等它结束（或先 /stop）再开始复盘。"
        try:
            res = self.begin(arg)
        except ToolError as e:
            return str(e)
        topic = res["topic"] or "待定"
        if channel is None:     # 不是从渠道来的（测试直接调 command）：只登记，不启动对话
            return f"已开始 /复盘 访谈（主题：{topic}）。"
        self.orbit.kickoff(res["guide"])
        return (f"开始 /复盘 访谈（主题：{topic}）。没听懂可以直接问，想跳过某个问题就说跳过，"
                f"随时可以说“不复盘了”或发 /复盘 cancel。")

    def on_card(self, value: dict) -> dict:
        return playbooks.commit_playbook_preview(self.vault, self.store, str(value.get("preview_id") or ""))

    def _candidates(self, session) -> list[str]:
        """还没问过的：以前留下的，加上这段会话里新出现的。"""
        found = [*(self.store.kv_get(CANDIDATES) or []), detect_review_candidate(session)]
        asked = self.store.kv_get(ASKED) or []
        return [c for c in dict.fromkeys(found) if c and c not in asked][-5:]

    def evening(self) -> Section | None:
        """一天一段会话（D90），晚上这段还没收尾，所以直接看当天说过的话。每条只问一次。"""
        rows = self._candidates(self.orbit.session)
        if not rows:
            return None
        shown = rows[-2:]

        def sent():
            self.store.kv_set(ASKED, [*(self.store.kv_get(ASKED) or []), *shown][-20:])
            self.store.kv_set(CANDIDATES, [c for c in rows if c not in shown])
        return Section("\n".join(["**📝 值得 /复盘 的经验候选**", *(f"- 要不要复盘一下：{c}？（发送 `/复盘 主题` 开始）" for c in shown)]), sent=sent)

    def archive(self, session, text: str, side) -> None:
        """会话收尾时看有没有“搞定了”这类话，留给下一次晚间消息问一句（不占额外的主动消息）。"""
        self.store.kv_set(CANDIDATES, self._candidates(session))

    def suggest(self, turn: dict) -> list[dict]:
        """这一轮刚把一个行程或学习路径标成完成 → 复盘。"""
        out = []
        for task_id in _done_tasks(turn["events"]):
            row = self.store.db.execute("SELECT goal, kind FROM tasks WHERE id = ? AND status = 'done'", (task_id,)).fetchone()
            if row:
                what = "这次行程" if row["kind"] == "trip" else "这条学习路径"
                out.append({"key": f"review:{task_id}", "text": f"「{row['goal']}」完成了。要不要花几分钟复盘{what}，把做对的、踩过的坑记下来？",
                            "command": f"/复盘 {row['goal']}", "accept": "复盘一下"})
        return out


def _done_tasks(new_events) -> list[str]:
    ids = []
    for e in new_events:
        msg = e.get("message") or {}
        for c in msg.get("tool_calls") or []:
            fn = c.get("function") or {}
            if fn.get("name") != "task_update":
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                continue
            if args.get("action") == "done" and args.get("task_id"):
                ids.append(str(args["task_id"]))
    return ids
