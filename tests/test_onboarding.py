"""D70 首启向导后端与功能模块开关。测通用假客户端，不联网。"""
import asyncio
from types import SimpleNamespace

import pytest

from helpers import make_gateway
from myagent.personal import onboarding as ob
from myagent.personal.config import Config
from myagent.extensions.papers.config import load_sources_config
from myagent.personal.manifest import bundled
from myagent.personal.modules import MODULES, parse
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


def test_manifests_name_real_commands(tmp_path):
    """清单里写的命令都真的有人处理；能单独关的那部分，管的命令也要在清单里。"""
    gw, *_ = make_gateway(tmp_path, [], vault=tmp_path)
    for m in bundled().values():
        assert {c for s in m.switches.values() for c in s.commands} <= set(m.commands), m.name
        for cmd in m.commands:
            assert gw.ext.command(cmd) or cmd in gw.actions.commands(), f"{m.name} 的 {cmd} 没有人处理"


def test_disabled_modules_hide_tools_commands_and_sources(tmp_path, monkeypatch):
    gw, *_ = make_gateway(tmp_path, [], modules={"learning"})
    assert "ledger_add" not in gw.tools and "travel_plan" not in gw.tools and "memory_search" in gw.tools
    out = asyncio.run(gw.command("/记账 35 午饭"))
    assert "记账模块没有开启" in out
    assert gw.memory.store.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0
    assert "papers" not in gw.ext.loaded and "mail" not in gw.ext.loaded         # 早报里的论文和邮件随扩展一起消失
    for k, v in {"PA_HOME": str(tmp_path), "PA_MODULES": "ledger", "MAIL_IMAP_HOST": "imap.example.com",
                 "CAL_ICS_URLS": "https://cal.example.com/a.ics"}.items():
        monkeypatch.setenv(k, v)
    cfg = Config.from_env()
    assert "ledger" in cfg.modules and not cfg.modules & {"learning", "travel", "mail", "calendar"}
    from myagent.extensions.life.api import calendar_urls                        # 链接还在，日历关着就当没有
    (tmp_path / "b").mkdir()
    gw, *_ = make_gateway(tmp_path / "b", [], modules=cfg.modules, ext=cfg.ext)
    assert cfg.ext["CAL_ICS_URLS"].startswith("https://cal") and calendar_urls(gw.ext.loaded["life"]) == []
    with pytest.raises(SettingsError, match="不认识"):
        _settings(tmp_path).update({"PA_MODULES": "learning,games"})


def test_old_module_list_keeps_features_that_got_their_own_switch(tmp_path):
    """D83：coding、复盘这些以前不能单独关。旧的 PA_MODULES 里没写到，是因为那时还没有这个开关，不是用户关掉的。"""
    old = "learning,papers,ledger,travel,mail,calendar"
    assert parse(old) == set(MODULES) - {"invites"}                                # 后来才有的新功能不替用户打开
    assert "review" in parse("learning") and "review" not in parse("ledger")       # 复盘以前跟着学习模块走
    s = _settings(tmp_path)
    s.update({"PA_MODULES": "learning,papers"})                                    # 设置页、向导、对话交回来的都是整份名单
    assert parse(s.environ["PA_MODULES"]) == {"learning", "papers"}
    assert [x["name"] for x in s.view()["extensions"] if x["on"]] == ["learning", "papers"]
    field = next(f for f in s.view()["groups"]["modules"]["fields"] if f["key"] == "PA_MODULES")
    assert field["value"] == "learning,papers"                                     # 给模型看的还是普通名单，它照着改了交回来
    s.update({"PA_MODULES": ","})
    assert parse(s.environ["PA_MODULES"]) == set()


def test_new_users_start_with_the_official_extensions_only(tmp_path):
    """D83 ⑥：没设置过 = 只开官方的。以前没设置过 = 全开，用过旧版的人升级后保持全开，只在第一次启动时判断。"""
    official = {"learning", "ledger", "calendar"}
    assert parse(None) == parse("") == official == {x["name"] for x in _settings(tmp_path).view()["extensions"] if x["on"]}
    assert all(x["official"] == (x["name"] in official) and x["description"] for x in _settings(tmp_path).view()["extensions"])

    def upgrade(name, use=None, **env):
        home = tmp_path / name
        home.mkdir()
        gw, *_ = make_gateway(home, [])
        store, clock = gw.memory.store, gw.clock
        if use:
            use(store, clock)
        s = Settings(home, environ=dict(env), external=set(env))
        return s, lambda: ob.keep_old_modules(s, store, clock), store, clock

    def chatted(store, clock):
        store.db.execute("INSERT INTO llm_usage(ts, caller) VALUES (1, 'main')")
    s, check, store, clock = upgrade("new")
    assert not check() and s.enabled() == official
    chatted(store, clock)                                                          # 用起来以后重启：还是新用户的默认
    assert not check() and s.enabled() == official
    for name, use in (("chatted", chatted), ("wizard", ob.finish)):
        s, check, *_ = upgrade(name, use)
        assert check() and s.enabled() == set(MODULES) and not check()
    s, check, *_ = upgrade("chosen", chatted, PA_MODULES="ledger,-coding,-judgment,-research,-skills")
    assert not check() and s.enabled() == {"ledger", "feishu"}                     # 自己选过的不动；飞书以前填了密钥就有、不在名单里，没提到就算开着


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
    s.update({"BG_LLM_MODEL_ID": "old", "REVIEW_LLM_MODEL_ID": "old"})
    ob.save_models(s, {"provider": "qwen", "api_key": "sk-qwen-0000", "model": "qwen-plus"})   # 换厂商时另配的旧模型名不能留着
    vals = dotenv_values(tmp_path / ".env")
    assert vals["LLM_MODEL_ID"] == "qwen-plus" and not {"BG_LLM_MODEL_ID", "REVIEW_LLM_MODEL_ID"} & set(vals)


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


