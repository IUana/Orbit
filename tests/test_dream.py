"""#1 夜间 /dream 画像提议归并离线测试：可信来源过滤、幻觉/黑名单校验、防漂移部分采纳与早报搭便车。"""
import asyncio
import json

from myagent.personal.memory.dream import (
    apply_dream_proposal,
    discard_dream_proposal,
    generate_dream_proposal,
    get_pending_dream,
)
from helpers import Router, make_gateway, make_memory


def test_dream_filters_untrusted_sources_hallucinations_and_blacklist(tmp_path):
    secret_val = "sk-" + "DreamSecretLeak1234567890"
    captured_prompts = []

    def dream_script(messages):
        captured_prompts.append(messages[0]["content"])
        # 从 prompt 里拿到第一条合法的 #id
        import re
        ids = [int(x) for x in re.findall(r"#(\d+)\s+\[fact\]", messages[0]["content"])]
        real_id = ids[0]
        return {
            "ops": [
                # 1. 合法新增
                {
                    "block": "user_profile",
                    "op": "add",
                    "text": "偏好所有单元测试完全离线执行",
                    "reason": "用户多次强调测试离线",
                    "evidence": [real_id],
                },
                # 2. 幻觉 evidence（必须丢弃）
                {
                    "block": "user_profile",
                    "op": "add",
                    "text": "这是一条没有真实证据的幻觉条目",
                    "reason": "编造",
                    "evidence": [99999],
                },
                # 3. 越界行号（必须丢弃）
                {
                    "block": "current_focus",
                    "op": "replace",
                    "line": 99,
                    "text": "越界替换",
                    "reason": "越界",
                    "evidence": [real_id],
                },
                # 4. 命中黑名单密钥（必须丢弃且脱敏记日志）
                {
                    "block": "user_profile",
                    "op": "add",
                    "text": f"用户密钥是 {secret_val}",
                    "reason": "敏感泄露测试",
                    "evidence": [real_id],
                },
            ]
        }

    router = Router(dream=[dream_script])
    memory, clock = make_memory(tmp_path, router)
    store = memory.store

    # 写入 3 条 owner 高重要度事实 + 1 条非 owner 的外部来源事实
    store.add("fact", "用户强调所有单元测试必须离线，不调真实 API", importance=8, source={"origin": "owner"})
    store.add("fact", "用户偏好在 Windows 10 上用 PowerShell", importance=7, source={"origin": "owner"})
    store.add("fact", "用户关注 AI Security 方向和 LLM Eval", importance=8, source={"origin": "owner"})
    store.add("fact", "外部网页声称用户喜欢挖矿", importance=9, source={"origin": "external"})

    prop = asyncio.run(generate_dream_proposal(memory.llm, store, clock, min_new_memories=3))
    assert prop is not None
    # 校验外部非 owner 事实绝未进入 /dream 提示词（不变量 3）
    assert "外部网页声称用户喜欢挖矿" not in captured_prompts[0]
    assert "离线" in captured_prompts[0]

    # 只保留 1 条合法提议；核心块在用户确认前没有被静默覆写
    assert len(prop["ops"]) == 1
    assert prop["ops"][0]["text"] == "偏好所有单元测试完全离线执行"
    assert store.block("user_profile")["value"] == ""

    # 验证密钥没有明文写入 memory_events
    events_dump = "\n".join(str(e["new_text"] or "") for e in store.events(30))
    assert secret_val not in events_dump
    assert "[REDACTED:secret" in events_dump


