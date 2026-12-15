"""Agent Skills：Playbook 升级、审批生效、渐进式披露、白名单执行与成败记录（W6 · D29 / D30 / 不变量 1 & 2 & 9）。"""
import json
import re
from pathlib import Path

from ..tools import Tool, ToolError, params
from .vault.index import parse_frontmatter, render_frontmatter

_SAFE_SKILL = re.compile(r"[^a-zA-Z0-9_-]+")


def parse_skill_md(text: str) -> dict:
    meta, body = parse_frontmatter(text)
    tools = meta.get("tools")
    if isinstance(tools, str):
        tools = [t.strip() for t in tools.split(",") if t.strip()]
    elif not isinstance(tools, list):
        tools = []
    return {
        "name": str(meta.get("name") or "").strip(),
        "description": str(meta.get("description") or "").strip(),
        "tools": [str(t).strip() for t in tools if str(t).strip()],
        "stop": str(meta.get("stop") or "").strip(),
        "from_playbook": str(meta.get("from_playbook") or "").strip(),
        "body": body.strip(),
    }


def render_skill_md(*, name: str, description: str, tools: list[str], stop: str, from_playbook: str, body: str) -> str:
    meta = {
        "name": name,
        "description": description,
        "tools": list(tools),
        "stop": stop,
        "from_playbook": from_playbook,
    }
    return render_frontmatter(meta, body.rstrip() + "\n")


def propose_skill_from_playbook(
    store,
    clock,
    home: Path,
    *,
    playbook_id: str,
    name: str,
    description: str,
    tools: list[str],
    stop: str,
    steps_md: str | None = None,
    valid_tool_names: set[str] | None = None,
) -> dict:
    """当 Playbook 复用 >= 2 次且正反馈稳定时，提议生成 SKILL.md（初始 status='proposed'，审批前不可执行）。"""
    pb = store.db.execute("SELECT * FROM playbooks WHERE id = ?", (playbook_id,)).fetchone()
    if not pb:
        raise ValueError(f"找不到 playbook: {playbook_id}")
    if int(pb["uses"] or 0) < 2 or int(pb["helpful"] or 0) < 2:
        raise ValueError(f"Playbook「{pb['title']}」需要复用 >= 2 次且有用 >= 2 次才能升级（当前 uses={pb['uses']}, helpful={pb['helpful']}）")
    if valid_tool_names is not None:
        unknown = [t for t in tools if t not in valid_tool_names]
        if unknown:
            raise ValueError(f"工具白名单包含未注册的工具: {unknown}")

    clean_name = _SAFE_SKILL.sub("-", name.strip()).strip("-").lower() or f"skill-{playbook_id}"
    skill_dir = Path(home) / "skills" / clean_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_path = skill_dir / "SKILL.md"

    body = steps_md or f"# {clean_name}\n\n来源 Playbook：{pb['title']}（{playbook_id}）\n\n## 停止条件\n{stop}\n"
    md = render_skill_md(
        name=clean_name,
        description=description.strip(),
        tools=list(tools),
        stop=stop.strip(),
        from_playbook=playbook_id,
        body=body,
    )
    skill_path.write_text(md, encoding="utf-8")

    with store.db:
        old = store.db.execute("SELECT version FROM skills WHERE name = ?", (clean_name,)).fetchone()
        version = (int(old["version"]) + 1) if old else 1
        store.db.execute(
            "INSERT INTO skills(name, path, playbook_id, tools_json, version, status, approved_at)"
            " VALUES (?, ?, ?, ?, ?, 'proposed', NULL)"
            " ON CONFLICT(name) DO UPDATE SET path = excluded.path, playbook_id = excluded.playbook_id,"
            " tools_json = excluded.tools_json, version = excluded.version, status = 'proposed', approved_at = NULL",
            (clean_name, str(skill_path), playbook_id, json.dumps(list(tools), ensure_ascii=False), version),
        )

    card = {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"审批新 Skill：{clean_name}"}},
        "elements": [
            {
                "tag": "markdown",
                "content": f"**简介**：{description}\n**白名单工具**：`{list(tools)}`\n**停止条件**：{stop}",
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "批准启用"},
                        "type": "primary",
                        "value": {"kind": "vault_preview", "preview_type": "skill", "preview_id": clean_name, "action": "accept"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "暂不启用"},
                        "type": "default",
                        "value": {"kind": "vault_preview", "preview_type": "skill", "preview_id": clean_name, "action": "discard"},
                    },
                ],
            },
        ],
    }
    return {
        "name": clean_name,
        "path": str(skill_path),
        "playbook_id": playbook_id,
        "tools": list(tools),
        "status": "proposed",
        "card": card,
    }


