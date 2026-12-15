"""写入黑名单过滤（#3）离线测试：覆盖四类拦截、低误报、脱敏审计与全写入链路。"""
import asyncio

import pytest

from myagent.llm import FakeLLM
from myagent.personal.config import Config
from myagent.personal.memory.episodes import build_episodes
from myagent.personal.memory.facts import extract_facts
from myagent.personal.memory.reflect import reflect
from myagent.personal.memory.write_filter import is_allowed_memory, redact_for_log, rejection_reason
from myagent.tools import ToolError
from helpers import Router, make_gateway, make_memory


def test_filter_rules_and_low_false_positives():
    fake_sk = "sk-" + "AbCdEf1234567890GhIjKl"
    fake_ghp = "ghp_" + "1234567890abcdefghij1234567890"
    fake_jwt = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTYifQ." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV"
    fake_pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIE..."

    assert rejection_reason("") == "empty"
    assert rejection_reason(f"我的 key 是 {fake_sk}") == "secret"
    assert rejection_reason(f"token: {fake_ghp}") == "secret"
    assert rejection_reason(f"auth header {fake_jwt}") == "secret"
    assert rejection_reason(fake_pem) == "secret"
    assert rejection_reason("MAIL_PASS=SuperSecret9988") == "secret"
    assert rejection_reason("身份证 11010119980512123X") == "pii"
    assert rejection_reason("银行卡号：6222 0210 0112 3456 789") == "pii"
    assert rejection_reason("Traceback (most recent call last):\n  File \"a.py\", line 1, in <module>") == "traceback"
    assert rejection_reason("今天开完 AcmeCorp 内网周会", blocked_keywords=["AcmeCorp"]) == "work_boundary"
    assert rejection_reason("短缩写 ABC 命中词边界", blocked_keywords=["abc"]) == "work_boundary"

    # 正常科研、开发与偏好描述不应误杀
    benign = [
        "用户把 API 密钥保存在本地 .env 文件里，不提交 git",
        "用户主要调用 DeepSeek API 做 Agent 实验",
        "论文 arXiv:2504.19413 讨论 Mem0 的两阶段事实更新",
        "昨天排查了 asyncio 的 CancelledError 异常",
        "示例配置：LLM_API_KEY=your_api_key 和 MAIL_PASS=********",
        "单词 abstract 和 cabc 不应命中短词边界",
    ]
    for text in benign:
        assert is_allowed_memory(text, blocked_keywords=["abc"]), f"误拦截了正常文本: {text}"


def test_store_blocks_and_redacts_audit_log(tmp_path):
    memory, _ = make_memory(tmp_path)
    store = memory.store
    store.set_blocked_keywords(["SecretInternCo"])

    secret_val = "sk-" + "99887766554433221100aa"
    with pytest.raises(ValueError, match="secret"):
        store.add("fact", f"用户的密钥是 {secret_val}")

    with pytest.raises(ValueError, match="work_boundary"):
        store.set_block("user_profile", "在 SecretInternCo 实习做内部项目", actor="user")

    # 允许清空核心块（value=""）
    store.set_block("user_profile", "", actor="user", op="PROFILE_CLEAR")

    # 审计事件必须留痕且彻底脱敏，绝不残留明文密钥或公司敏感词
    assert store.select() == []
    events = store.events(20)
    ops = {e["op"] for e in events}
    assert "BLOCKED" in ops
    assert "CORE_BLOCKED" in ops
    joined = "\n".join(f"{e.get('old_text') or ''} {e.get('new_text') or ''} {e.get('reason') or ''}" for e in events)
    assert secret_val not in joined
    assert "SecretInternCo" not in joined
    assert "[REDACTED:secret" in joined
    assert "[REDACTED:work_boundary" in joined
    assert redact_for_log(secret_val, "secret").startswith("[REDACTED:secret")


