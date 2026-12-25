"""Skill 扩展（D29 / D30 / D49，D83 从网关搬出来）：Playbook 升级成 SKILL.md，审批后按名单执行。

system prompt 里只列名字和一句话说明；模型调 skill_load 才读到全文，从那一刻起到这一轮结束，名单以外的工具一律拦下（不变量 9）。
skills.py 是起草、审批和执行记录。
"""
import logging
from pathlib import Path

from ..review.api import list_promotable_playbooks, why_not_promotable
from .skills import (approve_skill, disable_skill, draft_skill_from_playbook, finish_skill_run, format_skills_index,
                     list_active_skills, make_skill_guard, make_skill_load_tool, propose_skill_from_playbook)

log = logging.getLogger("myagent.skills")


def register(orbit):
    s = Skills(orbit)
    orbit.tool(make_skill_load_tool(orbit.store, s.running))
    orbit.command("/skill", s.command)
    orbit.card("skill_preview", s.on_card, toasts={"accept": "已启用", "discard": "先不启用"})
    orbit.on("prompt", lambda: format_skills_index(list_active_skills(orbit.store)))
    orbit.on("turn_start", s.turn_start)
    orbit.on("guard", make_skill_guard(s.running))
    orbit.on("footer", s.footer, order=10)
    orbit.on("turn_end", s.turn_end)
    orbit.on("evening", s.promotable, order=42)
    orbit.on("evening", s.revisions, order=44)


