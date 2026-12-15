"""D49 /skill propose：门槛先由代码检查、白名单只留已注册工具、生成后待审批、晚间打卡只提示不代办。"""
import asyncio
from datetime import datetime
from pathlib import Path

from myagent.llm import FakeLLM
from myagent.personal.daily.checkin import compose_evening_checkin
from myagent.personal.skills import parse_skill_md
from myagent.personal.vault.playbooks import list_promotable_playbooks, record_playbook_use
from helpers import Router, make_gateway

PLAYBOOK_MD = """# 笔记检查

## 触发场景
周末整理学习目录前。

## 具体操作步骤
1. 列出学习目录里的笔记
2. 打开最近改过的几篇看看有没有断链
3. 把结论告诉我

## 踩过的坑
不要直接改笔记，只报告。
"""

GOOD_DRAFT = {
    "name": "Check Notes!",
    "description": "周末整理学习目录前，检查笔记\n是否有断链（只读，不改笔记）",
    "steps": ["用 list_notes 列出学习目录", "用 read_note 打开最近改过的笔记检查断链", "向用户报告结论"],
    # shell 未注册（这个 gateway 没给主 agent shell），skill_load 由框架放行，两者都必须被剔除
    "tools": ["list_notes", "read_note", "shell", "skill_load", "read_note"],
    "stop": "检查完成或读不到文件时停止并报告",
    "unmapped": [],
}


def _setup(tmp_path, router):
    vault = tmp_path / "vault"
    (vault / "Playbooks").mkdir(parents=True)
    (vault / "Playbooks" / "笔记检查.md").write_text(PLAYBOOK_MD, encoding="utf-8")
    notes = tmp_path / "notes"
    notes.mkdir()
    gw, _, memory, clock, channels = make_gateway(
        tmp_path, [], router, vault=vault, notes_roots=[notes], start=datetime(2026, 12, 8, 21, 0),
    )
    with memory.store.db:
        memory.store.db.execute(
            "INSERT INTO playbooks(id, path, title, uses, helpful, status)"
            " VALUES ('pb-1', 'Playbooks/笔记检查.md', '笔记检查', 0, 0, 'active')"
        )
    return gw, memory, clock, channels


def test_skill_propose_threshold_whitelist_and_approval(tmp_path):
    router = Router(skill_draft=[GOOD_DRAFT])
    gw, memory, clock, channels = _setup(tmp_path, router)
    store = memory.store

    # 1. 未达门槛：直接拒绝，而且不调模型
    msg = asyncio.run(gw.command("/skill propose pb-1"))
    assert "还没达到升级门槛" in msg
    assert router.calls["skill_draft"] == []
    assert list_promotable_playbooks(store) == []

    record_playbook_use(store, "pb-1", helpful=True)
    record_playbook_use(store, "pb-1", helpful=True)
    assert [p["id"] for p in list_promotable_playbooks(store)] == ["pb-1"]

    # 2. /skill 列表和晚间打卡都只提示命令，不代用户生成
    listing = asyncio.run(gw.command("/skill"))
    assert "/skill propose pb-1" in listing
    checkin = asyncio.run(compose_evening_checkin(store, FakeLLM(completions=["晚安"]), clock))
    assert "可以升级成 Skill 的 Playbook" in checkin["text"]
    assert "/skill propose pb-1" in checkin["text"]
    assert store.db.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0

    # 3. 达标后生成：模型看到 playbook 原文和工具清单；白名单剔除未注册工具和 skill_load
    msg = asyncio.run(gw.command("/skill propose pb-1", channel="fake"))
    assert "已生成 Skill 提议「check-notes」" in msg
    prompt = router.calls["skill_draft"][0][1]["content"]
    assert "不要直接改笔记" in prompt and "<tool_catalog>" in prompt and "- skill_load" not in prompt
    row = store.db.execute("SELECT * FROM skills WHERE name = 'check-notes'").fetchone()
    assert row["status"] == "proposed" and row["playbook_id"] == "pb-1"
    assert row["tools_json"] == '["list_notes", "read_note"]'
    assert "shell" in msg  # 告诉用户剔除了哪些工具
    skill_md = Path(row["path"]).read_text(encoding="utf-8")
    assert "1. 用 list_notes 列出学习目录" in skill_md
    assert "检查完成或读不到文件时停止并报告" in skill_md
    assert channels["fake"].cards and "审批新 Skill：check-notes" in str(channels["fake"].cards[-1])
    # description 会进 system prompt：模型给的换行要被压成一行
    assert parse_skill_md(skill_md)["description"] == "周末整理学习目录前，检查笔记 是否有断链（只读，不改笔记）"

    # 4. 审批前不进 system prompt；重复提议被拒绝；不再出现在可升级列表
    assert "check-notes" not in gw.system_prompt()
    assert "已经有 Skill「check-notes」" in asyncio.run(gw.command("/skill propose pb-1"))
    assert list_promotable_playbooks(store) == []

    # 5. 审批生效：system prompt 只露名字和一句话描述；playbook 标为 promoted
    asyncio.run(gw.command("/skill approve check-notes"))
    sys_p = gw.system_prompt()
    assert "check-notes: 周末整理学习目录前，检查笔记 是否有断链" in sys_p
    assert "检查完成或读不到文件时停止并报告" not in sys_p
    assert store.db.execute("SELECT status FROM playbooks WHERE id = 'pb-1'").fetchone()[0] == "promoted"


def test_skill_propose_rejects_draft_without_usable_tools_and_discard(tmp_path):
    bad = {**GOOD_DRAFT, "tools": ["shell", "send_email"]}
    router = Router(skill_draft=[bad, GOOD_DRAFT])
    gw, memory, _, _ = _setup(tmp_path, router)
    store = memory.store
    for _ in range(2):
        record_playbook_use(store, "pb-1", helpful=True)

    # 起草结果没有任何已注册工具：拒绝生成，不留半成品
    msg = asyncio.run(gw.command("/skill propose pb-1"))
    assert "生成 Skill 失败" in msg and "没有可用的已注册工具" in msg
    assert store.db.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0

    # 再来一次成功生成，然后放弃：proposed → disabled，可以重新提议
    asyncio.run(gw.command("/skill propose pb-1"))
    assert "已放弃 Skill 提议" in asyncio.run(gw.command("/skill discard check-notes"))
    assert store.db.execute("SELECT status FROM skills WHERE name = 'check-notes'").fetchone()[0] == "disabled"
    assert [p["id"] for p in list_promotable_playbooks(store)] == ["pb-1"]
    # 已启用的不能用 discard，只能 disable
    assert "没有待审批的 Skill" in asyncio.run(gw.command("/skill discard nope"))


def test_skill_propose_unknown_and_missing_file(tmp_path):
    gw, memory, _, _ = _setup(tmp_path, Router())
    assert "找不到 Playbook" in asyncio.run(gw.command("/skill propose pb-x"))
    assert "没有达到升级门槛" in asyncio.run(gw.command("/skill propose"))
    for _ in range(2):
        record_playbook_use(memory.store, "pb-1", helpful=True)
    (gw.cfg.vault / "Playbooks" / "笔记检查.md").unlink()
    assert "Playbook 文件不存在" in asyncio.run(gw.command("/skill propose pb-1"))
