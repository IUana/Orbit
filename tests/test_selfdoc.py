"""12-13 issue：agent 不知道自己的构造，反过来问用户“终端那条线是真的吗”“有没有审批弹窗”。"""
from types import SimpleNamespace

from myagent.personal import approval, prompts, rules
from myagent.personal.autonomy import CONFIRM, builtin_level
from myagent.extensions.feishu import channel as feishu
from myagent.personal.channels import local
from myagent.personal.selfdoc import OVERVIEW, make_self_docs_tool, search


def test_overview_is_in_main_prompt_only(tmp_path):
    main = prompts.build_personal_prompt(tmp_path, "<core_memory/>")
    assert "<about_myself>" in main and "self_docs" in main
    assert "<about_myself>" not in prompts.build_personal_prompt(tmp_path, "<core_memory/>", proactive=True)


def test_overview_facts_match_the_code():
    """自我说明里写死的几条事实要和代码一致：改了架构而没改说明，这里会挂。"""
    assert "127.0.0.1" in OVERVIEW and "127.0.0.1" in (local.__doc__ or "")          # 终端走本机 TCP，不走 WebSocket
    assert "WebSocket" in OVERVIEW and "WebSocket" in (feishu.__doc__ or "")
    assert "审批：有" in OVERVIEW and approval.Approvals().timeout == 300.0           # 默认 5 分钟
    assert f"{approval.KEEP_SECONDS // 3600} 小时内" in OVERVIEW and "/审批" in OVERVIEW and "守护进程" in OVERVIEW       # D97
    for name in ("write_note", "delegate_coding", "reminder_cancel"):
        assert builtin_level(SimpleNamespace(name=name, read_only=False), None, "main")[0] == CONFIRM
    assert "desktop" in (local.__doc__ or "") + local.__loader__.get_source(local.__name__)   # 桌面壳也走本机渠道
    from myagent.personal.settings import CHAT_SETTABLE
    assert "/ext enable" in OVERVIEW and "PA_HOME/extensions" in OVERVIEW            # D83：扩展只能由用户启用
    assert f"每种场合最多 {rules.MAX_PER_OCCASION} 条" in OVERVIEW and "rule_add" in OVERVIEW
    assert "where=pc" in OVERVIEW and "/编码" in OVERVIEW                              # D98：默认在沙箱里，合进来由用户点
    assert "config_set" in OVERVIEW and not any(k.endswith("_KEY") for k in CHAT_SETTABLE)   # 密钥不能在对话里改


def test_self_docs_searches_design_docs(tmp_path):
    (tmp_path / "DESIGN.md").write_text("# 设计\n\n## 2. 架构\n\n本机渠道只听 127.0.0.1，pa 是客户端，不经过飞书。\n\n"
                                        "| D55 | **Personal Agent CLI（pa）**：常驻网关 + 本机客户端 | 理由 |\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# AGENTS\n\n审批卡片：写操作执行前要用户确认，拒绝也回给模型。\n", encoding="utf-8")
    hits = search("本机渠道 pa", tmp_path)
    assert hits and "127.0.0.1" in hits[0][1]
    tool = make_self_docs_tool(tmp_path)
    assert tool.read_only and not tool.untrusted
    assert "审批卡片" in tool.run(query="审批")
    assert "没有找到" in tool.run(query="量子纠缠")


def test_self_docs_reads_real_repo_docs():
    assert any("D55" in h for h, _ in search("Personal Agent CLI 本机客户端 常驻网关"))