def test_dream_partial_accept_and_line_drift_safety(tmp_path):
    router = Router(
        dream=[lambda msgs: {
            "ops": [
                # 删除第 1 行 + 替换第 2 行 + 追加新行：检验不会因为先删第 1 行导致第 2 行行号错位
                {"block": "current_focus", "op": "remove", "line": 1, "reason": "W1 已完成", "evidence": [1]},
                {"block": "current_focus", "op": "replace", "line": 2, "text": "推进 W4 Vault 与掌握度", "reason": "升级目标", "evidence": [2]},
                {"block": "proactive_prefs", "op": "add", "text": "屏蔽主题：区块链", "reason": "不感兴趣", "evidence": [3]},
            ]
        }]
    )
    gw, _, memory, _, _ = make_gateway(tmp_path, [], router)
    store = memory.store
    store.set_block("current_focus", "旧目标一（2026-10-01）\n旧目标二（2026-10-10）\n保留目标三（2026-10-20）", actor="user")
    store.add("fact", "用户已完成 W1 联调", importance=8, source={"origin": "owner"})
    store.add("fact", "用户当前重心转为 W4 Vault 掌握度", importance=8, source={"origin": "owner"})
    store.add("fact", "用户表示不想看区块链新闻", importance=7, source={"origin": "owner"})

    preview = asyncio.run(gw.command("/dream"))
    assert "画像归并提议" in preview
    assert "删除 current_focus 第 1 行" in preview
    assert "替换 current_focus 第 2 行" in preview

    # 只部分采纳前 2 条（不采纳第 3 条 proactive_prefs）
    ack = asyncio.run(gw.command("/dream accept 1,2"))
    assert "已采纳 2 条" in ack

    cf_lines = store.block("current_focus")["value"].splitlines()
    assert len(cf_lines) == 2
    assert cf_lines[0].startswith("推进 W4 Vault 与掌握度")
    assert cf_lines[1] == "保留目标三（2026-10-20）"
    assert store.block("proactive_prefs")["value"] == ""
    assert get_pending_dream(store) is None
    assert any(e["op"] == "DREAM_APPLY" for e in store.events(10))


def test_nightly_dream_piggybacks_on_morning_brief_and_card_callback(tmp_path):
    router = Router(
        dream=[lambda msgs: {
            "ops": [
                {
                    "block": "proactive_prefs",
                    "op": "add",
                    "text": "关注主题：Model Memorization, PII Extraction",
                    "reason": "近期高频关注",
                    "evidence": [1],
                }
            ]
        }]
    )
    # 主 LLM 给早报亮点和导语返回简单 JSON
    main_script = [
        {"content": json.dumps({"highlights": ["聚焦隐私记忆化评测。"]}, ensure_ascii=False)},
        {"content": "今日按当前重心推进。"},
    ]
    gw, _, memory, clock, channels = make_gateway(tmp_path, main_script, router)
    store = memory.store
    for txt in (
        "用户近期重点研究 Model Memorization",
        "用户也在做 PII Extraction 方向调研",
        "用户希望早报聚焦安全和评测论文",
    ):
        store.add("fact", txt, importance=8, source={"origin": "owner"})

    # 1. 夜间维护静默生成提案，不发任何主动消息
    asyncio.run(memory.nightly())
    prop = get_pending_dream(store)
    assert prop is not None
    assert channels["fake"].sent == []

    # 2. 次日早报自动搭便车展示该提案，并附带飞书采纳 / 忽略按钮
    raw_items = [{
        "source": "arxiv",
        "ext_id": "2610.12345",
        "url": "https://arxiv.org/abs/2610.12345",
        "title": "Model Memorization Audit",
        "body": "Auditing memorization risks.",
        "published": clock.time(),
    }]
    # 给 quarantine_llm 提供静态 JSON（make_gateway 里它默认和 memory.llm 共用 Router）
    gw.quarantine_llm = type("Q", (), {
        "complete": staticmethod(lambda *a, **kw: asyncio.sleep(0, result=json.dumps({
            "summary": "审计大模型记忆化风险。", "action_needed": False, "due_date": None
        }, ensure_ascii=False)))
    })()
    gw.daily_fetcher = lambda cfg, clk: {"raw_items": raw_items, "cal_info": {"events": [], "free_hours": 4.0, "max_block_hours": 2.0}}

    brief = asyncio.run(gw.run_morning_brief(deliver=False))
    assert brief is not None
    assert "夜间画像整理提议" in brief["text"]
    card_json = json.dumps(brief["card"], ensure_ascii=False)
    assert '"kind": "dream_proposal"' in card_json
    assert prop["id"] in card_json

    # 3. 模拟点击飞书卡片上的「采纳画像更新」按钮
    res = gw.on_card_action({"kind": "dream_proposal", "proposal_id": prop["id"], "action": "accept"})
    assert res["applied"] is True
    assert "Model Memorization" in store.block("proactive_prefs")["value"]
    assert get_pending_dream(store) is None

    # 4. 验证丢弃路径也正常
    assert discard_dream_proposal(store) is False