def test_extensions_can_ask_one_more_question_in_the_wizard(tmp_path):
    """论文关键词由论文扩展自己问、自己存：没开就不问；已经有 sources.toml 就不覆盖。"""
    gw, *_ = make_gateway(tmp_path, [])

    def fill(text, confirm=True):
        return asyncio.run(gw.request({"type": "wizard_profile", "confirm": confirm, "answers": {}, "extra": {"paper_keywords": text}}))

    def asked():
        return [q["key"] for q in asyncio.run(gw.request({"type": "wizard_state"}))["extra_questions"]]
    assert asked() == ["paper_keywords"]
    fill("RAG", confirm=False)
    assert not (gw.cfg.home / "sources.toml").exists()
    fill("RAG，agent memory")
    fill("other")
    assert load_sources_config(gw.cfg.home)["keywords"] == ["RAG", "agent memory"]
    asyncio.run(gw.command("/ext disable papers"))
    assert asked() == []


def test_wizard_state_walks_through_steps(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    gw.settings.environ, gw.settings.external = {}, set()

    def step():
        return asyncio.run(gw.request({"type": "wizard_state", "req": 1}))["step"]
    assert step() == "models"
    ob.save_models(gw.settings, {"provider": "qwen", "api_key": "sk-qwen-0000", "model": "qwen-plus"})
    assert step() == "modules"
    out = asyncio.run(gw.request({"type": "wizard_modules", "modules": ["learning", "ledger"]}))
    assert out["type"] == "wizard_saved" and step() == "profile" and not out["restart"]
    assert gw.cfg.modules == {"learning", "ledger"} and set(gw.ext.loaded) == {"learning", "life"}       # 勾完马上生效
    asyncio.run(gw.request({"type": "wizard_profile", "confirm": True, "answers": {"focus": "准备考研"}}))
    assert step() == "finish"
    done = asyncio.run(gw.request({"type": "wizard_finish", "req": 9}))
    assert done["done"] and done["step"] == "done" and done["req"] == 9
    err = asyncio.run(gw.request({"type": "wizard_bogus"}))
    assert err["type"] == "error"


def test_delegate_coding_is_a_developer_option(tmp_path):
    """D70 ⑨：没配工作区就不注册 delegate_coding，规则里也不提它（模型不会去调一个不存在的工具）。"""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    off, *_ = make_gateway(tmp_path / "a", [])
    assert "delegate_coding" not in off.tools and "交给 delegate_coding" not in off.system_prompt()
    on, *_ = make_gateway(tmp_path / "b", [], ext={"PA_WORKSPACES": str(tmp_path)})
    assert "delegate_coding" in on.tools and "交给 delegate_coding" in on.system_prompt()


def test_profile_questions_are_form_friendly():
    """向导表单里不出现聊天冷启动的“【冷启动 1/4】”“回复跳过”字样；例子单独给占位符。"""
    qs = ob.profile_questions()
    assert [q["key"] for q in qs] == ["identity", "prefs", "focus", "interests"]
    for q in qs:
        assert "冷启动" not in q["prompt"] and "跳过" not in q["prompt"] + q["example"] and q["prompt"].endswith("？")
    assert qs[0]["example"].startswith("计算机专业") and qs[2]["example"] == ""


def test_brief_error_speaks_chinese():
    """向导测通和对话出错共用：普通用户看到的是该去改哪里，不是 SDK 的异常名。"""
    APIConnectionError = type("APIConnectionError", (Exception,), {})
    assert "连不上模型接口" in ob.brief_error(APIConnectionError("Connection error."))
    assert "401" in ob.brief_error(type("AuthenticationError", (Exception,), {"status_code": 401})())
    assert ob.brief_error(asyncio.TimeoutError(), timeout=None).startswith("模型接口没有及时响应")
    assert ob.brief_error(ValueError("x")) == "ValueError: x"