SKILL_DRAFT_PROMPT = """你是 Skill 起草器：把一份用户亲自复盘写成的经验 Playbook，改写成 agent 可以照着执行的 SKILL.md 草稿。

- steps：按顺序的执行步骤，每步一句话，写清楚用哪个工具做什么；Playbook 里没有的步骤不要编。
- tools：只能从 <tool_catalog> 里挑，且只挑步骤真正用到的（最小权限）。写代码、改代码、跑测试的步骤一律用 delegate_coding。
- stop：什么情况下必须停下来交还给用户（完成条件、出错条件、需要人判断的情况）。
- name：英文小写短横线短名，如 "debug-asyncio-hang"；description：一句话说明什么时候用它，不超过 60 字。
- Playbook 里有一部分无法用现有工具完成时，照样起草，在 unmapped 里列出这些步骤。

只输出 JSON：{"name": "...", "description": "...", "steps": ["..."], "tools": ["..."], "stop": "...", "unmapped": ["..."]}"""

MAX_DESC_CHARS = 80
# skill_load 由执行框架自己放行（见 make_skill_guard），不需要进白名单
_NOT_WHITELISTABLE = {"skill_load"}


async def draft_skill_from_playbook(llm, *, playbook_title: str, playbook_text: str,
                                    tool_catalog: dict[str, str]) -> dict:
    """让后台模型把 Playbook 起草成 SKILL.md 字段；白名单、长度、命名全部由代码校验。

    Playbook 正文来自用户自己的 /复盘 回答（Vault 里 agent 拥有、用户可改的文件），不是外部内容；
    但模型输出仍然只当草稿：未注册的工具直接剔除，最终能否启用由用户审批（不变量 9）。"""
    from ..llm import parse_json

    catalog = {k: v for k, v in tool_catalog.items() if k not in _NOT_WHITELISTABLE}
    listing = "\n".join(f"- {name}: {desc[:120]}" for name, desc in sorted(catalog.items()))
    user_msg = (f"<tool_catalog>\n{listing}\n</tool_catalog>\n\n"
                f"<playbook title=\"{playbook_title}\">\n{playbook_text[:6000]}\n</playbook>")
    raw = await llm.complete([{"role": "system", "content": SKILL_DRAFT_PROMPT},
                              {"role": "user", "content": user_msg}], json_mode=True)
    data = parse_json(raw)

    requested = [str(t).strip() for t in (data.get("tools") or []) if str(t).strip()]
    tools = list(dict.fromkeys(t for t in requested if t in catalog))
    rejected = [t for t in requested if t not in catalog]
    if not tools:
        raise ValueError("起草结果里没有可用的已注册工具，这个 Playbook 暂时无法升级成 Skill。")
    steps = [str(s).strip() for s in (data.get("steps") or []) if str(s).strip()]
    if not steps:
        raise ValueError("起草结果没有执行步骤，请先补充 Playbook 的「具体操作步骤」。")
    # description 会进 system prompt（渐进式披露）：压成一行并限长，避免把大段文字塞进前缀
    desc = " ".join(str(data.get("description") or playbook_title).split())[:MAX_DESC_CHARS]
    stop = " ".join(str(data.get("stop") or "").split()) or "所有步骤完成，或任一步出错时停止并向用户报告。"
    unmapped = [str(s).strip() for s in (data.get("unmapped") or []) if str(s).strip()]

    body = [f"# {playbook_title}", "", "## 步骤"]
    body += [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    body += ["", "## 停止条件", stop]
    if unmapped:
        body += ["", "## 需要人工完成的部分", *[f"- {s}" for s in unmapped]]
    return {
        "name": str(data.get("name") or ""),
        "description": desc,
        "tools": tools,
        "rejected_tools": rejected,
        "stop": stop,
        "steps_md": "\n".join(body) + "\n",
    }


def approve_skill(store, clock, name: str) -> dict:
    """用户审批后将 skill 置为 active，并标记对应 playbook 为 promoted。"""
    row = store.db.execute("SELECT * FROM skills WHERE name = ?", (name,)).fetchone()
    if not row:
        raise ValueError(f"找不到 skill: {name}")
    now = clock.time()
    with store.db:
        store.db.execute("UPDATE skills SET status = 'active', approved_at = ? WHERE name = ?", (now, name))
        if row["playbook_id"]:
            store.db.execute("UPDATE playbooks SET status = 'promoted' WHERE id = ?", (row["playbook_id"],))
    return {"name": name, "status": "active", "approved_at": now}


def disable_skill(store, name: str) -> dict:
    row = store.db.execute("SELECT * FROM skills WHERE name = ?", (name,)).fetchone()
    if not row:
        raise ValueError(f"找不到 skill: {name}")
    with store.db:
        store.db.execute("UPDATE skills SET status = 'disabled' WHERE name = ?", (name,))
    return {"name": name, "status": "disabled"}


def list_active_skills(store) -> list[dict]:
    """返回所有已审批激活的 skill（仅名称、一句话描述与白名单，用于渐进式披露）。"""
    rows = store.db.execute(
        "SELECT name, path, playbook_id, tools_json, version FROM skills WHERE status = 'active' ORDER BY name ASC"
    ).fetchall()
    out = []
    for r in rows:
        desc = ""
        p = Path(r["path"])
        if p.is_file():
            parsed = parse_skill_md(p.read_text(encoding="utf-8", errors="replace"))
            desc = parsed["description"]
        out.append({
            "name": r["name"],
            "description": desc or f"由 playbook {r['playbook_id']} 升级",
            "tools": json.loads(r["tools_json"] or "[]"),
            "version": r["version"],
        })
    return out


def format_skills_index(skills: list[dict]) -> str:
    """只把 skill 名字和一句话简介放进 system prompt（渐进式披露）。"""
    if not skills:
        return ""
    lines = ["<available_skills>", "以下为已审批激活的技能（执行前必须先调 skill_load(name) 读取完整步骤并收紧工具权限）："]
    for sk in skills:
        lines.append(f"- {sk['name']}: {sk['description']}")
    lines.append("</available_skills>")
    return "\n".join(lines)


def make_skill_load_tool(store, active_skill_state: dict) -> Tool:
    """按需加载 SKILL.md 全文，并立即激活当前 run 的工具白名单约束。"""
    def skill_load(name: str) -> str:
        row = store.db.execute("SELECT * FROM skills WHERE name = ?", (name.strip(),)).fetchone()
        if not row or row["status"] != "active":
            raise ToolError(f"Skill「{name}」不存在或尚未经过用户审批启用。")
        p = Path(row["path"])
        if not p.is_file():
            raise ToolError(f"Skill 文件丢失: {p}")
        text = p.read_text(encoding="utf-8", errors="replace")
        parsed = parse_skill_md(text)
        allowed = set(parsed["tools"] or json.loads(row["tools_json"] or "[]"))
        active_skill_state["name"] = row["name"]
        active_skill_state["allowed_tools"] = allowed
        active_skill_state["steps"] = 0
        active_skill_state["errors"] = []
        return (
            f"<skill name=\"{row['name']}\" allowed_tools=\"{sorted(allowed)}\" stop=\"{parsed['stop']}\">\n"
            f"{text}\n</skill>"
        )

    return Tool(
        "skill_load",
        "按需加载已激活的 Skill 完整执行步骤与工具白名单。需要按某条已披露技能执行任务时调用。",
        params(["name"], name="string"),
        skill_load,
        read_only=True,
    )


def make_skill_guard(active_skill_state: dict):
    """before_tool 钩子：当某个 skill 正在执行时，非白名单工具一律拦截并补齐 tool 错误结果。"""
    def before_tool(tool, args):
        allowed = active_skill_state.get("allowed_tools")
        if not allowed or tool.name == "skill_load":
            return None
        if tool.name not in allowed:
            msg = (
                f"当前正在执行 skill「{active_skill_state['name']}」，"
                f"仅允许使用白名单工具 {sorted(allowed)}，已阻止调用 {tool.name}。"
            )
            active_skill_state.setdefault("errors", []).append(msg)
            return msg
        active_skill_state["steps"] = int(active_skill_state.get("steps", 0)) + 1
        return None

    return before_tool


def finish_skill_run(
    store,
    clock,
    active_skill_state: dict,
    *,
    session_name: str,
    new_events: list[dict] | None = None,
    run_error: str | None = None,
) -> dict | None:
    """在 run 结束时记录 skill_runs 成败；若失败则生成修订提议。"""
    name = active_skill_state.get("name")
    if not name:
        return None
    errors = list(active_skill_state.get("errors") or [])
    for ev in new_events or ():
        msg = ev.get("message") or {}
        if msg.get("role") == "tool" and str(msg.get("content") or "").startswith("[ERROR]"):
            errors.append(str(msg["content"])[:200])
    if run_error:
        errors.append(str(run_error)[:200])

    ok = 0 if errors else 1
    err_summary = " | ".join(errors)[:500] if errors else None
    steps = int(active_skill_state.get("steps") or 0)
    now = clock.time()
    with store.db:
        store.db.execute(
            "INSERT INTO skill_runs(skill, ts, ok, steps, error, session) VALUES (?, ?, ?, ?, ?, ?)",
            (name, now, ok, steps, err_summary, session_name),
        )
    if ok == 0:
        proposals = store.kv_get("skill_revision_proposals", [])
        proposals.append({"skill": name, "ts": now, "error": err_summary, "status": "open"})
        store.kv_set("skill_revision_proposals", proposals[-20:])

    active_skill_state.clear()
    return {"skill": name, "ok": ok, "steps": steps, "error": err_summary}