class Skills:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock = orbit, orbit.store, orbit.clock
        self.running: dict = {}              # 这一轮正在执行的 Skill：名字、放行的工具、走了几步、出过的错

    # ---------------- 执行 ----------------
    def turn_start(self, turn) -> None:
        self.running.clear()

    def _finish(self, turn, error: str | None = None) -> dict | None:
        return finish_skill_run(self.store, self.clock, self.running, session_name=turn.session.path.name,
                                new_events=turn.session.events[turn.start:], run_error=error)

    def footer(self, turn) -> str | None:
        res = self._finish(turn)
        if res and res["ok"] == 0:
            return f"[Skill「{res['skill']}」执行出现拦截或异常，已记录修订提议：{res['error']}]"

    def turn_end(self, turn) -> None:
        self._finish(turn, turn.error)       # 正常结束的在 footer 里已经记过了，这里只剩出错和中断的

    # ---------------- 晚间提示 ----------------
    def promotable(self) -> str | None:      # D49：达到升级门槛的 playbook 只提一句，生成 SKILL.md 必须由用户发 /skill propose
        rows = list_promotable_playbooks(self.store)[:2]
        return "\n".join(["**⬆️ 可以升级成 Skill 的 Playbook**", *(
            f"- 「{pb['title']}」已复用 {pb['uses']} 次、{pb['helpful']} 次有用（发送 `/skill propose {pb['id']}` 生成待审批草稿）"
            for pb in rows)]) if rows else None

    def revisions(self) -> str | None:
        rows = [p for p in (self.store.kv_get("skill_revision_proposals", []) or []) if p.get("status") == "open"]
        return "\n".join(["**🔧 Skill 修订提议**", *(f"- Skill「{r['skill']}」上次执行出错：{r['error']}" for r in rows[:2])]) if rows else None

    # ---------------- 命令和卡片 ----------------
    def on_card(self, value: dict) -> dict:
        name = str(value.get("preview_id") or "")
        if value.get("action") == "accept":
            approve_skill(self.store, self.clock, name)
            return {"text": "Skill 已启用。"}
        disable_skill(self.store, self.clock, name)
        return {"text": "Skill 已暂不启用。"}

    async def command(self, arg: str, channel: str | None = None) -> str:
        sub, _, rest = arg.partition(" ")
        if sub == "propose":
            return await self.propose(rest.strip(), channel=channel)
        if name := rest.strip():
            row = self.store.db.execute("SELECT status FROM skills WHERE name = ?", (name,)).fetchone()
            if sub == "discard" and (not row or row["status"] != "proposed"):
                return f"没有待审批的 Skill：{name}。已启用的请用 /skill disable。"
            act, said = {"approve": (approve_skill, "已审批启用 Skill"), "disable": (disable_skill, "已停用 Skill"),
                         "discard": (disable_skill, "已放弃 Skill 提议")}.get(sub, (None, ""))
            if act:
                return f"{said}：{name}" if act(self.store, self.clock, name) else f"找不到 skill: {name}"
        rows = self.store.db.execute("SELECT name, status, tools_json, version FROM skills ORDER BY name").fetchall()
        promotable = list_promotable_playbooks(self.store)
        lines = ["Skills 列表："] if rows else ["暂无 Skill。Playbook 复用 >= 2 次且都有用后可以升级。"]
        for r in rows:
            lines.append(f"- {r['name']} [{r['status']}] v{r['version']} tools={r['tools_json']}")
        if promotable:
            lines.append("\n可升级的 Playbook：")
            for pb in promotable:
                lines.append(f"- {pb['id']} {pb['title']}（uses={pb['uses']}, helpful={pb['helpful']}）→ `/skill propose {pb['id']}`")
        lines.append("\n用法：/skill propose <playbook_id> · /skill approve <name> · /skill discard <name> · /skill disable <name>")
        return "\n".join(lines)

    async def propose(self, playbook_id: str, *, channel: str | None = None) -> str:
        """D49：用户触发的 playbook → SKILL.md 升级。门槛先用代码检查，不达标不调模型；生成后还要再审批一次。"""
        store = self.store
        if not playbook_id:
            promotable = list_promotable_playbooks(store)
            if not promotable:
                return "用法：/skill propose <playbook_id>。目前没有达到升级门槛的 Playbook。"
            return "用法：/skill propose <playbook_id>。可升级的：" + "、".join(f"{p['id']}（{p['title']}）" for p in promotable)
        pb = store.db.execute("SELECT * FROM playbooks WHERE id = ?", (playbook_id,)).fetchone()
        if not pb:
            return f"找不到 Playbook：{playbook_id}。用 /skill 查看可升级的 Playbook。"
        if why := why_not_promotable(pb):
            return why
        existing = store.db.execute(
            "SELECT name, status FROM skills WHERE playbook_id = ? AND status IN ('proposed', 'active')", (playbook_id,)
        ).fetchone()
        if existing:
            return f"这个 Playbook 已经有 Skill「{existing['name']}」（{existing['status']}），不重复生成。"
        if not self.orbit.cfg.vault or not pb["path"]:
            return "读不到 Playbook 原文：未配置 PA_VAULT 或 Playbook 没有路径。"
        path = Path(self.orbit.cfg.vault) / pb["path"]
        if not path.is_file():
            return f"Playbook 文件不存在：{pb['path']}"

        catalog = self.orbit.tool_catalog()
        try:
            draft = await draft_skill_from_playbook(
                self.orbit.bg_llm, playbook_title=pb["title"],
                playbook_text=path.read_text(encoding="utf-8", errors="replace"), tool_catalog=catalog,
            )
            res = propose_skill_from_playbook(
                store, self.orbit.home, playbook_id=playbook_id,
                name=draft["name"] or playbook_id, description=draft["description"], tools=draft["tools"],
                stop=draft["stop"], steps_md=draft["steps_md"], valid_tool_names=set(catalog),
            )
        except ValueError as e:
            return f"生成 Skill 失败：{e}"
        except Exception as e:  # 模型返回了非法 JSON 等：告诉用户，不影响主流程
            log.exception("skill propose failed")
            return f"生成 Skill 失败：{type(e).__name__}: {e}"

        if channel:
            await self.orbit.show_card(res["card"], f"审批新 Skill：{res['name']}", channel=channel)
        skill_md = Path(res["path"]).read_text(encoding="utf-8")
        note = f"\n（起草时剔除了未注册的工具：{draft['rejected_tools']}）" if draft["rejected_tools"] else ""
        return (f"已生成 Skill 提议「{res['name']}」（待审批，审批前不会出现在 system prompt 里，也不能 skill_load）。{note}\n\n"
                f"{skill_md}\n发送 `/skill approve {res['name']}` 启用，或 `/skill discard {res['name']}` 放弃。")
