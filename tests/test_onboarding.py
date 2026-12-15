"""D70 首启向导后端与功能模块开关。测通用假客户端，不联网。"""
import asyncio
from types import SimpleNamespace

import pytest

from helpers import make_gateway
from myagent.personal import gateway as gw_mod
from myagent.personal import onboarding as ob
from myagent.personal.config import Config
from myagent.personal.daily.sources import load_sources_config
from myagent.personal.modules import MODULE_COMMANDS, MODULE_TOOLS, parse
from myagent.personal.settings import Settings, SettingsError


def _settings(tmp_path):
    return Settings(tmp_path, environ={}, external=set())


class FakeClient:
    """假的 AsyncOpenAI：只实现向导用到的三个调用。"""

    def __init__(self, models=("deepseek-chat", "deepseek-reasoner"), fail=None, dim=1024):
        self.calls = []

        async def list_models():
            self.calls.append("models")
            if fail == "models":
                raise RuntimeError("no /models")
            return SimpleNamespace(data=[SimpleNamespace(id=m) for m in models])

        async def chat(**kw):
            self.calls.append(("chat", kw["model"], kw["max_tokens"]))
            if fail == "chat":
                raise type("AuthenticationError", (Exception,), {"status_code": 401})("bad key")
            return SimpleNamespace()

        async def embed(**kw):
            self.calls.append(("embed", kw["model"]))
            return SimpleNamespace(data=[SimpleNamespace(embedding=[0.0] * dim)])
        self.models = SimpleNamespace(list=list_models)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=chat))
        self.embeddings = SimpleNamespace(create=embed)


def test_module_tables_name_real_tools_and_commands(tmp_path):
    gw, *_ = make_gateway(tmp_path, [], notes_roots=[tmp_path], notes_write_dir=tmp_path, vault=tmp_path)
    names = set(gw.tools) | {"arxiv_search"}               # 测试网关关掉了 arXiv 工具
    for module, tools in MODULE_TOOLS.items():
        assert tools <= names, f"{module} 里有不存在的工具：{tools - names}"
    known = {c for c, _ in gw_mod.COMMANDS}
    for module, cmds in MODULE_COMMANDS.items():
        assert cmds <= known, f"{module} 里有不存在的命令：{cmds - known}"


def test_disabled_modules_hide_tools_commands_and_sources(tmp_path, monkeypatch):
    gw, *_ = make_gateway(tmp_path, [], modules={"learning"})
    assert "ledger_add" not in gw.tools and "travel_plan" not in gw.tools and "memory_search" in gw.tools
    out = asyncio.run(gw.command("/记账 35 午饭"))
    assert "记账模块没有开启" in out
    assert gw.memory.store.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0
    assert load_sources_config(tmp_path, {"learning"})["venues_enabled"] is False
    for k, v in {"PA_HOME": str(tmp_path), "PA_MODULES": "ledger", "MAIL_IMAP_HOST": "imap.example.com",
                 "CAL_ICS_URLS": "https://cal.example.com/a.ics"}.items():
        monkeypatch.setenv(k, v)
    cfg = Config.from_env()
    assert cfg.modules == {"ledger"} and cfg.mail_imap_host is None and cfg.cal_ics_urls == []
    assert parse(None) == set(parse("learning,papers,ledger,travel,mail,calendar")) and parse(",") == set()
    with pytest.raises(SettingsError, match="不认识"):
        _settings(tmp_path).update({"PA_MODULES": "learning,games"})


def test_test_chat_and_embedding_with_fake_client():
    c = FakeClient()
    res = asyncio.run(ob.test_chat("deepseek", "sk-x", client=c))
    assert res["ok"] and res["models"] == ["deepseek-chat", "deepseek-reasoner"] and ("chat",) not in c.calls
    res = asyncio.run(ob.test_chat("deepseek", "sk-x", "deepseek-chat", client=c))
    assert res["ok"] and res["checked"] == "chat" and ("chat", "deepseek-chat", 1) in c.calls
    bad = asyncio.run(ob.test_chat("deepseek", "sk-x", "deepseek-chat", client=FakeClient(fail="chat")))
    assert not bad["ok"] and "401" in bad["error"] and "sk-x" not in bad["error"]
    no_list = asyncio.run(ob.test_chat("teleai", "k", client=FakeClient(fail="models")))
    assert not no_list["ok"] and "直接填模型名" in no_list["error"]
    emb = asyncio.run(ob.test_embedding("siliconflow", "k", client=FakeClient(dim=1024)))
    assert emb == {"ok": True, "dim": 1024, "model": "BAAI/bge-m3"}
    with pytest.raises(SettingsError, match="没有预设的向量模型"):
        asyncio.run(ob.test_embedding("deepseek", "k", client=FakeClient()))
    with pytest.raises(SettingsError, match="接口地址"):
        asyncio.run(ob.test_chat("custom", "k", client=FakeClient()))