def test_core_memory_tools_raise_tool_error_on_blacklist(tmp_path):
    memory, _ = make_memory(tmp_path)
    tools = {t.name: t for t in memory.tools()}
    secret_val = "sk-" + "ToolErrorSecretKey123456"

    with pytest.raises(ToolError, match="安全策略拦截"):
        tools["core_memory_append"].run(label="user_profile", text=f"我的 key={secret_val}")

    # 正常条目可写入，随后替换成敏感内容应被拦下且不改动旧值
    tools["core_memory_append"].run(label="user_profile", text="偏好中文交流，技术名词保留英文")
    with pytest.raises(ToolError, match="安全策略拦截"):
        tools["core_memory_replace"].run(
            label="user_profile",
            old_text="偏好中文交流，技术名词保留英文",
            new_text="MAIL_PASS=RealMailPass987",
        )
    assert memory.store.block("user_profile")["value"] == "偏好中文交流，技术名词保留英文"
    # 替换为空串（删除）应当放行
    tools["core_memory_replace"].run(
        label="user_profile", old_text="偏好中文交流，技术名词保留英文", new_text=""
    )
    assert memory.store.block("user_profile")["value"] == ""


def test_extract_facts_skips_blocked_items_without_dropping_valid_ones(tmp_path):
    secret_val = "sk-" + "BatchMixedSecret12345678"
    router = Router(
        extract=[{
            "facts": [
                {"text": "用户偏好在 Windows 10 上用 conda 管理 Python 环境", "importance": 7},
                {"text": f"用户的 API Key 是 {secret_val}", "importance": 9},
                {"text": "用户在 SecretCorp 负责内部代码审计", "importance": 8},
            ]
        }]
    )
    memory, clock = make_memory(tmp_path, router)
    memory.store.set_blocked_keywords(["SecretCorp"])

    stats = asyncio.run(extract_facts(
        memory.llm, memory.store, memory.retriever, memory.embedder, clock,
        user_turns=[{"ts": clock.time(), "text": "测试混合抽取"}],
        context=[],
        source={"origin": "owner"},
        mode="update",
    ))
    assert stats["ADD"] == 1
    assert stats["BLOCKED"] == 2
    saved = memory.store.select(("fact",))
    assert len(saved) == 1
    assert "conda" in saved[0]["text"]
    # 验证密钥未被写入 memory_events
    all_ev = "\n".join(str(e["new_text"] or "") for e in memory.store.events(20))
    assert secret_val not in all_ev
    assert "SecretCorp" not in all_ev


def test_episodes_and_reflect_block_sensitive_outputs(tmp_path):
    secret_val = "ghp_" + "9876543210abcdefghij0987654321"
    router = Router(
        episode=[{
            "episodes": [
                {"text": "讨论了 Personal Agent 的早报重排方案", "importance": 6},
                {"text": f"助手不小心提到了 {secret_val}", "importance": 6},
            ]
        }],
        questions=[{"questions": ["用户的学习习惯是什么？"]}],
        insights=[{
            "insights": [
                {"text": f"用户把令牌 {secret_val} 放进了日志", "evidence": [0], "importance": 7},
                {"text": "用户习惯先写测试再重构记忆模块", "evidence": [0], "importance": 7},
            ]
        }],
    )
    memory, clock = make_memory(tmp_path, router)
    # 预先放入 5 条正常事实，满足 reflect 的最低条数要求
    for i in range(5):
        vec = asyncio.run(memory.embedder.embed([f"用户坚持每日记录学习笔记 {i}"]))[0]
        memory.store.add("fact", f"用户坚持每日记录学习笔记 {i}", vec=vec)

    ep_ids = asyncio.run(build_episodes(
        memory.llm, memory.store, memory.embedder,
        transcript=[{"ts": clock.time(), "role": "user", "text": "聊聊早报重排"}],
        source={"session": "s1.jsonl"},
    ))
    assert len(ep_ids) == 1
    assert "早报重排" in memory.store.get(ep_ids[0])["text"]

    ref_ids = asyncio.run(reflect(memory.llm, memory.store, memory.retriever, memory.embedder))
    assert len(ref_ids) == 1
    assert "先写测试" in memory.store.get(ref_ids[0])["text"]


def test_config_from_env_and_gateway_wire_blocked_keywords(tmp_path, monkeypatch):
    monkeypatch.setenv("PA_HOME", str(tmp_path / "pa"))
    monkeypatch.setenv("PA_BLOCKED_KEYWORDS", "AlphaInc; BetaLab，GammaProj")
    cfg = Config.from_env()
    assert cfg.blocked_keywords == ["AlphaInc", "BetaLab", "GammaProj"]

    gw, _, memory, _, _ = make_gateway(tmp_path, [], blocked_keywords=["InternSecretCo"])
    assert memory.store.check_write("整理 InternSecretCo 文档") == "work_boundary"
    assert gw.memory.store.check_write("学习 AI Security 论文") == ""
