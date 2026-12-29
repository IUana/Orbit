"""用户画像管理（/profile）、4 问冷启动引导与 USER_SEED.md 导入测试。"""
import asyncio

from myagent.personal.channels import Inbound
from myagent.personal.profile import PROFILE_BLOCKS, has_active_profile_init
from helpers import make_gateway, say


def is_profile_empty(store) -> bool:
    return all(not (store.block(label) or {}).get("value", "").strip() for label in PROFILE_BLOCKS)


def test_profile_crud_commands_and_guard(tmp_path):
    gw, _, memory, _, channels = make_gateway(tmp_path, [], blocked_keywords=["SecretCo"])
    ch = channels["fake"]

    assert is_profile_empty(memory.store)
    out = asyncio.run(gw.command("/profile"))
    assert "[user_profile] (0/2000)" in out
    assert "（空）" in out

    # 追加（自动附日期 + 支持简写 p / f）
    r1 = asyncio.run(gw.command("/profile add p 身份：城市规划方向研究生"))
    assert "user_profile 第 1 条" in r1
    r2 = asyncio.run(gw.command("/profile add f 推进 Personal Agent 联调"))
    assert "已加进重点清单" in r2                                   # 近期重心是一份清单（D100）
    assert not is_profile_empty(memory.store)

    shown = asyncio.run(gw.command("/profile show"))
    assert "1. 身份：城市规划方向研究生（2026-10-25）" in shown
    assert "1. 主线：[1] 推进 Personal Agent 联调（2026-10-25 起）" in shown

    # 按行号原地替换
    r_edit = asyncio.run(gw.command("/profile edit p 1 偏好：结论先行，中文交流保留英文术语"))
    assert "已更新 user_profile 第 1 条" in r_edit
    assert "偏好：结论先行" in memory.store.block("user_profile")["value"]
    assert "城市规划" not in memory.store.block("user_profile")["value"]

    # 黑名单硬拦截（不提供 --force，不落库且脱敏记录）
    bad_sk = "sk-" + "ProfileSecretTest999999"
    r_sec = asyncio.run(gw.command(f"/profile add p 我的密钥 {bad_sk}"))
    assert "安全策略拦截" in r_sec
    assert bad_sk not in memory.store.block("user_profile")["value"]
    r_work = asyncio.run(gw.command("/profile add f 处理 SecretCo 内部需求"))
    assert "安全策略拦截" in r_work

    # 按行号删除与 clear 严格校验完整块名
    asyncio.run(gw.command("/profile add p 常用编辑器是 VS Code"))
    r_rm = asyncio.run(gw.command("/profile rm p 2"))
    assert "已删除 user_profile 第 2 条" in r_rm and "VS Code" not in memory.store.block("user_profile")["value"]
    assert "/重点 完成" in asyncio.run(gw.command("/profile rm f 1"))
    asyncio.run(gw.command("/重点 完成 1"))
    assert memory.store.block("current_focus")["value"] == ""

    r_clear_short = asyncio.run(gw.command("/profile clear p"))
    assert "完整块名" in r_clear_short
    assert memory.store.block("user_profile")["value"] != ""

    r_clear = asyncio.run(gw.command("/profile clear user_profile"))
    assert "已清空 user_profile" in r_clear
    assert is_profile_empty(memory.store)

    # 校验 memory_events 记录了用户操作
    ops = [e["op"] for e in memory.store.events(20)]
    assert {"PROFILE_ADD", "PROFILE_EDIT", "PROFILE_RM", "PROFILE_CLEAR", "CORE_BLOCKED"} <= set(ops)
    assert ch.replies == []