def test_save_models_splits_embedding_provider(tmp_path):
    s = _settings(tmp_path)
    chat = {"provider": "deepseek", "api_key": "sk-deepseek-1234", "model": "deepseek-chat"}
    with pytest.raises(SettingsError, match="没有向量模型"):
        ob.save_models(s, chat)
    res = ob.save_models(s, chat, {"provider": "siliconflow", "api_key": "sk-silicon-5678"})
    assert res["restart"] and s.missing() == []
    from dotenv import dotenv_values
    vals = dotenv_values(tmp_path / ".env")
    assert vals["LLM_BASE_URL"] == "https://api.deepseek.com/v1" and vals["EMB_MODEL_ID"] == "BAAI/bge-m3"
    assert vals["EMB_API_KEY"] == "sk-silicon-5678" and "BG_LLM_API_KEY" not in vals
    ob.save_models(s, {"provider": "qwen", "api_key": "sk-qwen-0000", "model": "qwen-plus"})   # 一家两用，一个 key
    vals = dotenv_values(tmp_path / ".env")
    assert vals["EMB_API_KEY"] == "sk-qwen-0000" and vals["EMB_MODEL_ID"] == "text-embedding-v3"


def test_profile_submit_preview_confirm_and_filter(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    store, clock = gw.memory.store, gw.clock
    answers = {"identity": "大三学生，学 Python", "focus": "期末复习数据结构", "prefs": "跳过"}
    pre = ob.profile_submit(store, clock, answers, confirm=False)
    assert not pre["committed"] and "期末复习数据结构" in pre["draft"]["current_focus"]
    assert not (store.block("current_focus") or {}).get("value")
    assert ob.profile_submit(store, clock, answers, confirm=True)["committed"]
    assert "大三学生" in store.block("user_profile")["value"]
    with pytest.raises(SettingsError, match="不能写进画像"):
        ob.profile_submit(store, clock, {"identity": "我的 key 是 sk-test1234567890abcdef1234567890abcd"}, confirm=True)


def test_paper_keywords_only_written_for_new_users(tmp_path):
    s = _settings(tmp_path)
    assert ob.write_paper_keywords(s, ["RAG", "agent memory"])["written"]
    assert load_sources_config(tmp_path)["keywords"] == ["RAG", "agent memory"]
    again = ob.write_paper_keywords(s, ["other"])
    assert not again["written"] and "设置页" in again["reason"]


def test_wizard_state_walks_through_steps(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    gw.settings.environ, gw.settings.external = {}, set()

    def step():
        return asyncio.run(gw.wizard_request({"type": "wizard_state", "req": 1}))["step"]
    assert step() == "models"
    ob.save_models(gw.settings, {"provider": "qwen", "api_key": "sk-qwen-0000", "model": "qwen-plus"})
    assert step() == "modules"
    out = asyncio.run(gw.wizard_request({"type": "wizard_modules", "modules": ["learning", "ledger"]}))
    assert out["type"] == "wizard_saved" and step() == "profile"
    asyncio.run(gw.wizard_request({"type": "wizard_profile", "confirm": True, "answers": {"focus": "准备考研"},
                                   "keywords": ["LLM safety"]}))
    assert step() == "finish" and (gw.cfg.home / "sources.toml").is_file()
    done = asyncio.run(gw.wizard_request({"type": "wizard_finish", "req": 9}))
    assert done["done"] and done["step"] == "done" and done["req"] == 9
    err = asyncio.run(gw.wizard_request({"type": "wizard_bogus"}))
    assert err["type"] == "error"


def test_delegate_coding_is_a_developer_option(tmp_path):
    """D70 ⑨：没配工作区就不注册 delegate_coding，规则里也不提它（模型不会去调一个不存在的工具）。"""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    off, *_ = make_gateway(tmp_path / "a", [])
    assert "delegate_coding" not in off.tools and "交给 delegate_coding" not in off.system_prompt()
    on, *_ = make_gateway(tmp_path / "b", [], workspaces=[tmp_path])
    assert "delegate_coding" in on.tools and "交给 delegate_coding" in on.system_prompt()


def test_profile_questions_are_form_friendly():
    """向导表单里不出现聊天冷启动的“【冷启动 1/4】”“回复跳过”字样；例子单独给占位符。"""
    qs = ob.profile_questions()
    assert [q["key"] for q in qs] == ["identity", "prefs", "focus", "interests"]
    for q in qs:
        assert "冷启动" not in q["prompt"] and "跳过" not in q["prompt"] + q["example"] and q["prompt"].endswith("？")
    assert qs[0]["example"].startswith("AI Security") and qs[2]["example"] == ""


def test_brief_error_speaks_chinese():
    """向导测通和对话出错共用：普通用户看到的是该去改哪里，不是 SDK 的异常名。"""
    APIConnectionError = type("APIConnectionError", (Exception,), {})
    assert "连不上模型接口" in ob.brief_error(APIConnectionError("Connection error."))
    assert "401" in ob.brief_error(type("AuthenticationError", (Exception,), {"status_code": 401})())
    assert ob.brief_error(asyncio.TimeoutError(), timeout=None).startswith("模型接口没有及时响应")
    assert ob.brief_error(ValueError("x")) == "ValueError: x"