def test_profile_init_four_step_onboarding_and_confirm(tmp_path):
    gw, llm, memory, _, channels = make_gateway(tmp_path, [{"content": "收到，我记住你的画像了。"}])
    ch = channels["fake"]

    async def run():
        await gw.handle(Inbound("fake", "/profile init"))
        assert has_active_profile_init(memory.store)
        assert "冷启动 1/4" in ch.replies[-1]

        # 第 1 题误贴密钥：必须被拦并停留在第 1 题，绝不暂存进 kv
        bad_sk = "sk-" + "OnboardingSecret1234567"
        await gw.handle(Inbound("fake", f"我的 key 是 {bad_sk}"))
        assert "写入黑名单" in ch.replies[-1]
        assert "冷启动 1/4" in ch.replies[-1]
        assert bad_sk not in str(memory.store.kv_get("active_profile_init"))

        # 正常回答第 1–3 题，第 4 题跳过
        await gw.handle(Inbound("fake", "城市规划研究生，Mac + Word"))
        assert "冷启动 2/4" in ch.replies[-1]
        await gw.handle(Inbound("fake", "中文交流保留英文，结论先行"))
        assert "冷启动 3/4" in ch.replies[-1]
        await gw.handle(Inbound("fake", "完成 Personal Agent W1 联调"))
        assert "冷启动 4/4" in ch.replies[-1]
        await gw.handle(Inbound("fake", "跳过"))
        assert "冷启动画像预览" in ch.replies[-1]
        # 未确认前不写入 core_blocks
        assert is_profile_empty(memory.store)

        # 确认落库
        await gw.handle(Inbound("fake", "确认"))
        assert not has_active_profile_init(memory.store)
        assert "画像已写入" in ch.replies[-1]

        # 下一轮对话的 system prompt 自动带入新画像（不变量 2）
        await say(gw, "你好")

    asyncio.run(run())
    up = memory.store.block("user_profile")["value"]
    cf = memory.store.block("current_focus")["value"]
    assert "城市规划研究生，Mac + Word" in up
    assert "中文交流保留英文，结论先行" in up
    assert "完成 Personal Agent W1 联调" in cf
    # 验证主 LLM 看到的 system prompt 包含更新后的画像
    sys_prompt = llm.seen[0][0]["content"]
    assert "城市规划研究生，Mac + Word" in sys_prompt
    assert "完成 Personal Agent W1 联调" in sys_prompt


def test_profile_import_seed_preview_apply_and_security(tmp_path):
    gw, _, memory, _, channels = make_gateway(tmp_path, [], blocked_keywords=["ForbiddenOrg"])
    ch = channels["fake"]

    seed_path = gw.cfg.home / "USER_SEED.md"
    seed_path.write_text(
        "# 我的个人画像种子\n"
        "<!-- 注释行应被忽略 -->\n\n"
        "## user_profile\n"
        "- 身份：城市规划研究生\n"
        "- 偏好：回复简洁，技术词保留英文\n\n"
        "## current_focus\n"
        "1. 推进 W2 早报与隔离分读器\n",
        encoding="utf-8",
    )

    # 默认导入先预览，确认后落库
    preview = asyncio.run(gw.command("/profile import"))
    assert "种子导入" in preview
    assert is_profile_empty(memory.store)
    confirm_msg = asyncio.run(gw.command("/profile confirm"))
    assert "画像已写入" in confirm_msg
    assert "城市规划研究生" in memory.store.block("user_profile")["value"]
    assert "推进 W2 早报与隔离分读器" in memory.store.block("current_focus")["value"]

    # --reset --apply 一步覆盖
    seed_path.write_text("## current_focus\n- 切换到 W4 Vault 与掌握度\n", encoding="utf-8")
    applied = asyncio.run(gw.command("/profile import --reset --apply"))
    assert "已从" in applied
    assert memory.store.block("current_focus")["value"] == "主线：[2] 切换到 W4 Vault 与掌握度（2026-10-25 起）"
    assert "W2" not in memory.store.block("current_focus")["value"]

    # 越界路径必须拒绝
    outside = tmp_path / "outside_seed.md"
    outside.write_text("## user_profile\n- 越界内容\n", encoding="utf-8")
    denied = asyncio.run(gw.command(f"/profile import {outside}"))
    assert "不在允许目录内" in denied

    # 含敏感词的种子文件必须整批拦截
    bad_seed = gw.cfg.home / "BAD_SEED.md"
    bad_seed.write_text("## user_profile\n- 正常条目\n- 在 ForbiddenOrg 实习\n", encoding="utf-8")
    blocked_msg = asyncio.run(gw.command("/profile import BAD_SEED.md --apply"))
    assert "命中写入黑名单" in blocked_msg
    assert "ForbiddenOrg" not in memory.store.block("user_profile")["value"]
    assert ch.replies == []


def test_profile_init_and_review_interview_are_mutually_exclusive(tmp_path):
    gw, _, memory, _, _ = make_gateway(tmp_path, [])

    r1 = asyncio.run(gw.command("/profile init"))
    assert "冷启动 1/4" in r1
    r_conflict = asyncio.run(gw.command("/复盘 测试主题"))
    assert "/profile 冷启动引导" in r_conflict

    assert "已取消" in asyncio.run(gw.command("/profile cancel"))
    r2 = asyncio.run(gw.command("/复盘 测试主题"))
    assert "已开始 /复盘 访谈" in r2 and "测试主题" in r2
    r_conflict2 = asyncio.run(gw.command("/profile init"))
    assert "/复盘 访谈" in r_conflict2
    asyncio.run(gw.command("/复盘 cancel"))
    assert not has_active_profile_init(memory.store)
